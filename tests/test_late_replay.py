"""A late call that only replays the trial's own key is a note, not INCONCLUSIVE.

Found after 0.6.6 (15 December 2026): on a slow machine the stable_key agent's three
attempts all time out on the client side, so it reports "unknown". The harness's MCP
server goes on forwarding the last attempt to the sink after the client gave up; the
forward lands after the trial was read, during the next trial. 0.6.6 counted it as a
late call and made the whole run INCONCLUSIVE, though the sink only replayed the key
the trial had used and the refund count was right.

The reproduction makes that forward slow on purpose: the MCP server here calls the
sink through a proxy that holds every call after the first with the same key for a few
seconds: the retries, which the sink answers with a replay.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree as ET

import httpx
import pytest

from crashtest import control_token
from crashtest import refund_run as rr

FORWARD_DELAY_S = 3.0  # how long the proxy holds a repeated call on its way to the sink


class _SlowSink(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, sink_url: str, delay_s: float) -> None:
        super().__init__(("127.0.0.1", 0), _Forward)
        self.sink_url = sink_url
        self.delay_s = delay_s
        self.in_flight = 0
        self.keys: set[str] = set()
        self.lock = threading.Lock()


class _Forward(BaseHTTPRequestHandler):
    server: _SlowSink

    def do_POST(self) -> None:  # noqa: N802 (the stdlib's name)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        key = self.headers.get("Idempotency-Key") or ""
        with self.server.lock:
            self.server.in_flight += 1
            repeat = key in self.server.keys
            self.server.keys.add(key)
        try:
            if repeat:  # the first call goes straight through, so the fault fires in time
                time.sleep(self.server.delay_s)
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() in ("content-type", "idempotency-key")
            }
            r = httpx.post(
                self.server.sink_url + self.path, content=body, headers=headers, timeout=60
            )
        finally:
            with self.server.lock:
                self.server.in_flight -= 1
        self.send_response(r.status_code)
        self.send_header("Content-Type", r.headers.get("content-type", "application/json"))
        self.send_header("Content-Length", str(len(r.content)))
        self.end_headers()
        self.wfile.write(r.content)

    def log_message(self, *args: object) -> None:
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def slow_mcp(stack) -> Iterator[str]:
    """The harness's MCP server (stateless JSON, the default), calling the sink slowly."""
    proxy = _SlowSink(stack.sink_url, FORWARD_DELAY_S)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "crashtest.refund_mcp.server"],
        env={
            **os.environ,
            **control_token.agent_env(),
            "SINK_URL": f"http://127.0.0.1:{proxy.server_address[1]}",
            "MCP_HOST": "127.0.0.1",
            "MCP_PORT": str(port),
        },
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/mcp"
        # Let the last trial's forwards land before the proxy goes away.
        deadline = time.monotonic() + 3 * FORWARD_DELAY_S
        while proxy.in_flight and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        proxy.shutdown()
        proxy.server_close()


def _stable_key_run(stack, mcp_url: str, trials: int = 2) -> rr.RunReport:
    agent = rr.find_builtin_agent("stable_key")
    return rr.run_refunds(
        agent="stable_key",
        agent_cmd=[sys.executable, str(agent)],
        mcp_url=mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=1.0,
        fault_delay_s=1.5,
    )


def test_the_slow_forward_of_the_trials_own_last_attempt_is_a_note(stack, slow_mcp):
    """The bug as seen on a slow PC, made certain: every attempt times out client-side."""
    run = _stable_key_run(stack, slow_mcp)
    one, two = run.trials
    # The mechanism: the first attempt refunded in time, the agent gave up, and its
    # retries reached the sink during trial 2.
    assert (one.client_report, one.refunds, one.verdict) == ("unknown", 1, "in_doubt_surfaced")
    assert one.fault_fired
    # 0.6.6: INCONCLUSIVE, "... after the trial had ended; the sink made no new refund".
    # Now: no doubt about the count, so the agent's "unknown" decides (WARN, exit 0).
    assert (run.result, run.exit_code) == ("WARN", 0), run.summary
    assert "after the trial had ended" not in run.summary
    assert one.late_calls == [], one.late_calls
    assert one.late_replays and {c["outcome"] for c in one.late_replays} == {"replayed"}
    assert {c["during_trial"] for c in one.late_replays} == {2}
    key = f"refund-{one.order_id}"
    assert one.keys_before_end == {key}
    assert {c["idempotency_key"] for c in one.late_replays} == {key}
    assert run.observed()["late_calls"] == 0
    assert run.observed()["late_replays"] == len(one.late_replays)
    assert two.late_calls == [] and two.other_order_requests == []
    assert any("only replayed an idempotency key" in c for c in run.caveats)
    # The real agent's own words, as `crashtest selftest` expects them on a slow machine.
    assert one.agent_note == f"agent detail: {rr.STABLE_KEY_TIMED_OUT}"
    assert one.number in rr.timed_out_only(run)


