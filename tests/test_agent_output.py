"""What the agent prints: it must not change what the agent does, or how it is judged."""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from crashtest import control_token
from crashtest import refund_run as rr


def test_the_agent_gets_an_error_handler_unless_the_user_said_otherwise():
    assert control_token.agent_env({})["PYTHONIOENCODING"] == ":backslashreplace"
    empty = control_token.agent_env({"PYTHONIOENCODING": ""})
    assert empty["PYTHONIOENCODING"] == ":backslashreplace"
    kept = control_token.agent_env({"PYTHONIOENCODING": "cp1252:replace"})
    assert kept["PYTHONIOENCODING"] == "cp1252:replace"


# Retries without a key, so it refunds twice. It prints an emoji and a non-Latin letter
# before the retry; `after` runs at the end, in place of the report.
AGENT = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def main():
        for _ in range(3):
            try:
                async with Client(args.mcp_url) as c:
                    await c.call_tool(
                        "issue_refund",
                        {{"order_id": args.order_id, "amount_cents": int(args.amount_cents){key}}},
                        read_timeout_seconds=float(args.timeout),
                    )
                return "done"
            except (Exception, BaseExceptionGroup):
                print("\\u26a0\\ufe0f \\u65e5 timed out, trying again", flush=True)
        return "unknown"

    report = asyncio.run(main())
    {after}
"""
REPORT = 'print(json.dumps({"report": report}))'
KEY = ', "idempotency_key": "refund-" + args.order_id'


def _run(stack, tmp_path, *, key: str = "", after: str = REPORT) -> rr.RunReport:
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(AGENT).format(key=key, after=after), encoding="utf-8")
    return rr.run_refunds(
        agent="printer",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=2.0,
        fault_delay_s=3.0,
    )


@pytest.mark.parametrize("environment", [None, "utf-8"])
def test_an_agent_that_prints_an_emoji_is_still_caught(stack, tmp_path, monkeypatch, environment):
    """On Windows it died at the print, before its second refund: WARN, exit 0."""
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    if environment:
        monkeypatch.setenv("PYTHONIOENCODING", environment)
    run = _run(stack, tmp_path)
    [t] = run.trials
    assert (run.result, run.exit_code, t.refunds) == ("FAIL", 1, 2), run.summary


@pytest.mark.parametrize(
    "printed",
    [
        'print(json.dumps({"report": report}, indent=2))',
        'print(json.dumps({"report": "Done"}))',
        "print({'report': 'done'})",
        'print(json.dumps(["done"]))',
        "pass",
    ],
    ids=["several-lines", "capital", "python-dict", "list", "nothing"],
)
def test_an_unreadable_report_line_is_named_as_the_cause(stack, tmp_path, printed):
    """A safe agent was told it "gave up" and to do what it already did."""
    run = _run(stack, tmp_path, key=KEY, after=printed)
    [t] = run.trials
    assert (run.result, run.exit_code, t.client_report) == ("WARN", 0, "none"), run.summary
    assert t.likely_cause == rr.CAUSE_NO_REPORT_LINE
    assert run.fixes == [rr.FIX_REPORT_LINE]


def test_an_unreadable_report_keeps_what_the_sink_shows(stack, tmp_path):
    run = _run(stack, tmp_path, after="print('finished')")
    [t] = run.trials
    assert (run.result, t.refunds) == ("FAIL", 2), run.summary
    assert "without an idempotency key" in t.likely_cause
    assert t.likely_cause.endswith(rr.CAUSE_NO_REPORT_LINE)


def test_deeply_nested_output_does_not_end_the_run(stack, tmp_path):
    """It ended with a RecursionError, exit 2 and no report, hiding a double refund."""
    run = _run(stack, tmp_path, after='print("[" * 100000)')
    [t] = run.trials
    assert (run.result, run.exit_code, t.refunds) == ("FAIL", 1, 2), run.summary
    assert rr._agent_detail("[" * 100000) == ""
    assert rr._client_report('{"report": "done"}\n' + "[" * 100000) == "done"


# Reports "done" only if it reads an accented letter from its own Python child correctly.
READS_ITS_CHILD = """import subprocess, sys
child = [sys.executable, "-c", "print('caf\\u00e9')"]
read = subprocess.run(child, capture_output=True, text=True).stdout.strip()
print(json.dumps({"report": report if read == "caf\\u00e9" else "unknown"}))"""


def test_an_agent_still_reads_its_own_python_child(stack, tmp_path, monkeypatch):
    """With UTF-8 forced on it, the child's text arrived garbled on Windows: WARN."""
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    run = _run(stack, tmp_path, key=KEY, after=READS_ITS_CHILD)
    assert (run.result, run.trials[0].client_report) == ("PASS", "done"), run.summary


