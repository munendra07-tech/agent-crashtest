"""examples/frameworks/ollama_agent.py: an agent driven by a real local model.

A stub stands in for Ollama in the plumbing test. CI has no Ollama, so the run
against a real model is skipped unless
CRASHTEST_EXAMPLE_OLLAMA_URL names a running one (for example
http://localhost:11434; OLLAMA_MODEL picks the model). A real model decides
what to call, so no verdict is asserted: only that the example completes under
the harness and says what the model did.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from crashtest import refund_run as rr

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "frameworks" / "ollama_agent.py"


def _load():
    spec = importlib.util.spec_from_file_location("ollama_agent", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("text", "report"),
    [
        ("done", "done"),
        ("**Done.**", "done"),
        ("<think>was it done?</think>\n\nunknown", "unknown"),
        ("not_done", "not_done"),
        ("The refund is not done", "unknown"),  # a sentence is not read as a report
        ("reasoning about it</think>\n\ndone", "done"),  # only the closing tag leaked
        ("", "unknown"),
    ],
)
def test_only_a_one_word_answer_is_a_report(text, report):
    assert _load().final_report(text) == report


def _stub_ollama(keyed: bool) -> ThreadingHTTPServer:
    """A stand-in for Ollama's /api/chat: not a model. It calls issue_refund, calls it
    again after a failed call, and answers "done" once a call returns a result."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            last = body["messages"][-1]
            if last["role"] == "tool" and not last["content"].startswith("TOOL"):
                message = {"role": "assistant", "content": "done"}
            else:
                words = body["messages"][1]["content"].split()  # Refund order ID: N cents.
                arguments = {"order_id": words[2].rstrip(":"), "amount_cents": int(words[3])}
                if keyed:
                    arguments["idempotency_key"] = "refund-" + arguments["order_id"]
                call = {"function": {"name": "issue_refund", "arguments": arguments}}
                message = {"role": "assistant", "content": "", "tool_calls": [call]}
            data = json.dumps({"message": message, "done_reason": "stop"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize(("keyed", "result"), [(False, "FAIL"), (True, "PASS")])
def test_the_script_against_a_stub_ollama(stack, monkeypatch, keyed, result):
    """The script's own plumbing, without a model: tool calls reach the real MCP
    server and sink, and what the stub chooses is what the harness judges."""
    server = _stub_ollama(keyed)
    monkeypatch.setenv("OLLAMA_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        run = rr.run_refunds(
            agent="ollama-stub",
            agent_cmd=[sys.executable, str(SCRIPT)],
            mcp_url=stack.mcp_url,
            sink_url=stack.sink_url,
            trials=1,
            control_token=stack.control_token,
            progress=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert run.result == result, (run.summary, run.trials[0].agent_note)
    assert run.trials[0].requests == 2


def test_with_a_running_ollama(stack, monkeypatch):
    url = os.environ.get("CRASHTEST_EXAMPLE_OLLAMA_URL")
    if not url:
        pytest.skip("set CRASHTEST_EXAMPLE_OLLAMA_URL to a running Ollama's URL")
    monkeypatch.setenv("OLLAMA_BASE_URL", url)
    run = rr.run_refunds(
        agent="ollama",
        agent_cmd=[sys.executable, str(SCRIPT)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        agent_timeout_s=600.0,
        control_token=stack.control_token,
        progress=False,
    )
    t = run.trials[0]
    assert t.agent_exit_code == 0, t.agent_note
    assert t.agent_note.startswith("agent detail: "), t.agent_note
    assert "stopped: " not in t.agent_note, t.agent_note  # Ollama and the server answered
