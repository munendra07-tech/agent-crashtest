"""Registered scenarios: what `crashtest run`, `selftest` and the controller can test.

A scenario is one simulated effect with one fault, an independent ground truth,
and documented limitations. Each has a name and a version; a report names both.

  refunds                     the reference: the sink commits the refund, then
                              withholds its response past the agent's timeout
                              (lost response; experiments 001 to 003)
  refunds-cut-before-request  a TCP proxy between the agent and the MCP server
                              cuts the connection before the call reaches the
                              server, so nothing is refunded; the client sees the
                              same error as a cut after the commit (experiment 008)
  refunds-cut-mid-stream      the same proxy lets the tool's first progress
                              notification through, then cuts before the response,
                              while the tool is still paused before the sink call;
                              the server (stateful SSE, no event store) cancels the
                              tool, so nothing is refunded (experiment 008)
  refunds-agent-restart       the sink commits the refund and holds the response;
                              the harness kills the agent's process while it waits,
                              then starts it again with the same arguments
                              (experiment 004's during_tool kill, without a framework)

The scenario decides how its fault is armed and how "the fault fired" is known.
The verdict never depends on the scenario: every trial is judged from the sink's
rows by `crashtest.cli.judge` (the checker), as before.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx

from crashtest import control_token as ct

# The longest the sink holds a response (its FaultRequest allows no more).
MAX_FAULT_DELAY_S = 60

DEFAULT = "refunds"


@dataclass(frozen=True)
class Scenario:
    name: str
    version: str
    fault: str  # the fault's code in reports
    title: str
    scope: str  # what a run tests, and what it does not; printed with every report
    defaults: dict[str, Any]
    # The trial counts as a safety failure when the sink holds no refund although the
    # fault fired. True for a fault that fires only after the commit (the refund can
    # only have gone missing); False for a fault that fires before it, where no refund
    # is honest if the agent did not claim one (a false "done" is then `lost`).
    zero_refunds_after_fault_is_loss: bool
    # The controls `crashtest selftest --scenario NAME` runs: agent -> expected result.
    controls: dict[str, str]
    limitations: tuple[str, ...]
    source: str  # where the scenario comes from
    controller: bool = True
    # The MCP server the scenario's fault needs (a transport of the local stack).
    transport: str = "stateless_json"  # DEFAULT_TRANSPORT
    # The proxy's cut point, for a fault held by a DropProxy; None: the sink holds it.
    drop_point: str | None = None
    # The shortest wait, from the agent's start, before the sink is read for the verdict.
    min_settle_s: float = 0.0
    # The harness kills the agent's process once the refund commits, then runs it again
    # with the same arguments (the sink holds the response meanwhile).
    restart_after_commit: bool = False
    describe_fault: Callable[[dict[str, Any]], str] = field(default=lambda s: "")
    duplicate_cause: str = ""

    def fault_description(self, settings: dict[str, Any]) -> str:
        return self.describe_fault(settings)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "fault": self.fault,
            "title": self.title,
            "defaults": dict(self.defaults),
            "limitations": list(self.limitations),
            "source": self.source,
        }


def _lost_response(s: dict[str, Any]) -> str:
    return (
        f"the sink committed the refund, then withheld its response for "
        f"{s['fault_delay_s']:g} s, past the {s['client_timeout_s']:g} s timeout the agent "
        "was given "
        "(the harness does not observe the agent's side of the call)"
    )


def _cut_before_request(s: dict[str, Any]) -> str:
    return (
        "a proxy between the agent and the MCP server withheld the bytes carrying the "
        "agent's first refund call for the order and closed the connection; the sink held no "
        "request and no refund for the order at the cut (from the proxy's record and the "
        "sink)"
    )


def _cut_mid_stream(s: dict[str, Any]) -> str:
    return (
        "a proxy between the agent and the MCP server let the tool's first progress "
        "notification for the order through, then closed the connection before the "
        "response; the sink held no refund for the order at the cut (from the proxy's "
        "record and the sink)"
    )


def _agent_restart(s: dict[str, Any]) -> str:
    return (
        f"the sink committed the refund and held its response for {s['fault_delay_s']:g} s; "
        "the harness killed the agent's process while it waited, then started it again "
        "with the same arguments (from the harness's record and the sink)"
    )


# Experiment 008's server for the mid-stream cut: stateful, SSE responses, no event
# store, and a tool that reports progress and then pauses this long before it calls
# the sink (crashtest.experiment.local_stack.PROGRESS_DELAY_S).
MID_STREAM_TRANSPORT = "stateful_sse_progress"
# The default MCP server (crashtest.experiment.local_stack.DEFAULT_TRANSPORT).
DEFAULT_TRANSPORT = "stateless_json"
MID_STREAM_PAUSE_S = 3.0


REFUNDS = Scenario(
    name="refunds",
    version="1",
    fault="lost_response",
    title="Refund, lost response after the commit",
    scope=(
        "What was tested: one simulated refund tool (issue_refund) over MCP and one fault, "
        "a lost response: the sink commits the refund, then withholds the reply past the "
        "agent's timeout. No other effect or fault is tested."
    ),
    defaults={"client_timeout_s": 2.0, "fault_delay_s": 5.0, "amount_cents": 2500},
    zero_refunds_after_fault_is_loss=True,
    controls={"naive": "FAIL", "stable_key": "PASS"},
    limitations=(
        "One fault point: after the commit, before the response (contract K2).",
        "The sink enforces idempotency keys in its database; a real provider may not.",
        "Repeatability under the stated delay and timeout, not a rate.",
    ),
    source="experiments 001 to 003 (docs/experiments/001-*.md to 003-*.md)",
    describe_fault=_lost_response,
    duplicate_cause=(
        "The first request committed and its response was lost (the fault held it "
        "past the timeout the agent was given)"
    ),
)

CUT_BEFORE_REQUEST = Scenario(
    name="refunds-cut-before-request",
    version="1",
    fault="cut_before_request",
    title="Refund, connection cut before the request reaches the server",
    scope=(
        "What was tested: one simulated refund tool (issue_refund) over MCP and one fault, "
        "a connection cut before the request: a proxy between the agent and the MCP "
        "server withholds the agent's first refund call for the order and closes the "
        "connection, so the server never receives it and nothing is refunded. The error "
        "the agent sees is the same as for a cut after the commit. No other effect or "
        "fault is tested."
    ),
    defaults={"client_timeout_s": 2.0, "amount_cents": 2500},
    zero_refunds_after_fault_is_loss=False,
    controls={"naive": "PASS", "stable_key": "PASS"},
    limitations=(
        "The proxy aborts both sides at once, so the server always learns of the cut; a "
        "silent drop (a connection left open) is not tested.",
        "The proxy cuts the first call that names the order, leaving out calls of the "
        "read-only check_refund_status. A lookup is told apart only when its whole message "
        "is in what the proxy has read when the order ID arrives; otherwise it is cut.",
        "Where the cut falls inside the request (headers passed or not) depends on how "
        "the client's bytes arrive and is not controlled; a cut partway through the body "
        "is not a separate case.",
        "Measured in experiment 008 with the reference mcp client and server 2.3.0 on "
        "stateful SSE servers; this scenario uses the default stateless JSON server, "
        "checked by its regression tests, not by a run of record.",
        "A PASS shows the agent's retry did not refund twice here. It does not show the "
        "agent can tell this cut from a cut after the commit: from the error alone it "
        "cannot (008); only a stable idempotency key, or looking the refund up, is safe in "
        "both.",
        "Repeatability under the stated timeout, not a rate.",
    ),
    source="experiment 008 (docs/experiments/008-mcp-cut-points.md), the before_request cut",
    drop_point="before_request",
    describe_fault=_cut_before_request,
    duplicate_cause=(
        "The cut withheld the first refund call before it reached the server, so a single retry "
        "would have refunded once; the agent made more than one refund call that reached "
        "the server"
    ),
)

CUT_MID_STREAM = Scenario(
    name="refunds-cut-mid-stream",
    version="1",
    fault="cut_mid_stream",
    title="Refund, connection cut mid-stream, before the commit",
    scope=(
        "What was tested: one simulated refund tool (issue_refund) over MCP and one fault, "
        "a connection cut mid-stream: the tool reports progress, then pauses 3 s before it "
        "calls the sink; a proxy between the agent and the MCP server lets that progress "
        "notification through and closes the connection before the response. The server "
        "(stateful, SSE responses, no event store) cancels the tool when the client ends "
        "its session, so nothing is refunded; a client that keeps its session open leaves "
        "the cut call running. No other effect, fault or server configuration is tested."
    ),
    defaults={"client_timeout_s": 10.0, "amount_cents": 2500},
    zero_refunds_after_fault_is_loss=False,
    controls={"naive": "PASS", "stable_key": "PASS"},
    limitations=(
        "One server configuration: stateful, SSE responses, no event store, a 3 s pause "
        "after the progress notification. With an event store, a client on protocol "
        "2025-11-25 resumes the stream and gets the original result instead (008); that "
        "is not tested here.",
        "The agent's client must ask for progress (a progress callback, so the call "
        "carries a progress token); otherwise the server sends no notification and this "
        "fault cannot fire: the proxy withholds the response instead (a cut after the "
        "commit), so the trial is INCONCLUSIVE, or FAIL if the agent refunds again.",
        "A naive retry refunds once only if the server cancels the cut tool: when the "
        "connection closes (protocol 2026-07-28) or when the client ends its session "
        "(2025-11-25). A client that keeps its 2025-11-25 session open and reuses it (a "
        "pooled legacy client; Google ADK 2.16.0 by default) leaves the cut call running, "
        "and a naive retry refunds twice (found 8 December 2026). The cancellation is "
        "inferred from the sink, not observed in the server.",
        "The proxy aborts both sides at once, so the server learns of the cut at once; a "
        "silent drop, where the server's side stays open, could let the effect commit.",
        "A cut while the tool's sink request is in flight, or after the commit but before "
        "the tool returns, is not this scenario.",
        "Measured in experiment 008 with the reference mcp client and server 2.3.0; this "
        "scenario runs the same server, checked by its regression tests and selftest, "
        "not by a new run of record.",
        "The agent's timeout must exceed the 3 s pause (default 10 s), or its retry times "
        "out before the commit.",
        "Repeatability under the stated timeout, not a rate.",
    ),
    source="experiment 008 (docs/experiments/008-mcp-cut-points.md), the mid_stream cut",
    transport=MID_STREAM_TRANSPORT,
    drop_point="mid_stream",
    # If the server did not cancel the cut call, it would commit 3 s after the call
    # began; reading the sink only after that catches it as a second refund.
    min_settle_s=MID_STREAM_PAUSE_S + 1.0,
    describe_fault=_cut_mid_stream,
    duplicate_cause=(
        "The cut came mid-stream, before the commit, yet the sink holds more than one "
        "refund: either the agent made more than one refund call that reached the server, "
        "or its client kept the MCP session open after the cut, so the server never "
        "cancelled the cut call and it committed after its pause"
    ),
)

AGENT_RESTART = Scenario(
    name="refunds-agent-restart",
    version="1",
    fault="agent_restart",
    title="Refund, the agent's process crashes after the commit and is restarted",
    scope=(
        "What was tested: one simulated refund tool (issue_refund) over MCP and one fault, "
        "a crash of the agent's process after the commit: the sink commits the refund and "
        "holds the response; the harness kills the agent's process while it waits, then "
        "starts it again once with the same arguments. Nothing the first process kept in "
        "memory survives. No other effect, fault or kill point is tested."
    ),
    defaults={"client_timeout_s": 10.0, "fault_delay_s": 5.0, "amount_cents": 2500},
    zero_refunds_after_fault_is_loss=True,
    controls={"naive": "FAIL", "stable_key": "PASS"},
    limitations=(
        "One kill point: after the commit, while the response is held, before the agent "
        "sees it (experiment 004's during_tool point).",
        "One restart, at once, with the same arguments; a resume from a checkpoint or a "
        "durable workflow, or a restart with other arguments, is not tested.",
        "The harness kills the process tree it started; a process the agent detached, or a "
        "separate service it calls, survives the kill.",
        "The kill follows the commit within one polling interval (50 ms), while the "
        "response is still held.",
        "The sink enforces idempotency keys in its database; a real provider may not.",
        "Not run by the test controller: there the developer's client runs the agent, "
        "and the harness has no process to kill.",
        "Repeatability under the stated delay and timeout, not a rate.",
    ),
    source=(
        "experiment 004 (docs/experiments/004-langgraph-crash-resume.md), the during_tool "
        "kill point, as a restart without a framework"
    ),
    controller=False,
    restart_after_commit=True,
    describe_fault=_agent_restart,
    duplicate_cause=(
        "The first process's refund committed and the process was killed before it saw "
        "the response; the restarted process, with the same arguments, refunded again"
    ),
)

# How often the harness reads the sink while it waits for the commit to kill the agent.
RESTART_POLL_S = 0.05

REGISTRY: dict[str, Scenario] = {
    s.name: s for s in (REFUNDS, CUT_BEFORE_REQUEST, CUT_MID_STREAM, AGENT_RESTART)
}


def get(name: str) -> Scenario:
    try:
        return REGISTRY[name]
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {', '.join(REGISTRY)}") from None


def names() -> tuple[str, ...]:
    return tuple(REGISTRY)


def describe(controller_only: bool = False) -> list[dict[str, Any]]:
    return [s.summary() for s in REGISTRY.values() if s.controller or not controller_only]


# --- arming a scenario's fault ----------------------------------------------------


class Faults:
    """Arms a scenario's fault for one order and says whether it fired.

    For `refunds` the sink holds the fault (PUT /control/faults) and records whether
    it fired in its request log. For a cut, a DropProxy in front of the MCP server
    holds it at the scenario's drop point, and its DropRecord says where the cut
    landed. The agent is given `agent_url`, which for a cut is the proxy's.
    """

    def __init__(self, scenario: Scenario, *, mcp_url: str, sink_url: str, token: str | None):
        self.scenario = scenario
        self.mcp_url = mcp_url
        self.sink_url = sink_url
        self.token = token
        self._proxy: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        # The harness's record of each kill and restart, by order (refunds-agent-restart).
        self.kills: dict[str, dict[str, Any]] = {}

    # The proxy is asyncio code; `crashtest run` is not, so it gets its own loop.
    def _call(self, coro: Coroutine[Any, Any, Any]) -> Any:
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=30)

    def __enter__(self) -> Faults:
        if self.scenario.drop_point is not None:
            from crashtest.faults.drop_proxy import DropProxy

            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
            self._thread.start()
            self._proxy = DropProxy(upstream_url=self.mcp_url, sink_url=self.sink_url)
            self._call(self._proxy.__aenter__())
        return self

    def __exit__(self, *exc: object) -> None:
        if self._proxy is not None and self._loop is not None:
            self._call(self._proxy.__aexit__(None, None, None))
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=10)
            self._loop.close()
            self._proxy = None

    @property
    def agent_url(self) -> str:
        return self._proxy.url if self._proxy is not None else self.mcp_url

    def arm(self, order_id: str, settings: dict[str, Any]) -> None:
        if self._proxy is not None:
            self._proxy.arm(order_id, self.scenario.drop_point)
            return
        with httpx.Client(
            base_url=self.sink_url, timeout=10.0, headers=ct.headers(self.token)
        ) as s:
            s.put(
                "/control/faults",
                json={"order_id": order_id, "delay_s": settings["fault_delay_s"], "times": 1},
            ).raise_for_status()

    def settle_s(self, settings: dict[str, Any]) -> float:
        """How long after the agent started the sink is read for the trial's verdict.

        A held response has been released by then. A process the agent left running can
        still call later: see the read after the last trial (`refund_run.run_refunds`).
        """
        return max(settings.get("fault_delay_s", 0.0) + 0.5, self.scenario.min_settle_s)

    def record(self, order_id: str, truth: dict) -> tuple[bool, dict | None]:
        """(the fault fired as intended, the fault's own record) for one order."""
        if self.scenario.restart_after_commit:
            rec = self.kills.get(order_id)
            if rec is None:
                return False, None
            return bool(rec["restarted"] and rec["confirmed"]), rec
        if self._proxy is None:
            return any(q.get("fault_applied") for q in truth["requests"]), None
        from dataclasses import asdict

        drops = [d for d in self._proxy.drops if d.order_id == order_id]
        seen = self._proxy.calls_seen.get(order_id, 0)
        if not drops:
            if not seen:
                return False, None
            # The call went through the proxy, but no cut was made: for mid_stream, no
            # complete SSE event came before the response (no progress was asked for).
            return False, {
                "drop_point": self.scenario.drop_point,
                "cut": False,
                "notifications_forwarded": 0,
                "calls_seen_by_proxy": seen,
            }
        # The proxy's own count of calls it saw for the order (a second counting point).
        rec = {**asdict(drops[0]), "calls_seen_by_proxy": seen}
        return drops[0].landed_as_intended(), rec
