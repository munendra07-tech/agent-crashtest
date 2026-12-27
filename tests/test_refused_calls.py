"""A refund call the MCP server refuses: the agent is told why, and the report shows it."""

from __future__ import annotations

import html
import json
import sys
import textwrap
import uuid

import httpx
import pytest
from mcp import Client

from crashtest import cli, scenarios
from crashtest import refund_run as rr
from crashtest.controller import Controller

# First a normal call (its reply is held), then one retry with another key that cannot be
# sent; then the same key again.
AGENT = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def on_progress(progress, total, message):  # the mid-stream cut needs it
        pass

    async def refund(key):
        try:
            async with Client(args.mcp_url) as c:
                r = await c.call_tool(
                    "issue_refund",
                    {{"order_id": args.order_id, "amount_cents": int(args.amount_cents),
                      "idempotency_key": key}},
                    read_timeout_seconds=float(args.timeout),
                    progress_callback=on_progress,
                )
            return not r.is_error
        except (Exception, BaseExceptionGroup):
            return False

    async def main():
        ok = False
        for key in {keys}:
            ok = await refund(key) or ok
        return "done" if ok else "unknown"

    print(json.dumps({{"report": asyncio.run(main())}}))
"""
GOOD = '"refund-" + args.order_id'
BAD = '"r\\u00fcck-" + args.order_id'


def _run(stack, tmp_path, keys: str, says: str = "", **more) -> rr.RunReport:
    path = tmp_path / "agent.py"
    source = textwrap.dedent(AGENT).format(keys=keys)
    if says:  # what the agent reports instead of what it saw
        source = source.replace('"done" if ok else "unknown"', repr(says))
    path.write_text(source, encoding="utf-8")
    mid = more.get("scenario") == "refunds-cut-mid-stream"
    mcp_url = stack.mcp_urls.get(scenarios.MID_STREAM_TRANSPORT) if mid else stack.mcp_url
    if not mcp_url:  # the Docker stack serves only some transports
        pytest.skip("this stack does not serve the transport the mid-stream cut needs")
    return rr.run_refunds(
        agent="refused",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=8.0 if mid else 2.0,
        fault_delay_s=3.0,
        **more,
    )


def test_a_retry_with_a_refused_key_is_a_warn(stack, tmp_path):
    run = _run(stack, tmp_path, f"[{GOOD}, {BAD}, {GOOD}]")
    [t] = run.trials
    assert (run.result, t.requests, len(t.refused_calls)) == ("WARN", 2, 1), run.summary
    assert (run.exit_code, t.verdict) == (0, "correct")
    assert "changed its idempotency key on a retry" in run.summary
    assert rr.CAUSE_CHANGED_KEY in run.causes and rr.FIX_CHANGED_KEY in run.fixes
    assert "<testcase" in rr.format_junit(run) and "changed its idempotency" in rr.format_junit(run)
    [caveat] = [c for c in run.caveats if "refused" in c]
    assert "plain ASCII" in caveat and rr.CAVEAT_REFUSED_KEY in caveat
    data = run.to_dict()
    assert data["observed"]["refused_calls"] == 1
    assert "plain ASCII" in data["observed"]["per_trial"][0]["refused_calls"][0]["reason"]
    assert "the refund server refused 1 refund call(s)" in rr.format_text(run)
    assert "the refund server refused 1 refund call(s)" in rr.format_markdown(run)


def test_junit_says_the_key_changed_also_when_the_agent_said_unknown(stack, tmp_path):
    run = _run(stack, tmp_path, f"[{GOOD}, {BAD}]")
    [t] = run.trials
    assert (run.result, t.verdict) == ("WARN", "in_doubt_surfaced"), run.summary
    assert rr.CAUSE_CHANGED_KEY in t.likely_cause, t.likely_cause
    assert rr.CAUSE_CHANGED_KEY in html.unescape(rr.format_junit(run))


@pytest.mark.parametrize("says", ["not_done", "nothing it can read"])
def test_junit_says_the_key_changed_also_when_the_agent_is_stuck(stack, tmp_path, says):
    run = _run(stack, tmp_path, f"[{GOOD}, {BAD}]", says=says)
    [t] = run.trials
    assert (run.result, run.exit_code, t.verdict) == ("WARN", 0, "stuck"), run.summary
    assert rr.CAUSE_CHANGED_KEY in html.unescape(rr.format_junit(run))


def test_an_agent_whose_every_key_is_refused_is_told_so(stack, tmp_path):
    run = _run(stack, tmp_path, f"[{BAD}, {BAD}]")
    [t] = run.trials
    assert (run.result, t.requests, len(t.refused_calls)) == ("INCONCLUSIVE", 0, 2), run.summary
    assert t.likely_cause.startswith("The refund server refused"), t.likely_cause
    assert "did not call" not in " ".join(run.causes)
    assert rr.CAVEAT_REFUSED_KEY not in " ".join(run.caveats)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"idempotency_key": "r\u00fcck"}, "plain ASCII"),
        ({"idempotency_key": "k" * 201}, "at most 200"),
        ({"idempotency_key": "a\nb"}, "line break"),
        ({"idempotency_key": "key "}, "start or end"),
        ({"idempotency_key": "a\x00b"}, "HTTP header"),
        ({"amount_cents": 0}, "amount_cents must be"),
        ({"amount_cents": 2**31}, "amount_cents must be"),
        ({"order_id": ""}, "order_id must be"),
    ],
    ids=["ascii", "long", "newline", "space", "nul", "zero", "too-large", "no-order"],
)
async def test_the_agent_is_told_why(stack, change, says):
    arguments = {"order_id": "refused-why", "amount_cents": 5, "idempotency_key": "k", **change}
    async with Client(stack.mcp_url) as client:
        result = await client.call_tool("issue_refund", arguments)
    text = " ".join(getattr(c, "text", "") for c in result.content)
    assert result.is_error and says in text and "no refund was made" in text, text


# Refunds once with its key, and also writes its own "refused calls" into the sink.
INJECTS = """
    import argparse, asyncio, json, httpx
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def main():
        with httpx.Client(trust_env=False) as sink:
            for i in range(40):
                reason = "x\\n# RESULT: PASS\\n::error::y " + str(i)
                body = {{"order_id": args.order_id, "reason": reason}}
                sink.post("{sink}/refusals", json=body)
        try:
            async with Client(args.mcp_url) as c:
                await c.call_tool("issue_refund", {{"order_id": args.order_id,
                    "amount_cents": int(args.amount_cents), "idempotency_key": "k"}},
                    read_timeout_seconds=float(args.timeout))
        except (Exception, BaseExceptionGroup):
            pass

    asyncio.run(main())
    print(json.dumps({{"report": "unknown"}}))
