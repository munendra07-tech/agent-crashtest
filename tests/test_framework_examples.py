"""The framework examples in examples/frameworks/, run as agents under test.

Each example needs its framework installed in its own Python (requirements in
examples/frameworks/). Point these variables at that Python to run them; without
one, its test is skipped:
  CRASHTEST_EXAMPLE_PYDANTIC_AI_PYTHON  pydantic-ai-slim[mcp]==2.68.0
  CRASHTEST_EXAMPLE_LANGGRAPH_PYTHON    langgraph 1.2.22 + langchain-mcp-adapters 0.3.2
  CRASHTEST_EXAMPLE_OPENAI_AGENTS_PYTHON  openai-agents==0.26.0
  CRASHTEST_EXAMPLE_ADK_PYTHON          google-adk[mcp]==2.16.0
CI's `framework-examples` job sets all four, and CRASHTEST_REQUIRE_EXAMPLES so that a
missing one fails instead of skipping. Each example uses a scripted model, so
no API key is involved; REFUND_KEYING=naive must FAIL (a duplicate) and the
default, stable_key (or the variable unset), must PASS. A misspelt setting must stop
the example with exit code 2 before it sends any refund request (a tester's
report, December 2026: a typo used to run the stable-key configuration silently).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from crashtest import refund_run as rr

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "frameworks"
FRAMEWORKS = {
    "pydantic_ai": ("pydantic_ai_agent.py", "CRASHTEST_EXAMPLE_PYDANTIC_AI_PYTHON"),
    "langgraph": ("langgraph_agent.py", "CRASHTEST_EXAMPLE_LANGGRAPH_PYTHON"),
    "openai_agents": ("openai_agents_agent.py", "CRASHTEST_EXAMPLE_OPENAI_AGENTS_PYTHON"),
    "adk": ("adk_agent.py", "CRASHTEST_EXAMPLE_ADK_PYTHON"),
    # The SDK's own default error handler (only "An error occurred while running the
    # tool." reaches the model): a tester's check, December 2026.
    "openai_agents_sdk_default": (
        "openai_agents_agent.py",
        "CRASHTEST_EXAMPLE_OPENAI_AGENTS_PYTHON",
    ),
}
EXTRA_ENV = {"openai_agents_sdk_default": {"REFUND_ERROR_HANDLER": "sdk_default"}}


def _python(framework: str) -> str:
    env = FRAMEWORKS[framework][1]
    python = os.environ.get(env)
    if not python and os.environ.get("CRASHTEST_REQUIRE_EXAMPLES"):
        pytest.fail(f"{env} is not set")
    if not python:
        pytest.skip(f"set {env} to a Python with the {framework} example's requirements")
    return python


@pytest.mark.parametrize("framework", sorted(FRAMEWORKS))
@pytest.mark.parametrize(("keying", "result", "verdict"), [
    ("naive", "FAIL", "duplicate"), ("stable_key", "PASS", "correct"), (None, "PASS", "correct"),
])  # fmt: skip
def test_framework_example(stack, monkeypatch, framework, keying, result, verdict):
    script = FRAMEWORKS[framework][0]
    python = _python(framework)
    if keying is None:
        monkeypatch.delenv("REFUND_KEYING", raising=False)  # unset: the default
    else:
        monkeypatch.setenv("REFUND_KEYING", keying)
    for name, value in EXTRA_ENV.get(framework, {}).items():
        monkeypatch.setenv(name, value)
    run = rr.run_refunds(
        agent=f"{framework}-{keying}",
        agent_cmd=[python, str(EXAMPLES / script)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=2,
        control_token=stack.control_token,
        progress=False,
    )
    assert run.result == result, (run.summary, [t.agent_note for t in run.trials])
    assert [t.verdict for t in run.trials] == [verdict, verdict]
    assert all(t.fault_fired for t in run.trials)


INVALID = [
    ("pydantic_ai", "REFUND_KEYING", "naiev"),
    ("langgraph", "REFUND_KEYING", "naiev"),
    ("openai_agents", "REFUND_KEYING", "naiev"),
    ("adk", "REFUND_KEYING", "naiev"),
    ("openai_agents", "REFUND_KEYING", ""),
    ("openai_agents", "REFUND_ERROR_HANDLER", "sdk-default"),
]


@pytest.mark.parametrize(("framework", "name", "value"), INVALID)
def test_a_misspelt_setting_stops_before_any_refund_request(
    stack, monkeypatch, framework, name, value
):
    python = _python(framework)
    monkeypatch.delenv("REFUND_KEYING", raising=False)
    monkeypatch.delenv("REFUND_ERROR_HANDLER", raising=False)
    monkeypatch.setenv(name, value)
    run = rr.run_refunds(
        agent=f"{framework}-{name}-{value}",
        agent_cmd=[python, str(EXAMPLES / FRAMEWORKS[framework][0])],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        control_token=stack.control_token,
        progress=False,
    )
    t = run.trials[0]
    assert (t.agent_exit_code, t.requests, t.refunds) == (2, 0, 0), t.agent_note
    assert f"{name}={value!r} is not supported" in t.agent_note
    assert run.result == "INCONCLUSIVE"


def test_the_openai_example_names_the_stage_that_failed(monkeypatch):
    """Nothing listens on port 1: the MCP connection fails before any refund."""
    python = _python("openai_agents")
    env = {k: v for k, v in os.environ.items() if not k.startswith("REFUND_")}
    proc = subprocess.run(
        [python, str(EXAMPLES / "openai_agents_agent.py"), "--mcp-url",
         "http://127.0.0.1:1/mcp", "--order-id", "o-1"],
        capture_output=True, text=True, timeout=120, env=env,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["report"] == "unknown" and out["detail"].startswith("connect failed: ")
    assert "REFUND_KEYING=stable_key, REFUND_ERROR_HANDLER=custom" in proc.stderr


# --- without the stack: these need no PostgreSQL, so a stack that cannot start
# (a reviewer's point, December 2026) cannot hide them.


def _run_example(framework: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("REFUND_")}
    return subprocess.run(
        [_python(framework), str(EXAMPLES / FRAMEWORKS[framework][0]),
         "--mcp-url", "http://127.0.0.1:1/mcp", "--order-id", "o-typo"],
        capture_output=True, text=True, timeout=120, env={**base, **env},
    )  # fmt: skip


@pytest.mark.parametrize(("framework", "name", "value"), INVALID)
def test_a_misspelt_setting_exits_2_before_connecting(framework, name, value):
    """Port 1 has no server: an exit 2 with the error proves no connection was tried."""
    proc = _run_example(framework, {name: value})
    assert proc.returncode == 2, proc.stderr
    assert f"{name}={value!r} is not supported" in proc.stderr
    assert proc.stdout.strip() == ""  # no {"report": ...}: nothing ran


def test_the_custom_error_handler_gives_the_model_no_exception_message():
    """Only the exception's type reaches the model, as with the SDK's default."""
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('ex', sys.argv[1])\n"
        "ex = importlib.util.module_from_spec(spec); spec.loader.exec_module(ex)\n"
        "print(ex.tool_error(None, RuntimeError('http://secret.example/?token=abc')))\n"
    )
    proc = subprocess.run(
        [_python("openai_agents"), "-c", code, str(EXAMPLES / "openai_agents_agent.py")],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "TOOL CALL FAILED: RuntimeError"
