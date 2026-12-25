"""A refund call the MCP server refuses: the agent is told why, and the report shows it."""

from __future__ import annotations

import sys
import textwrap

import pytest
from mcp import Client

from crashtest import refund_run as rr

# First a normal call (its reply is held), then one retry with another key that cannot be
# sent; then the same key again.
AGENT = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def refund(key):
        try:
            async with Client(args.mcp_url) as c:
                r = await c.call_tool(
                    "issue_refund",
                    {{"order_id": args.order_id, "amount_cents": int(args.amount_cents),
                      "idempotency_key": key}},
                    read_timeout_seconds=float(args.timeout),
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


def _run(stack, tmp_path, keys: str) -> rr.RunReport:
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(AGENT).format(keys=keys), encoding="utf-8")
    return rr.run_refunds(
        agent="refused",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=2.0,
        fault_delay_s=3.0,
    )


def test_a_retry_with_a_refused_key_is_shown_beside_the_pass(stack, tmp_path):
    run = _run(stack, tmp_path, f"[{GOOD}, {BAD}, {GOOD}]")
    [t] = run.trials
    assert (run.result, t.requests, len(t.refused_calls)) == ("PASS", 2, 1), run.summary
    [caveat] = [c for c in run.caveats if "refused" in c]
    assert "plain ASCII" in caveat and rr.CAVEAT_REFUSED_KEY in caveat
    data = run.to_dict()
    assert data["observed"]["refused_calls"] == 1
    assert "plain ASCII" in data["observed"]["per_trial"][0]["refused_calls"][0]["reason"]
    assert "the refund server refused 1 refund call(s)" in rr.format_text(run)
    assert "the refund server refused 1 refund call(s)" in rr.format_markdown(run)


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


async def test_a_reset_forgets_the_refused_calls(sink):
    body = {"order_id": "refused-reset", "reason": "r"}
    assert (await sink.post("/refusals", json=body)).status_code == 200
    params = {"order_id": "refused-reset"}
    assert len((await sink.get("/refunds", params=params)).json()["refused"]) == 1
    (await sink.post("/control/reset")).raise_for_status()
    assert (await sink.get("/refunds", params=params)).json()["refused"] == []
