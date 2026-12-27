"""Ctrl+C while the stack's servers are being started leaves none of them running."""

from __future__ import annotations

import signal
import subprocess

import pytest

from crashtest.experiment import local_stack as ls


@pytest.mark.parametrize("module", ["crashtest.sink", "crashtest.refund_mcp.server"])
def test_ctrl_c_as_a_server_starts_leaves_it_stopped(stack, monkeypatch, module):
    """The signal lands after the process exists and before `local_stack` has noted it."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to start a sink on")
    started: list[subprocess.Popen] = []

    class Interrupted(subprocess.Popen):
        def __init__(self, args, *a, **k):
            super().__init__(args, *a, **k)
            if not started and list(args)[-1] == module:
                started.append(self)
                signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(ls.subprocess, "Popen", Interrupted)
    try:
        with pytest.raises(KeyboardInterrupt), ls.local_stack(database_url=stack.database_url):
            pass
        [server] = started
        server.wait(timeout=15)  # TimeoutExpired: it was left running
    finally:
        for p in started:
            p.kill()