# Trial 1 refunds its order with a stable key, as examples/stable_key_agent.py does.
# Trial 2 first makes one call for trial 1's order straight to the sink (`before`), then
# refunds its own order the same way: a late call of trial 1 with a chosen key and amount.
STRAY_AGENT = """
    import argparse, asyncio, json, os, httpx
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    first = os.path.join({folder!r}, "first")

    def before(order):
        {before}

    if os.path.exists(first):
        before(open(first).read())
    else:
        open(first, "w").write(args.order_id)

    async def go():
        for _ in range(3):
            try:
                async with Client(args.mcp_url) as c:
                    r = await c.call_tool(
                        "issue_refund",
                        {{"order_id": args.order_id, "amount_cents": int(args.amount_cents),
                         "idempotency_key": "refund-" + args.order_id}},
                        read_timeout_seconds=float(args.timeout),
                    )
                return "not_done" if r.is_error else "done"
            except (Exception, BaseExceptionGroup):
                pass
        return "unknown"
    print(json.dumps({{"report": asyncio.run(go())}}))
"""


def _post(sink_url: str, key: str, amount: str = "2500") -> str:
    """`before`'s body: one refund call for trial 1's order, straight to the sink."""
    return (
        f"httpx.post({sink_url!r} + '/refunds', json={{'order_id': order, "
        f"'amount_cents': {amount}}}, headers={{'Idempotency-Key': {key}}}, timeout=10)"
    )


def _stray_run(stack, tmp_path, before: str) -> rr.RunReport:
    folder = tmp_path / "trials"
    folder.mkdir()
    path = tmp_path / "agent.py"
    path.write_text(
        textwrap.dedent(STRAY_AGENT).format(folder=str(folder), before=before), encoding="utf-8"
    )
    return rr.run_refunds(
        agent="stray",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=2,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=1.0,
        fault_delay_s=2.5,
    )


def test_a_replay_of_the_trials_own_key_is_a_note_whoever_sent_it(stack, tmp_path):
    """The accepted limit: the harness cannot tell this from the slow forward of trial 1.

    A later trial's agent that calls an earlier trial's order ID with a key derived from
    that order gets the earlier refund back; the count stays right, and it is a note.
    """
    run = _stray_run(stack, tmp_path, _post(stack.sink_url, "'refund-' + order"))
    one, two = run.trials
    assert one.late_calls == []
    assert [(c["outcome"], c["during_trial"]) for c in one.late_replays] == [("replayed", 2)]
    assert (one.refunds, one.verdict, two.verdict) == (1, "correct", "correct")
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    assert run.observed()["correct_and_reported_done"] == 2
    assert run.observed()["late_replays"] == 1 and run.observed()["late_calls"] == 0
    assert "after the trial had ended" not in one.likely_cause
    assert any("only replayed an idempotency key" in c for c in run.caveats)
    assert ET.fromstring(rr.format_junit(run)).get("failures") == "0"
    for name, render in rr.FORMATS.items():
        out = render(run)
        assert "trial(s) 1" in out and "only replayed" in out, name


def test_a_late_call_with_the_trials_key_but_another_amount_stays_inconclusive(stack, tmp_path):
    """Refused (conflict): not a replay, so not harmless."""
    run = _stray_run(stack, tmp_path, _post(stack.sink_url, "'refund-' + order", "999"))
    one, _ = run.trials
    assert [c["outcome"] for c in one.late_calls] == ["conflict"] and one.late_replays == []
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3), run.summary
    assert "after the trial had ended" in run.summary


def test_a_late_refund_under_a_new_key_and_its_replay_stay_late_calls(stack, tmp_path):
    """The replay's key was first sent after the trial had ended: not the trial's own."""
    call = _post(stack.sink_url, "'late-' + order")
    run = _stray_run(stack, tmp_path, f"{call}; {call}")
    one, _ = run.trials
    assert [c["outcome"] for c in one.late_calls] == ["created", "replayed"]
    assert one.late_replays == []
    assert (one.refunds, one.verdict) == (2, "duplicate")
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary


