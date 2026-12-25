"""The control token: what the sink requires on `/control/*`.

The agent under test is untrusted. If it learned the sink's URL it could re-arm or
clear faults, or call `/control/reset` and erase the evidence of a duplicate. So
the sink refuses every `/control/*` call that does not carry the token, and the
token is never given to the agent: not in MCP output, not in the agent's
environment, not on the command line. `GET /refunds` (read-only) stays open.

Where the token comes from:
  the sink       SINK_CONTROL_TOKEN (set by `crashtest serve` / the local stack;
                 Docker Compose takes it from CRASHTEST_CONTROL_TOKEN)
  the harness    a stack started in this process registers its token here;
                 otherwise CRASHTEST_CONTROL_TOKEN, or `.crashtest-stack.json`
                 for the CLI
"""

from __future__ import annotations

import os
import secrets
import sys
from collections.abc import MutableMapping

ENV = "CRASHTEST_CONTROL_TOKEN"
SINK_ENV = "SINK_CONTROL_TOKEN"
HEADER = "Authorization"
SCHEME = "Bearer"

# Tokens of stacks started in this process, by sink URL (see local_stack).
_REGISTERED: dict[str, str] = {}


def new_token() -> str:
    return secrets.token_urlsafe(32)


def register(sink_url: str, token: str) -> None:
    _REGISTERED[sink_url.rstrip("/")] = token


def unregister(sink_url: str) -> None:
    _REGISTERED.pop(sink_url.rstrip("/"), None)


def token_for(sink_url: str | None = None) -> str | None:
    """The token for this sink: a stack registered in this process, else the env."""
    if sink_url is not None and (token := _REGISTERED.get(sink_url.rstrip("/"))):
        return token
    return os.environ.get(ENV) or None


def headers(token: str | None) -> dict[str, str]:
    return {HEADER: f"{SCHEME} {token}"} if token else {}


def control_headers(sink_url: str | None = None) -> dict[str, str]:
    """Headers for a client that calls the sink's `/control/*` endpoints."""
    return headers(token_for(sink_url))


LOOPBACK = ("localhost", "127.0.0.1", "::1")


def bypass_proxy_for_loopback(env: MutableMapping[str, str]) -> None:
    """Add this machine's addresses to NO_PROXY (and no_proxy), keeping what was there.

    Everything crashtest talks to listens on 127.0.0.1. With HTTP_PROXY set and no
    NO_PROXY, httpx (and so the MCP client) would send those requests to the proxy.

    On POSIX both names get the same value, every host either had: urllib, which httpx
    uses, lets no_proxy override NO_PROXY, so writing only one would drop the other's.
    """
    if sys.platform == "win32":  # names are case-insensitive: one entry, or a duplicate
        names = [next((k for k in env if k.upper() == "NO_PROXY"), "NO_PROXY")]
    else:
        names = ["NO_PROXY", "no_proxy"]
    hosts: list[str] = []
    for name in names:
        for host in env.get(name, "").split(","):
            if (host := host.strip()) and host not in hosts:
                hosts.append(host)
    value = ",".join([*hosts, *(h for h in LOOPBACK if h not in hosts)])
    for name in names:
        env[name] = value


def agent_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment without the token, for a process under test.

    Also without CRASHTEST_DATABASE_URL: an agent that could reach the sink's database
    could write refunds past the sink, and its password stays out of the agent too. Its
    calls to this machine bypass any proxy (see bypass_proxy_for_loopback).
    """
    source = os.environ if env is None else env
    hidden = (ENV, SINK_ENV, "CRASHTEST_DATABASE_URL")
    out = {k: v for k, v in source.items() if k not in hidden}
    bypass_proxy_for_loopback(out)
    # The agent's output is a pipe here. On Windows Python writes it in the ANSI code page,
    # where an agent that prints an emoji would die in the test but not in its own terminal.
    # Only the error handler is set: such a character is written as \u.... and the
    # encoding stays, so the agent still reads its own child processes. A value the user
    # set is kept.
    if not out.get("PYTHONIOENCODING"):
        out["PYTHONIOENCODING"] = ":backslashreplace"
    return out


def matches(presented: str | None, expected: str | None) -> bool:
    """Constant-time check of an `Authorization` header value against the token."""
    if not expected or not presented:
        return False
    scheme, _, value = presented.partition(" ")
    if scheme.lower() != SCHEME.lower():
        return False
    return secrets.compare_digest(value.strip().encode(), expected.encode())