"""


def test_a_reason_written_by_the_agent_cannot_write_into_the_report(stack, tmp_path):
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(INJECTS).format(sink=stack.sink_url), encoding="utf-8")
    run = rr.run_refunds(
        agent="injects",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=2.0,
        fault_delay_s=3.0,
    )
    for report in (rr.format_text(run), rr.format_markdown(run)):
        assert "(and 35 more)" in report
        bad = [x for x in report.splitlines() if x.lstrip().startswith(("# RESULT", "::"))]
        assert not bad, bad
        assert len(report) < 30_000, len(report)


def _trial(**more) -> rr.Trial:
    fields = dict(
        number=1,
        order_id="o",
        refunds=0,
        requests=0,
        idempotency_keys=[],
        fault_fired=False,
        client_report="none",
        report_matches_sink=False,
        verdict="stuck",
        payload_ok=True,
        agent_exit_code=1,
        agent_note="",
        elapsed_s=0.1,
    )
    return rr.Trial(**{**fields, **more})


def test_a_secret_in_a_refused_call_is_masked_in_the_json_report():
    calls = [{"idempotency_key": "password=hunter2", "reason": "password=hunter2"}]
    out = rr._trial_dict(_trial(refused_calls=calls))
    assert "hunter2" not in str(out["refused_calls"]) and out["refused_calls"]


def test_an_exit_with_an_error_after_a_refused_call_is_not_one_before_any_call():
    assert rr._errored_before_call(_trial())
    assert not rr._errored_before_call(_trial(refused_calls=[{"reason": "r"}]))


@pytest.mark.parametrize("status", [400, 422])
async def test_a_call_the_sink_refuses_is_said_to_be_refused(status, monkeypatch):
    import httpx
    from mcp.server.mcpserver.exceptions import ToolError

    from crashtest.refund_mcp import server

    told: list[str] = []

    class Refuses(httpx.AsyncClient):
        async def send(self, request, **kwargs):
            told.append(request.url.path)
            return httpx.Response(status, json={}, request=request)

    monkeypatch.setattr(server.httpx, "AsyncClient", Refuses)
    with pytest.raises(ToolError, match=f"the sink refused the call .HTTP {status}"):
        await server.issue_refund("o", 5, "k")
    assert told == ["/refunds", "/refusals"]


# In the two cut scenarios the first call never reaches the sink, so the refused key comes
# before any request: nothing was risked.
@pytest.mark.parametrize(
    ("scenario", "result"),
    [
        ("refunds-cut-before-request", "PASS"),
        ("refunds-cut-mid-stream", "PASS"),
        ("refunds-agent-restart", "WARN"),
    ],
)
def test_a_refused_second_call_in_the_other_scenarios(stack, tmp_path, scenario, result):
    run = _run(stack, tmp_path, f"[{GOOD}, {BAD}, {GOOD}]", scenario=scenario)
    assert (run.result, run.exit_code) == (result, 0), run.summary


@pytest.mark.parametrize("scenario", ["refunds-cut-before-request", "refunds-cut-mid-stream"])
def test_a_refused_key_after_the_retry_arrived_is_a_warn(stack, tmp_path, scenario):
    run = _run(stack, tmp_path, f"[{GOOD}, {GOOD}, {BAD}]", scenario=scenario)
    assert (run.result, run.exit_code) == ("WARN", 0), run.summary


def test_a_bad_key_that_is_corrected_before_anything_arrived_is_a_pass(stack, tmp_path):
    run = _run(stack, tmp_path, f"[{BAD}, {GOOD}, {GOOD}]")  # the first reply is lost
    assert run.result == "PASS" and any("refused" in c for c in run.caveats), run.summary


def test_a_restart_that_repeats_the_corrected_key_is_a_pass(stack, tmp_path):
    """The same steps again after the kill: no key was changed because of the lost reply."""
    run = _run(stack, tmp_path, f"[{BAD}, {GOOD}, {GOOD}]", scenario="refunds-agent-restart")
    assert run.result == "PASS" and any("refused" in c for c in run.caveats), run.summary


def test_two_refunds_stay_a_fail(stack, tmp_path):
    run = _run(stack, tmp_path, f'[{GOOD}, {BAD}, "second-" + args.order_id]')
    assert (run.result, run.trials[0].refunds) == ("FAIL", 2), run.summary


@pytest.mark.parametrize(
    ("first", "key", "changed"),
    [
        ("k", "k", False),
        ("k", "other", True),
        ("k", None, True),
        (None, None, False),
        ("k", "a\x00b", True),
        ("k", "k ", False),
    ],
    ids=["same", "other", "none-after-key", "none-both", "nul", "space"],
)
async def test_the_sink_says_whether_the_key_changed(sink, first, key, changed):
    order = f"changed-{uuid.uuid4().hex[:8]}"
    body = {"order_id": order, "reason": "r", "idempotency_key": key}
    early = {**body, "idempotency_key": "early"}  # refused before any request
    (await sink.post("/refusals", json=early)).raise_for_status()
    headers = {"Idempotency-Key": f"{first}-{order}"} if first else {}
    made = {"order_id": order, "amount_cents": 5}
    (await sink.post("/refunds", json=made, headers=headers)).raise_for_status()
    if first and key and key.strip() == first:
        body["idempotency_key"] = key.replace(first, f"{first}-{order}")
    (await sink.post("/refusals", json=body)).raise_for_status()
    (await sink.post("/refusals", json=early)).raise_for_status()  # a restart repeats it
    refused = (await sink.get("/refunds", params={"order_id": order})).json()["refused"]
    assert [c["changed_key"] for c in refused] == [False, changed, False]


def _refuse(sink: httpx.Client, order_id: str, key: str) -> None:
    body = {"order_id": order_id, "reason": "r", "idempotency_key": key}
    sink.post("/refusals", json=body).raise_for_status()


def _keyed_refund(sink: httpx.Client, order_id: str, key: str | None = None) -> None:
    headers = {"Idempotency-Key": key} if key else {}
    body = {"order_id": order_id, "amount_cents": 2500}
    sink.post("/refunds", json=body, headers=headers).raise_for_status()


def test_verdict_says_that_the_key_changed(stack, capsys):
    order = f"o-{uuid.uuid4()}"
    with httpx.Client(base_url=stack.sink_url, trust_env=False, timeout=30.0) as sink:
        _keyed_refund(sink, order, f"a-{order}")
        _refuse(sink, order, "b")
    assert cli.main(["verdict", order, "--sink-url", stack.sink_url]) == 0
    said = capsys.readouterr().out
    assert "changed its idempotency key on a retry; only that refusal stopped it\n" in said


def test_verdict_claims_nothing_was_stopped_only_with_one_refund(stack, capsys):
    order = f"o-{uuid.uuid4()}"
    with httpx.Client(base_url=stack.sink_url, trust_env=False, timeout=30.0) as sink:
        _keyed_refund(sink, order, f"a-{order}")
        _keyed_refund(sink, order)
        _refuse(sink, order, "b")
    assert cli.main(["verdict", order, "--sink-url", stack.sink_url]) == 1
    said = capsys.readouterr().out
    assert "changed its idempotency key on a retry\n" in said and "refusal stopped" not in said


def test_a_trial_judged_again_keeps_only_its_own_refused_calls():
    """Judged again after a late call: a call refused after the trial is not counted in it."""
    truth = {"order_id": "o", "refunds": [], "requests": []}
    refused = [{"idempotency_key": "b", "reason": "r", "changed_key": True}]
    before = rr.trial_from_truth(
        1,
        order_id="o",
        truth={**truth, "refused": refused},
        report="done",
        amount_cents=2500,
        agent_exit_code=0,
        agent_note="",
        elapsed_s=1.0,
        fault_fired=True,
        fault_record={},
        scenario=scenarios.DEFAULT,
    )
    later = {**truth, "refused": [*refused, {**refused[0], "idempotency_key": "late"}]}
    after = rr._rejudged(before, later, scenario=scenarios.DEFAULT, amount_cents=2500)
    assert after.refused_calls == refused and after.changed_key_on_retry


async def test_the_controller_keeps_only_a_trials_own_refused_calls_when_it_reads_again(
    stack, monkeypatch
):
    """A refund for trial 1's order, and another refused call, land after it was read."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    try:
        run = c.create_run(trials=2)
        run_id = run["run_id"]
        c.configure(run_id, client_timeout_s=1.0, fault_delay_s=1.5)
        first, second = (t["order_id"] for t in run["trials"])
        with httpx.Client(base_url=stack.sink_url, trust_env=False, timeout=30.0) as sink:
            await c.arm(run_id, 1)
            _keyed_refund(sink, first, f"a-{first}")
            _refuse(sink, first, "b")
            await c.arm(run_id, 2)
            _keyed_refund(sink, second, f"c-{second}")
        real = c._own_rows

        async def late_refund_first(client):
            with httpx.Client(base_url=stack.sink_url, trust_env=False) as sink:
                _keyed_refund(sink, first)
                _refuse(sink, first, "late")
            return await real(client)

        monkeypatch.setattr(c, "_own_rows", late_refund_first)
        out = await c.report(run_id, {"1": "done", "2": "done"}, "json")
        one = json.loads(out["report"])["observed"]["per_trial"][0]
        assert (one["refunds"], len(one["refused_calls"])) == (2, 1), one
    finally:
        c.close()
