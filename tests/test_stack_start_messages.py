"""What the local stack says when one of its servers does not start.

"May be too busy" only when the server is still running and never answered in time; a
server that exited says so with its exit code, and one that answers with an error status
says which (December 2026: the message ended in ": None" for an HTTP 500).
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from crashtest.experiment import local_stack as ls


class _Proc:
    """Stands in for a server's subprocess.Popen."""

    def __init__(self, returncode: int | None) -> None:
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Error500(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (the stdlib's name)
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def error_500() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Error500)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/health"
    finally:
        server.shutdown()
        server.server_close()


def test_a_sink_that_exited_says_so_with_its_code():
    url = f"http://127.0.0.1:{_closed_port()}/health"
    with pytest.raises(RuntimeError) as err:
        ls._wait_for_http(url, timeout_s=5, proc=_Proc(3), name=ls.SINK_NAME)  # type: ignore[arg-type]
    text = str(err.value)
    assert "the sink" in text and "exited with code 3" in text
    assert ls.TOO_BUSY not in text


def test_a_sink_that_answers_500_says_so_and_not_none(error_500):
    with pytest.raises(RuntimeError) as err:
        ls._wait_for_http(error_500, timeout_s=1, proc=_Proc(None), name=ls.SINK_NAME)  # type: ignore[arg-type]
    text = str(err.value)
    assert "answered HTTP 500" in text
    assert "None" not in text and ls.TOO_BUSY not in text


def test_a_sink_still_running_that_never_answered_may_be_busy():
    url = f"http://127.0.0.1:{_closed_port()}/health"
    with pytest.raises(RuntimeError) as err:
        ls._wait_for_http(url, timeout_s=1, proc=_Proc(None), name=ls.SINK_NAME)  # type: ignore[arg-type]
    text = str(err.value)
    assert text.startswith("the sink") and "did not answer" in text
    assert text.endswith(ls.TOO_BUSY) and "None" not in text


def test_an_mcp_server_that_exited_says_so_with_its_code():
    with pytest.raises(RuntimeError) as err:
        ls._wait_for_port(_closed_port(), timeout_s=5, proc=_Proc(1), name=ls.MCP_NAME)  # type: ignore[arg-type]
    text = str(err.value)
    assert "the MCP server" in text and "exited with code 1" in text
    assert ls.TOO_BUSY not in text


def test_an_mcp_server_still_running_whose_port_stayed_closed_may_be_busy():
    with pytest.raises(RuntimeError) as err:
        ls._wait_for_port(_closed_port(), timeout_s=1, proc=_Proc(None), name=ls.MCP_NAME)  # type: ignore[arg-type]
    text = str(err.value)
    assert "the MCP server" in text and "did not open within 1 s" in text
    assert text.endswith(ls.TOO_BUSY)
