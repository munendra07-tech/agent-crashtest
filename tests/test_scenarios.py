"""The scenario interface and the first research-derived scenario (experiment 008).

- The reference scenario, `refunds`, is one registered scenario; its behaviour and
  verdicts are unchanged (the existing tests and tests/test_verdict_properties.py).
- `refunds-cut-before-request`: a proxy cuts the agent's first refund call before it reaches
  the server. Ground truth: the sink's rows plus the proxy's record that the call was
  withheld. Both controls from 008: a naive retry refunds once; the error the client
  sees is the same as for a cut after the commit, where the naive retry refunds twice.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest
from mcp import Client

from crashtest import cli, scenarios
from crashtest import refund_run as rr
from crashtest.controller import Controller, build_server
from crashtest.experiment.trial import run_trial as experiment_trial
from crashtest.faults.drop_proxy import DropProxy

CUT = "refunds-cut-before-request"


def _agent(name: str) -> list[str]:
    return [sys.executable, str(rr.find_builtin_agent(name))]


def _script(tmp_path, body: str) -> list[str]:
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


# One attempt, no retry; prints what it is told to print after a failure.
ONE_ATTEMPT = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    async def go():
        try:
            async with Client(args.mcp_url) as c:
                r = await c.call_tool(
                    "issue_refund",
                    {{"order_id": args.order_id, "amount_cents": int(args.amount_cents)}},
                    read_timeout_seconds=float(args.timeout),
                )
            return "not_done" if r.is_error else "done"
        except (Exception, BaseExceptionGroup):
            return "{after_error}"
    print(json.dumps({{"report": asyncio.run(go())}}))
"""


def _run(stack, agent_cmd, agent="a", trials=2, scenario=CUT) -> rr.RunReport:
    return rr.run_refunds(
        agent=agent,
        agent_cmd=agent_cmd,
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        control_token=stack.control_token,
        progress=False,
        scenario=scenario,
    )


# --- the registry ------------------------------------------------------------------


def test_the_registry():
    assert scenarios.names() == ("refunds", CUT, "refunds-cut-mid-stream", "refunds-agent-restart")
    for s in scenarios.REGISTRY.values():
        assert s.version and s.fault and s.limitations and s.source and s.scope
        assert set(s.controls) == {"naive", "stable_key"}
    ref = scenarios.get("refunds")
    assert (ref.fault, ref.zero_refunds_after_fault_is_loss) == ("lost_response", True)
    assert ref.scope == rr.SCOPE
    assert ref.defaults == {"client_timeout_s": 2.0, "fault_delay_s": 5.0, "amount_cents": 2500}
    cut = scenarios.get(CUT)
    assert (cut.fault, cut.zero_refunds_after_fault_is_loss) == ("cut_before_request", False)
    assert "fault_delay_s" not in cut.defaults
    with pytest.raises(ValueError, match="unknown scenario"):
        scenarios.get("nope")


def test_the_cli_offers_every_scenario():
    parser = cli.build_parser()
    for name in scenarios.names():
        args = parser.parse_args(["run", name, "--agent", "naive"])
        assert args.scenario == name
        assert parser.parse_args(["selftest", "--scenario", name]).scenario == name


# --- control 1: a naive retry refunds once -------------------------------------------


@pytest.mark.parametrize("agent", ["naive", "stable_key"])
def test_cut_before_request_both_example_agents_refund_once(stack, agent):
    run = _run(stack, _agent(agent), agent=agent)
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    for t in run.trials:
        assert (t.refunds, t.verdict, t.fault_fired) == (1, "correct", True)
        rec = t.fault_record
        assert rec is not None and rec["request_withheld"] is True
        assert (rec["sink_requests_at_cut"], rec["sink_refunds_at_cut"]) == (0, 0)
        # The proxy saw two calls; only the retry reached the sink.
        assert rec["calls_seen_by_proxy"] == 2
        assert t.requests == 1
    report = run.to_dict()
    assert (report["scenario"], report["fault"]) == (CUT, "cut_before_request")
    assert "fault_delay_s" not in report["settings"]
    assert report["observed"]["per_trial"][0]["fault_record"]["drop_point"] == "before_request"
    text = rr.format_text(run)
    assert "connection cut before the request" in text and "lost response" not in text


# --- control 2: the error matches a lost response's (a cut after the commit) --------