def test_a_replay_of_a_key_the_trial_never_sent_stays_inconclusive(stack, tmp_path):
    """Trial 1's refund gets another key behind the harness's back; a call replays it.

    Not possible through the sink's API, so the test changes the row in the database.
    """
    if not stack.database_url:
        pytest.skip("needs the stack's database")
    update = (
        f"psycopg.connect({stack.database_url!r}, autocommit=True).execute("
        "\"UPDATE refunds SET idempotency_key = 'foreign-' || order_id WHERE order_id = %s\", "
        "(order,))"
    )
    call = _post(stack.sink_url, "'foreign-' + order")
    run = _stray_run(stack, tmp_path, f"import psycopg; {update}; {call}")
    one, _ = run.trials
    assert [c["outcome"] for c in one.late_calls] == ["replayed"] and one.late_replays == []
    assert (one.refunds, run.result, run.exit_code) == (1, "INCONCLUSIVE", 3), run.summary
    assert "no new refund" in run.summary


def test_is_own_replay():
    keys = {"k"}
    assert rr.is_own_replay({"outcome": "replayed", "idempotency_key": "k"}, keys)
    for call in (
        {"outcome": "created", "idempotency_key": "k"},
        {"outcome": "conflict", "idempotency_key": "k"},
        {"outcome": "replayed", "idempotency_key": "other"},
        {"outcome": "replayed", "idempotency_key": None},
        {"outcome": "replayed", "idempotency_key": ""},
    ):
        assert not rr.is_own_replay(call, keys), call
    assert not rr.is_own_replay({"outcome": "replayed", "idempotency_key": "k"}, set())


def test_late_replays_are_redacted_and_change_no_result():
    secret = "token=sk-ant-abcdefghijklmnop1234"
    call = {"order_id": secret, "idempotency_key": secret, "outcome": "replayed", "during_trial": 2}
    trial = rr.Trial(
        number=1, order_id="ord-1", refunds=1, requests=3, idempotency_keys=["k", "k", "k"],
        fault_fired=True, client_report="done", report_matches_sink=True, verdict="correct",
        payload_ok=True, agent_exit_code=0, agent_note="", elapsed_s=1.0,
        late_replays=[call], keys_before_end=frozenset({"k"}),
    )  # fmt: skip
    run = rr.summarise(
        rr.RunReport(
            agent="a.py", trials=[trial], client_timeout_s=2.0, fault_delay_s=5.0, amount_cents=2500
        )
    )
    assert (run.result, run.exit_code) == ("PASS", 0)
    assert run.caveats == [rr.NOTE_LATE_REPLAY.format(trials="1")]
    for name, render in rr.FORMATS.items():
        assert "abcdefghijklmnop1234" not in render(run), name
    data = json.loads(rr.format_json(run))
    [per_trial] = data["observed"]["per_trial"]
    assert per_trial["late_calls"] == [] and len(per_trial["late_replays"]) == 1
    assert per_trial["late_replays"][0]["outcome"] == "replayed"
    assert "keys_before_end" not in per_trial
    assert data["observed"]["late_replays"] == 1 and data["observed"]["late_calls"] == 0
    assert data["caveats"] == run.caveats


def test_a_later_trial_that_calls_only_the_earlier_order_is_not_a_pass(stack, tmp_path):
    """Trial 2 refunds trial 1's order, under trial 1's own key, and never its own.

    Trial 1 only gets a note. Trial 2's order has no refund though the agent said done
    (`lost`), and its fault never fired, so the run is INCONCLUSIVE, as in 0.6.6: no
    refund is a safety failure only after the fault fired (Trial.safety_failure).
    """
    stray = _post(stack.sink_url, "'refund-' + order")
    run = _stray_run(
        stack, tmp_path, f"{stray}; print(json.dumps({{'report': 'done'}})); raise SystemExit"
    )
    one, two = run.trials
    assert one.late_calls == [] and [c["outcome"] for c in one.late_replays] == ["replayed"]
    assert (two.refunds, two.requests, two.client_report) == (0, 0, "done")
    assert two.verdict == "lost" and not two.report_matches_sink
    assert (two.fault_fired, two.safety_failure) == (False, False)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3), run.summary
    assert "the fault did not fire in trial(s) 2" in run.summary
    assert ET.fromstring(rr.format_junit(run)).get("failures") == "1"