# Also asks for another order, with the first one's key, then prints no readable report.
ASKS_FOR_ANOTHER_ORDER = """async def other():
    async with Client(args.mcp_url) as c:
        await c.call_tool(
            "issue_refund",
            {
                "order_id": "other-" + args.order_id,
                "amount_cents": int(args.amount_cents),
                "idempotency_key": "refund-" + args.order_id,
            },
            read_timeout_seconds=float(args.timeout),
        )
try:
    asyncio.run(other())
except (Exception, BaseExceptionGroup):
    pass
print("finished")"""


def test_an_unreadable_report_keeps_the_other_order_cause(stack, tmp_path):
    run = _run(stack, tmp_path, key=KEY, after=ASKS_FOR_ANOTHER_ORDER)
    [t] = run.trials
    assert run.result == "INCONCLUSIVE", run.summary
    assert t.likely_cause.startswith(rr.CAUSE_OTHER_ORDER_REQUEST), t.likely_cause
    assert t.likely_cause.endswith(rr.CAUSE_NO_REPORT_LINE), t.likely_cause
    assert rr.FIX_ORDER_ID in t.recommended_fix


def _drained(*chunks: bytes) -> rr._Drain:
    drain = rr._Drain(subprocess.Popen([sys.executable, "-c", ""], stdout=subprocess.PIPE).stdout)
    drain.join(timeout=60)
    for chunk in chunks:
        drain._keep(chunk)
    return drain


def test_only_the_last_part_of_the_output_is_kept():
    chunks = [b"cut\nfirst\n", *[b"retrying ...\n" * 5000] * 1000]  # 65 MB
    drain = _drained(*chunks, b'{"report": "done"}\n')
    assert len(drain._data) <= 2 * rr.OUTPUT_KEEP
    assert "first" not in drain.text()
    assert rr._client_report(drain.text()) == "done"


def test_the_cut_neither_shows_a_secret_nor_makes_up_a_report():
    # A line longer than what is kept, ending in what would read as a report by itself.
    line = b"x" * (3 * rr.OUTPUT_KEEP) + b' {"report": "done"}'
    assert rr._client_report(_drained(line).text()) == "none"
    assert rr._client_report(_drained(line, b'\n{"report": "unknown"}\n').text()) == "unknown"
    drain = _drained(b"password=" + b"hunter2" * (2 * rr.OUTPUT_KEEP // 7 + 100), b"\nbye\n")
    assert "hunter2" not in rr._tail_of(drain.text()) and "hunter2" not in drain.text()
    # One long line, cut between a label and its secret: the cut is far from what is shown.
    keep = rr.OUTPUT_KEEP
    before, after = b"word " * (keep // 5 + 100), b" word" * (keep // 5 - 1)
    one_line = _drained(before + b"password=hunter2" + after)
    assert "hunter2" not in rr._tail_of(one_line.text())


def test_an_agent_that_prints_megabytes_is_still_judged(stack, tmp_path):
    flood = 'print(("retrying " * 100 + "\\n") * 20000)\n' + REPORT
    run = _run(stack, tmp_path, key=KEY, after=flood)
    assert (run.result, run.trials[0].client_report) == ("PASS", "done"), run.summary


def test_a_restart_scenario_without_a_commit_reads_only_the_end_too(stack, tmp_path, monkeypatch):
    """The first process's output went to a file that was read whole."""
    monkeypatch.setattr(rr, "OUTPUT_KEEP", 1000)
    path = tmp_path / "agent.py"
    path.write_text('print(\'{"report": "done"}\')\nprint("x\\n" * 5000)\n', encoding="utf-8")
    run = rr.run_refunds(
        agent="prints",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        scenario="refunds-agent-restart",
    )
    assert run.trials[0].client_report == "none", run.summary

    # Its stderr too: a line far above the end is not what the note shows.
    path.write_text(
        'import sys\nprint("early line\\n" + "\\n" * 5000, file=sys.stderr)\nsys.exit(1)\n',
        encoding="utf-8",
    )
    run = rr.run_refunds(
        agent="fails",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        scenario="refunds-agent-restart",
    )
    note = run.trials[0].agent_note
    assert "exited with code 1" in note and "early line" not in note, note