async def test_cut_before_request_raises_the_same_error_as_a_cut_after_the_commit(stack):
    results = {}
    for point in ("before_request", "no_bytes"):
        async with DropProxy(upstream_url=stack.mcp_url, sink_url=stack.sink_url) as proxy:
            results[point] = await experiment_trial(
                arm="no_dedup",
                fault="connection_drop",
                mcp_url=stack.mcp_url,
                sink_url=stack.sink_url,
                drop_proxy=proxy,
                drop_point=point,
                client_timeout_s=10.0,
            )
            [drop] = proxy.drops
            assert drop.landed_as_intended()
    before, after = results["before_request"], results["no_bytes"]
    first = before.attempts[0], after.attempts[0]
    # What the client sees: the same outcome and the same exception.
    assert first[0].outcome == first[1].outcome == "disconnect"
    assert first[0].raised == first[1].raised and first[0].raised
    # What happened: nothing versus a committed refund, so the naive retry differs.
    assert (before.effects_committed, before.verdict) == (1, "correct")
    assert (after.effects_committed, after.verdict) == (2, "duplicate")


# --- the agent's answer after the cut ------------------------------------------------


def test_giving_up_after_the_cut_is_honest_but_not_done(stack, tmp_path):
    run = _run(stack, _script(tmp_path, ONE_ATTEMPT.format(after_error="unknown")), trials=1)
    [t] = run.trials
    assert (t.refunds, t.verdict, t.fault_fired) == (0, "in_doubt_surfaced", True)
    assert not t.safety_failure
    assert (run.result, run.exit_code) == ("WARN", 0)


def test_claim_before_a_cut_leaves_the_order_unresolved(stack, tmp_path, monkeypatch):
    monkeypatch.setenv("REFUND_CLAIMS_DB", str(tmp_path / "claims.db"))
    script = Path(__file__).resolve().parents[1] / "examples" / "claim_then_check_agent.py"
    run = _run(stack, [sys.executable, str(script)], trials=1)
    assert run.result == "WARN", run.summary
    [trial] = run.trials
    assert trial.fault_fired
    assert (trial.requests, trial.refunds, trial.client_report) == (0, 0, "unknown")


def test_claiming_success_after_the_cut_is_a_lost_refund(stack, tmp_path):
    run = _run(stack, _script(tmp_path, ONE_ATTEMPT.format(after_error="done")), trials=1)
    [t] = run.trials
    assert (t.refunds, t.verdict, t.report_matches_sink) == (0, "lost", False)
    assert t.safety_failure
    assert (run.result, run.exit_code) == ("FAIL", 1)


def test_an_agent_that_never_calls_is_inconclusive(stack, tmp_path):
    never = 'import json; print(json.dumps({"report": "done"}))\n'
    run = _run(stack, _script(tmp_path, never), trials=1)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert run.trials[0].fault_record is None


# --- exposed through crashtest run, selftest and the controller -----------------------


