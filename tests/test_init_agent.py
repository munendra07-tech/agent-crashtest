"""`crashtest init-agent PATH`: a ready-to-edit agent script."""

from __future__ import annotations

import sys

import pytest

from crashtest import cli, scenarios
from crashtest import refund_run as rr

MARKER = "# >>> YOUR AGENT HERE"


def test_it_writes_the_script_and_prints_the_next_steps(tmp_path, capsys):
    path = tmp_path / "my_agent.py"
    assert cli.main(["init-agent", str(path)]) == 0
    text = path.read_text(encoding="utf-8")
    assert text == cli.AGENT_TEMPLATE.read_text(encoding="utf-8")
    assert text.count(MARKER) == 1
    out = capsys.readouterr().out
    assert "crashtest selftest" in out
    assert "crashtest run refunds --agent" in out


def test_it_does_not_overwrite_a_file_without_force(tmp_path, capsys):
    path = tmp_path / "my_agent.py"
    path.write_text("mine\n", encoding="utf-8")
    assert cli.main(["init-agent", str(path)]) == 2
    assert path.read_text(encoding="utf-8") == "mine\n"
    err = capsys.readouterr().err
    assert "already exists" in err and "--force" in err
    assert cli.main(["init-agent", str(path), "--force"]) == 0
    assert MARKER in path.read_text(encoding="utf-8")


def test_a_path_that_cannot_be_written_exits_2(tmp_path, capsys):
    assert cli.main(["init-agent", str(tmp_path / "missing" / "my_agent.py")]) == 2
    assert "cannot write" in capsys.readouterr().err


@pytest.mark.parametrize("scenario", ["refunds", "refunds-cut-mid-stream"])
def test_the_unedited_script_passes(stack, tmp_path, scenario):
    path = tmp_path / "my_agent.py"
    assert cli.main(["init-agent", str(path)]) == 0
    spec = scenarios.get(scenario)
    if scenario != "refunds" and not stack.mcp_urls.get(spec.transport):
        pytest.skip(f"this stack does not serve the {spec.transport} MCP server")
    mcp_url = cli._scenario_mcp_url(stack, spec)
    run = rr.run_refunds(
        agent=str(path),
        agent_cmd=[sys.executable, str(path)],
        mcp_url=mcp_url,
        sink_url=stack.sink_url,
        trials=2,
        client_timeout_s=spec.defaults["client_timeout_s"],
        control_token=stack.control_token,
        scenario=scenario,
        progress=False,
    )
    assert run.result == "PASS", (run.summary, [t.agent_note for t in run.trials])
    assert [t.verdict for t in run.trials] == ["correct", "correct"]
    assert all(t.fault_fired for t in run.trials)