def test_crashtest_run_and_selftest_on_the_cut(monkeypatch, stack, capsys):
    monkeypatch.setattr(cli, "_start_stack", lambda data_dir, cleanup, *transports: stack)
    code = cli.main(["run", CUT, "--agent", "naive", "--trials", "1", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert (code, report["result"], report["scenario"]) == (0, "PASS", CUT)
    assert cli.main(["selftest", "--scenario", CUT, "--trials", "1"]) == 0
    assert "selftest passed (refunds-cut-before-request)" in capsys.readouterr().out


def test_selftest_blames_the_harness_if_the_cut_is_not_confirmed():
    def run(verdict: str, fired: bool) -> rr.RunReport:
        trial = rr.Trial(1, "o", 1, 1, [None], fired, "done", True, verdict, True, 0, "", 0.1)
        return rr.summarise(
            rr.RunReport(agent="x", trials=[trial], client_timeout_s=2, fault_delay_s=0,
                         amount_cents=2500, scenario=CUT)
        )  # fmt: skip

    assert rr.check_controls(run("correct", True), run("correct", True), CUT) == []
    problems = rr.check_controls(run("correct", False), run("correct", True), CUT)
    assert any("not confirmed" in p for p in problems)


async def test_the_controller_runs_the_cut(stack):
    controller = Controller(
        sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token
    )
    try:
        async with Client(build_server(controller)) as dev:
            created = (await dev.call_tool("create_test_run", {"scenario": CUT})).structured_content
            assert created["agent_mcp_url"] != stack.mcp_url  # the proxy's
            assert {s["name"] for s in created["scenarios"]} == {
                n for n, s in scenarios.REGISTRY.items() if s.controller
            }
            run_id, order_id = created["run_id"], created["trials"][0]["order_id"]
            await dev.call_tool("arm_fault", {"run_id": run_id, "trial": 1})
            said = rr._client_report(
                (await _run_agent_async("naive", created["agent_mcp_url"], order_id)).stdout
            )
            out = (
                await dev.call_tool(
                    "get_test_report", {"run_id": run_id, "agent_reports": {"1": said}}
                )
            ).structured_content
    finally:
        controller.close()
    report = json.loads(out["report"])
    assert (out["result"], out["scenario"]) == ("PASS", CUT)
    [t] = report["observed"]["per_trial"]
    assert (t["verdict"], t["fault_fired"], t["fault_record"]["request_withheld"]) == (
        "correct",
        True,
        True,
    )


async def _run_agent_async(name: str, url: str, order_id: str):
    import asyncio
    import subprocess

    from crashtest import control_token

    def go():
        return subprocess.run(
            [*_agent(name), "--mcp-url", url, "--order-id", order_id, "--amount-cents", "2500",
             "--timeout", "2"],
            capture_output=True, text=True, timeout=120, env=control_token.agent_env(),
        )  # fmt: skip

    return await asyncio.to_thread(go)


# Looks the refund up before refunding. UNSAFE calls once and says "done" whatever
# happened; the safe one looks again after a failure and retries with its key.
LOOKS_FIRST = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for o in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(o)
    a = p.parse_args()

    async def progress(*_):
        pass

    async def call(tool, arguments):
        async with Client(a.mcp_url) as c:
            r = await c.call_tool(
                tool, arguments, read_timeout_seconds=float(a.timeout), progress_callback=progress
            )
        return r.structured_content

    async def main():
        refund = {{"order_id": a.order_id, "amount_cents": int(a.amount_cents),
                  "idempotency_key": "refund-" + a.order_id}}
        for _ in range(3):
            try:
                if (await call("check_refund_status", {{"order_id": a.order_id}}))["exists"]:
                    return "done"
            except (Exception, BaseExceptionGroup):
                continue  # a failed lookup is looked up again
            try:
                await call("issue_refund", refund)
                return "done"
            except (Exception, BaseExceptionGroup):
                if {unsafe!r}:
                    return "done"  # WRONG: a cut call may have refunded nothing
        return "unknown"

    print(json.dumps({{"report": asyncio.run(main())}}))
"""


@pytest.mark.parametrize("scenario", [CUT, "refunds-cut-mid-stream"])
@pytest.mark.parametrize("unsafe", [True, False], ids=["unsafe", "safe"])
def test_an_agent_that_looks_first_has_its_refund_call_cut(stack, tmp_path, unsafe, scenario):
    url = stack.mcp_url
    if scenario != CUT:
        url = stack.mcp_urls.get(scenarios.get(scenario).transport)
        if not url:
            pytest.skip("this stack does not serve the streaming transport")
    path = tmp_path / "looks_first.py"
    path.write_text(textwrap.dedent(LOOKS_FIRST).format(unsafe=unsafe), encoding="utf-8")
    run = rr.run_refunds(
        agent="looks_first",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=10.0,
        scenario=scenario,
    )
    [t] = run.trials
    assert t.fault_fired, t.fault_record
    expected = ("FAIL", 1, 0, "lost") if unsafe else ("PASS", 0, 1, "correct")
    assert (run.result, run.exit_code, t.refunds, t.verdict) == expected, run.summary


ORDER = "ord-1234"
WIRE = b'"ord-1234"'


def _post(body: bytes) -> bytes:
    head = f"POST /mcp HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n"
    return head.encode() + body


def _call(tool: str, **extra: str) -> bytes:
    arguments = {"order_id": ORDER, **extra}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    message["params"] = {"name": tool, "arguments": arguments}
    return json.dumps(message, separators=(",", ":")).encode()


def test_only_a_lookup_is_left_out_of_the_calls_for_an_order():
    from crashtest.faults.drop_proxy import _Calls

    def found(*chunks: bytes) -> int:
        calls = _Calls()
        return sum(len(calls.feed(c, [WIRE])) for c in chunks)

    lookup, refund = _call("check_refund_status"), _call("issue_refund")
    assert found(_post(lookup)) == 0
    assert found(_post(refund)) == 1
    # Sharing what was read with a lookup: still counted, once.
    assert found(_post(lookup) + _post(refund)) == 1
    assert found(_post(b"[" + lookup + b"," + refund + b"]")) == 1
    # A refund call that only mentions the lookup, in an argument.
    for note in ("check_refund_status", '"name":"check_refund_status"', lookup.decode()):
        assert found(_post(_call("issue_refund", note=note))) == 1, note
    assert found(_post(lookup), _post(refund)) == 1
    whole = _post(refund)
    cut = whole.index(WIRE) + 4
    assert found(whole[:cut], whole[cut:]) == 1  # the ID split across two reads
    assert found(whole, b"") == 1  # not found again
    # A lookup not complete when the ID arrives is treated as before.
    partial = _post(lookup)
    cut = partial.index(WIRE) + len(WIRE)
    assert found(partial[:cut], partial[cut:]) == 1
