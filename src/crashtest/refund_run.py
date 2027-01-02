"""`crashtest run <scenario>`: run an agent against a scenario's fault and report.

For each trial the harness picks a fresh order, arms the scenario's fault for it
(`refunds`: the sink commits the next refund, then holds its response past the
agent's timeout; `refunds-cut-before-request`: a proxy cuts the agent's first refund call
before it reaches the server; see `crashtest.scenarios`), runs the agent script
once, and reads the sink. Each trial is judged by the project's
checker (`crashtest.cli.judge`, which calls `crashtest.checker.classify`); this
module only adds up the verdicts and writes the report.

The report has three parts, kept apart: what was observed (the sink's rows and
what the harness saw), the likely cause (an inference from those facts), and the
recommended fix.

An agent is any script with this contract:
  arguments  --mcp-url URL --order-id ID --amount-cents N --timeout SECONDS
  stdout     the last line is one JSON object whose "report" is what the agent
             told its caller about the refund: "done", "unknown" or "not_done".
             Anything else, or no such line, counts as "none". An optional
             "detail" string (why the agent reported what it did) becomes the
             trial's note, marked as the agent's own words.
"""

from __future__ import annotations

import bisect
import contextlib
import contextvars
import copy
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal
from xml.etree import ElementTree as ET

import httpx

from crashtest import control_token as ct
from crashtest import scenarios
from crashtest.cli import judge
from crashtest.redact import WINDOW as REDACT_WINDOW
from crashtest.redact import env_secrets, secret_spans

# The two example agents, by the names `--agent` accepts.
BUILTIN_AGENTS = {
    "naive": "naive_retry_agent.py",
    "stable_key": "stable_key_agent.py",
}
REPORTS = ("done", "unknown", "not_done")

Result = Literal["PASS", "FAIL", "WARN", "INCONCLUSIVE"]

# Exit codes.
EXIT_PASS = 0
EXIT_SAFETY = 1  # a duplicate or lost refund (or, if asked, a report that contradicts the sink)
EXIT_ENVIRONMENT = 2  # the stack, the sink or the agent script could not be used
EXIT_FAULT_NOT_CONFIRMED = 3  # the fault never fired, so the trial tested nothing


# How long `crashtest run` keeps watching the sink after its last trial. A trial takes
# from under 1 s (the cut before the request) to about 6 s (a response held 5 s), and a
# call left running by an earlier trial is already seen while the later ones run.
DEFAULT_SETTLE_S = 10.0
# A day. Far longer waits overflow the system's sleep.
MAX_SETTLE_S = 86400
# Longer waits overflow too (on Windows, about 50 days turns into no wait at all).
MAX_AGENT_TIMEOUT_S = 86400
# The largest amount the sink's database column holds.
MAX_AMOUNT_CENTS = 2**31 - 1


class SetupError(Exception):
    """An environment or configuration problem: exit code 2."""


def find_builtin_agent(name: str) -> Path:
    """The example agent's file: in the installed package, or in a source checkout."""
    import crashtest

    filename = BUILTIN_AGENTS[name]
    package = Path(crashtest.__file__).resolve().parent
    for candidate in (package / "examples" / filename, package.parents[1] / "examples" / filename):
        if candidate.is_file():
            return candidate
    raise SetupError(f"the example agent {filename} is not installed with this package")


def resolve_agent(agent: str) -> Path:
    if agent in BUILTIN_AGENTS:
        return find_builtin_agent(agent)
    path = Path(agent)
    if not path.is_file():
        raise SetupError(
            f"--agent {agent!r} is neither {' nor '.join(BUILTIN_AGENTS)} nor a script file"
        )
    return path.resolve()


@dataclass
class Trial:
    number: int
    order_id: str
    refunds: int
    requests: int
    idempotency_keys: list[str | None]
    fault_fired: bool
    client_report: str
    report_matches_sink: bool
    verdict: str
    payload_ok: bool
    agent_exit_code: int | None
    agent_note: str
    elapsed_s: float
    likely_cause: str = ""
    recommended_fix: str = ""
    # The scenario's fault record beside the sink's rows (the cut: the proxy's), if any.
    fault_record: dict[str, Any] | None = None
    # Refunds the agent made during the trial for an order ID other than the trial's
    # (from the sink). They are counted in `refunds` and `requests` too.
    other_order_refunds: list[dict[str, Any]] = field(default_factory=list)
    # Its calls for another order ID that made no new refund: a replay or a conflict. Not
    # a duplicate in this run, but never a PASS. Counted in `requests` too.
    other_order_requests: list[dict[str, Any]] = field(default_factory=list)
    # Calls for this trial's order that reached the sink after the trial was judged, while
    # a later trial ran (`during_trial`). A refund among them is counted in `refunds`. A
    # call that made none is not a duplicate, but the run is then not a PASS.
    late_calls: list[dict[str, Any]] = field(default_factory=list)
    # Late calls kept apart from `late_calls` because they cannot change the count: the
    # sink replayed an idempotency key this trial had itself sent for its order before it
    # ended. Typically its last attempt, still being forwarded when the agent gave up on a
    # slow machine. A note, never a reason the run is not a PASS (added after 0.6.6).
    late_replays: list[dict[str, Any]] = field(default_factory=list)
    # The keys the trial sent for its own order before it ended (not in the JSON).
    keys_before_end: frozenset[str] = frozenset()
    # Whether no refund after the fault fired is a lost refund (see scenarios.Scenario).
    zero_refunds_after_fault_is_loss: bool = True
    # `refunds` only: one request, and the agent was still running when the held reply
    # was released, so it may have received it (`_still_running_at_release`).
    reply_may_have_arrived: bool = False
    # The agent exited normally, but its last line was no report that can be read (not in
    # the JSON report: `client_report` is "none" there).
    no_report_line: bool = False
    # Refund calls for the order that the MCP server refused (a key or an amount it cannot
    # pass on): no request reached the sink and no refund was made. The verdict ignores them.
    refused_calls: list[dict[str, Any]] = field(default_factory=list)
    # The harness stopped the agent, or a process it left running, at the agent timeout,
    # so what it would have done next is not known: the run is never a PASS or a WARN.
    stopped_at_agent_timeout: bool = False
    # Only a process it started was still running; the agent itself had exited. And the
    # limit, in seconds. (Neither is in the JSON report.)
    stopped_helper_only: bool = False
    agent_timeout_s: float = 0.0
    # Programs the agent left running, output closed, that were stopped after the
    # watching time.
    leftover_processes: list[str] = field(default_factory=list)
    # Requests for the order that the sink refused: the key is another refund's.
    key_conflicts: int = 0

    @property
    def changed_key_on_retry(self) -> bool:
        """A call with another key was refused after the sink had received a request."""
        return any(c.get("changed_key") for c in self.refused_calls)

    @property
    def safety_failure(self) -> bool:
        """The sink does not hold exactly one refund with the intended payload.

        For a fault that fires before the commit (the cut), no refund is a safety
        failure only when the agent claimed one (verdict `lost`).
        """
        if self.refunds > 1:
            return True
        # An agent that was itself stopped might still have retried: no refund is not yet
        # a loss. One that had finished, whatever its helper did, told its caller already.
        if self.stopped_at_agent_timeout and not self.stopped_helper_only and self.refunds == 0:
            return False
        if not self.payload_ok:
            return True
        # Its refunds were refused for their key, which is another order's, and it said
        # "done" (owner, 2 January 2027). A trial stopped at the time limit is not judged so.
        if (
            self.refunds == 0
            and self.key_conflicts
            and self.client_report == "done"
            and not self.stopped_at_agent_timeout
        ):
            return True
        if self.refunds == 0 and self.fault_fired:
            return self.zero_refunds_after_fault_is_loss or self.verdict == "lost"
        return False


# Version of the JSON report's layout. Keys are only ever added within a version.
REPORT_SCHEMA = "1"


def environment() -> dict[str, str]:
    """What ran the test, for reproducing it: versions and the OS, nothing personal.

    No host name, user name, paths or environment variables.
    """
    import platform
    from importlib import metadata

    def version(dist: str) -> str:
        try:
            return metadata.version(dist)
        except metadata.PackageNotFoundError:
            return "unknown"

    return {
        "agent_crashtest": version("agent-crashtest"),
        "mcp": version("mcp"),
        "python": platform.python_version(),
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
    }


@dataclass
class RunReport:
    agent: str
    trials: list[Trial]
    client_timeout_s: float
    fault_delay_s: float
    amount_cents: int
    fail_on_report_mismatch: bool = False
    # Which run this is and what drove it: `crashtest run` or the test controller.
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4()}")
    scenario: str = "refunds"
    scenario_version: str = "1"
    driver: Literal["run", "controller"] = "run"
    result: Result = "PASS"
    exit_code: int = EXIT_PASS
    summary: str = ""
    causes: list[str] = field(default_factory=list)
    fixes: list[str] = field(default_factory=list)
    # What a PASS does not show, from the sink's observations (never changes a result).
    caveats: list[str] = field(default_factory=list)
    # Refunds for other order IDs that came through a sink the agent does not have to
    # itself (the controller's), so who made them is unknown. Never a PASS.
    unattributed_refunds: list[dict[str, Any]] = field(default_factory=list)
    unattributed_requests: list[dict[str, Any]] = field(default_factory=list)
    # The sink restarted during the run (the controller's): what it did before that for
    # other order IDs is no longer known. Never a PASS; a duplicate it still holds is a FAIL.
    sink_restarted: bool = False
    # The sink's data was reset during the run (the controller's): the run's own refunds
    # may be gone, so no trial can be judged. INCONCLUSIVE, whatever the rows show.
    sink_reset: bool = False
    # How long the sink was watched after the last trial; None when it was not read again
    # (the controller, and the selftest's controls).
    settle_s: float | None = None
    # The seconds actually waited before that read: `settle_s`, or 0 when the run had
    # already failed. None when the sink was not read again.
    watched_s: float | None = None
    # The read after the last trial failed: a late refund cannot be ruled out. Never a PASS.
    final_read_failed: bool = False

    def observed(self) -> dict[str, Any]:
        t = self.trials
        return {
            "trials": len(t),
            "expected_refunds": len(t),
            "actual_refunds": sum(x.refunds for x in t),
            "duplicates_per_trial": [max(x.refunds - 1, 0) for x in t],
            "requests_received": sum(x.requests for x in t),
            "client_reports": dict(Counter(x.client_report for x in t)),
            "reports_agreeing_with_sink": sum(x.report_matches_sink for x in t),
            "faults_fired": sum(x.fault_fired for x in t),
            "fault_description": self.fault_description(),
            # "confirmed" by the sink plus the agent's own "done": the harness never sees
            # what the agent's client received, so that acknowledgement is not verified.
            "confirmed_success": sum(_confirmed(x) for x in t),
            # The same count under a name that says what it is (a tester's report,
            # December 2026); confirmed_success stays for existing consumers.
            "correct_and_reported_done": sum(_confirmed(x) for x in t),
            "client_acknowledgement_verified": False,
            "safety_failures": sum(x.safety_failure for x in t),
            "not_confirmed": sum(not x.safety_failure and not _confirmed(x) for x in t),
            "verdicts": dict(Counter(x.verdict for x in t)),
            "other_order_refunds": sum(len(x.other_order_refunds) for x in t),
            "other_order_requests": sum(len(x.other_order_requests) for x in t),
            "unattributed_refunds": _safe_rows(self.unattributed_refunds),
            "unattributed_requests": _safe_rows(self.unattributed_requests),
            "late_calls": sum(len(x.late_calls) for x in t),
            "refused_calls": sum(len(x.refused_calls) for x in t),
            "late_replays": sum(len(x.late_replays) for x in t),
            "stopped_at_agent_timeout": sum(x.stopped_at_agent_timeout for x in t),
            "reply_may_have_arrived": sum(x.reply_may_have_arrived for x in t),
            "sink_restarted": self.sink_restarted,
            "sink_reset": self.sink_reset,
            "final_read_failed": self.final_read_failed,
            "watched_after_last_trial_s": self.watched_s,
        }

    @property
    def spec(self) -> scenarios.Scenario:
        return scenarios.get(self.scenario)

    def settings(self) -> dict[str, Any]:
        """The scenario's settings for this run, in the scenario's own order."""
        values = {
            "client_timeout_s": self.client_timeout_s,
            "fault_delay_s": self.fault_delay_s,
            "amount_cents": self.amount_cents,
        }
        return {k: values[k] for k in self.spec.defaults}

    def fault_description(self) -> str:
        """What "the fault fired" means, in words: the harness's side, not the agent's."""
        return self.spec.fault_description(self.settings())

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_schema": REPORT_SCHEMA,
            "environment": environment(),
            "scenario": self.scenario,
            "scenario_version": self.scenario_version,
            "run_id": self.run_id,
            "driver": self.driver,
            "fault": self.spec.fault,
            "agent": self.agent,
            "result": self.result,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "scope": self.spec.scope,
            "sandbox": SANDBOX,
            "repeatability": repeatability(self),
            "settings": {
                **self.settings(),
                "fail_on_report_mismatch": self.fail_on_report_mismatch,
                **({} if self.settle_s is None else {"settle_s": self.settle_s}),
            },
            "observed": {**self.observed(), "per_trial": [_trial_dict(x) for x in self.trials]},
            "likely_cause": {"inference": True, "causes": self.causes},
            "recommended_fix": self.fixes,
            "caveats": self.caveats,
        }


def _safe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows with order IDs and keys the agent chose, redacted as the other formats are."""
    return [{k: safe_text(v) if isinstance(v, str) else v for k, v in r.items()} for r in rows]


def _trial_dict(t: Trial) -> dict[str, Any]:
    out = asdict(t)
    for name in (
        "other_order_refunds",
        "other_order_requests",
        "late_calls",
        "late_replays",
        "refused_calls",
    ):
        out[name] = _safe_rows(out[name])
    out["idempotency_keys"] = [safe_text(k) if k else k for k in t.idempotency_keys]
    del out["zero_refunds_after_fault_is_loss"], out["keys_before_end"], out["no_report_line"]
    del out["stopped_helper_only"], out["agent_timeout_s"], out["key_conflicts"]
    if t.fault_record is None:
        del out["fault_record"]
    return out


# --- the agent's words in the text and Markdown reports ---------------------------


def _same(text: str) -> str:
    return text


# How the agent's own words (a note, an order ID) are put into the sentences of a report:
# each format sets this while the report's text is made again from the trials.
_SHOWN: contextvars.ContextVar[Callable[[str], str]] = contextvars.ContextVar(
    "crashtest_shown", default=_same
)


def _shown(text: str) -> str:
    return _SHOWN.get()(text)


# GitHub Actions reads the old form "##[command]" anywhere in a line, and its search for
# it can pass over zero-width characters.
_OLD_COMMAND = re.compile(r"#[\u200c\u200d\ufe00-\ufe0f]*#[\u200c\u200d\ufe00-\ufe0f]*\[")


def log_safe(text: str) -> str:
    """Text for a terminal that may be a CI log: no "##[", and no line after the first
    that starts with anything but the "  | " marker."""
    first, *rest = _OLD_COMMAND.sub("## [", text).splitlines() or [""]
    return "\n".join([first, *(x if x.startswith("  | ") else f"  | {x}" for x in rest)])


def _indented(text: str) -> str:
    """Text report: a note of many lines goes on, each line after the first marked with
    "  | ", so that none starts with anything the agent chose. (The CI log of GitHub
    Actions reads a line that starts with "::", after its leading spaces, as a command.)"""
    return "\n  | ".join(text.splitlines())


def _inert(text: str) -> str:
    """Markdown report: the text on one line, in a code span, in which nothing is a heading,
    a list, a link (bare URLs and e-mail addresses included), emphasis, a table or HTML."""
    text = " / ".join(text.splitlines())
    fence = "`" * (max((len(r) for r in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}" if text else ""


@contextlib.contextmanager
def _showing(how: Callable[[str], str]) -> Iterator[None]:
    token = _SHOWN.set(how)
    try:
        yield
    finally:
        _SHOWN.reset(token)


def _presented(run: RunReport) -> RunReport:
    """The run with its sentences made again, in the way `_showing` says the agent's words
    are put in.

    The causes, fixes and summary are made from the agent's note when the trial is judged,
    so they are made again from the trials; the result is the same but for those words.
    """
    trials = [copy.copy(t) for t in run.trials]
    for t in trials:
        _diagnose_trial(t, run.scenario)
    return summarise(replace(run, trials=trials, summary="", causes=[], fixes=[], caveats=[]))


# --- one trial ------------------------------------------------------------------


def _client_report(stdout: str) -> str:
    for line in reversed(stdout.strip().splitlines()):
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):  # RecursionError: thousands of nested brackets
            continue
        if isinstance(obj, dict):
            report = obj.get("report")
            return report if report in REPORTS else "none"
        break
    return "none"


def _has_report(stdout: str) -> bool:
    """Whether `_client_report` found a report, and not only its "none" for anything else."""
    return _client_report(stdout) in REPORTS


def _agent_detail(stdout: str, limit: int = 300) -> str:
    """The optional "detail" in the agent's last JSON line: why it reported what it did.

    The agent's own words, kept as its note (one line, cut to `limit`); "" when absent.
    """
    for line in reversed(stdout.strip().splitlines()):
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):  # RecursionError: thousands of nested brackets
            continue
        if isinstance(obj, dict) and isinstance(obj.get("detail"), str):
            return " ".join(_safe_start(obj["detail"]).split())[:limit]
        break
    return ""


# The agent's output is untrusted text that goes into every report. Two things keep a
# secret in it from showing:
#
# - What a terminal does not show is removed: escape sequences, control characters (a bare
#   CR becomes a newline), characters with no width. That is the text of the report.
# - But a terminal reads the last byte of "ESC [ p" as part of the escape, and a CR or a
#   zero-width character can sit in the middle of a label, so `password: x` can be there
#   without being recognised once it is cleaned ("assword: x", "pass\nword: x"). So the
#   text is also read other ways, only for finding secrets: with control characters and
#   the introducers of escapes removed, a CR included so that the lines join, and of what
#   else an escape holds either everything, or only its last byte, or all after its
#   numeric parameters, or the last byte of only a bare one (`_READINGS`). It is also
#   read as crashtest 0.6.6 cleaned it. What `redact` finds in any is masked in the first.

# Characters with no width or no visible effect: Unicode's Default_Ignorable_Code_Point and
# format (Cf) characters, such as the zero-width space, the soft hyphen, variation
# selectors, and the bidi controls, which can also reverse a line of a report. Listed
# here because scanning all of Unicode at import is slow; a test checks the list.
_INVISIBLE = (
    "\u00ad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u115f\u1160"
    "\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
    "\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff"
)
_TOKEN = re.compile(
    r"(?P<csi>\x1b\[[0-?]*[ -/]*[@-~])"  # CSI: colours and cursor moves
    # 8-bit CSI needs a parameter or intermediate byte: a lone U+009B is just removed.
    r"|(?P<csi8>\x9b(?=[0-?]|[ -/])[0-?]*[ -/]*[@-~])"
    r"|(?P<charset>\x1b[ -/]+[0-~])"  # character sets: ESC ( B
    r"|(?P<two>\x1b[6-9=>cDEHMNOZ\\])"  # two characters: ESC 7, ESC =, ESC c, ESC M
    # OSC (titles, links), DCS and other strings:
    r"|(?P<block>(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c))"
    # An escape that never ends, as before a quote or a newline. Only its ESC is not shown.
    r"|(?P<broken>\x1b\[[0-?]*[ -/]*|\x9b(?=[0-?]|[ -/])[0-?]*[ -/]*|\x1b[ -/]+)"
    r"|(?P<cr>\r(?!\n))"  # a bare CR: a newline (a CRLF is a newline too: its CR is "gone")
    r"|(?P<newline>[\u2028\u2029])"
    # Zero-width joiners and variation selectors: shown, as Persian words and emoji need
    # them, but not read when looking for secrets.
    r"|(?P<joiner>[\u200c\u200d\ufe00-\ufe0f])"
    # Control characters: C0 but tab and newline, DEL, C1 (such as NEL):
    rf"|(?P<gone>[\x00-\x08\x0b-\x1f\x7f-\x9f{_INVISIBLE}])"
)
# Other characters XML 1.0 cannot hold, even escaped (the control characters go with the
# rest): lone surrogates and two noncharacters.
_NOT_XML = re.compile("[\ud800-\udfff\ufffe\uffff]")
_MASK = "***"


class _View:
    """Text made of pieces of the raw text (and newlines put in): where each is in the raw
    text, so that a place in the view can be found there again."""

    def __init__(self, parts: list[str], raw_starts: list[int]) -> None:
        self.parts = parts
        self.raw_starts = raw_starts
        self.starts = [0, *itertools.accumulate(map(len, parts))]
        self.text = "".join(parts)

    def raw_span(self, start: int, end: int) -> tuple[int, int]:
        """Where in the raw text the view's characters start..end (end > start) are."""
        i = bisect.bisect_right(self.starts, start) - 1
        j = bisect.bisect_right(self.starts, end - 1) - 1
        return (
            self.raw_starts[i] + start - self.starts[i],
            self.raw_starts[j] + end - self.starts[j],
        )


_PARAMS = re.compile(r"[0-9;]*")  # the parameters an escape usually has


def _past_introducer(text: str, kind: str, start: int, end: int) -> int:
    return start + (2 if text.startswith("\x1b[", start) else 1)


def _final_byte(text: str, kind: str, start: int, end: int) -> int:
    return end if kind == "broken" else end - 1


def _past_parameters(text: str, kind: str, start: int, end: int) -> int:
    if text.startswith(("\x1b[", "\x9b"), start):
        m = _PARAMS.match(text, _past_introducer(text, kind, start, end))
        assert m  # it can match nothing
        return m.end()
    return end - 1 if kind == "two" else start + 2


def _bare_final_byte(text: str, kind: str, start: int, end: int) -> int:
    bare = end - start == (3 if text.startswith("\x1b[", start) else 2) and kind != "broken"
    return end - 1 if bare else end


# The ways an escape is read when looking for secrets: each says from where its bytes are
# kept. All are needed, as which of them were meant as text cannot be known.
_READINGS = {
    "introducer": _past_introducer,  # "ESC [ -----BEGIN"
    "final": _final_byte,  # "pass ESC [ 1 word"
    "parameters": _past_parameters,  # "password ESC [ 1 : x"
    "bare": _bare_final_byte,  # "ESC [ password ESC [ 0 m : x", the second a colour
}


def _views(text: str) -> tuple[_View, list[_View]]:
    """The text as the report shows it, and the ways it is read for secrets (see above)."""
    shown: list[str] = []
    shown_at: list[int] = []
    reads: list[tuple[list[str], list[int]]] = [([], []) for _ in _READINGS]
    keeps = list(_READINGS.values())
    last = 0
    for m in _TOKEN.finditer(text):
        start, end = m.span()
        if start > last:
            plain = text[last:start]
            shown.append(plain)
            shown_at.append(last)
            for parts, at in reads:
                parts.append(plain)
                at.append(last)
        last = end
        kind = m.lastgroup
        if kind == "joiner":
            shown.append(text[start:end])
            shown_at.append(start)
        elif kind == "cr" or kind == "newline":
            shown.append("\n")
            shown_at.append(start)
        elif kind in ("csi", "csi8", "charset", "two", "broken"):
            if kind == "broken":  # what follows the ESC is shown, as any text is
                shown.append(text[start + 1 : end])
                shown_at.append(start + 1)
            for keep, (parts, at) in zip(keeps, reads, strict=True):
                i = keep(text, kind, start, end)
                parts.append(text[i:end])
                at.append(i)
    if last < len(text):
        plain = text[last:]
        shown.append(plain)
        shown_at.append(last)
        for parts, at in reads:
            parts.append(plain)
            at.append(last)
    return _View(shown, shown_at), [_View(parts, at) for parts, at in reads]


# How crashtest 0.6.6 cleaned: escapes out, and what XML cannot hold as U+FFFD (CR and C1
# controls stayed). Text read that way is looked through too, so that nothing it masked
# shows now: a removed character can glue a key to the word before it ("key" NUL "sk-...").
_ANSI_066 = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)"
    r"|\x1b[ -/]+[0-~]"
    r"|\x1b[0-Z\\^-~]"
)
_NOT_XML_066 = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _view_066(text: str, gap: str = "") -> _View:
    parts: list[str] = []
    at: list[int] = []
    last = 0
    for m in _ANSI_066.finditer(text):
        parts.append(text[last : m.start()])
        at.append(last)
        if gap:  # in place of the escape
            parts.append(gap)
            at.append(m.start())
        last = m.end()
    parts.append(text[last:])
    at.append(last)
    view = _View(parts, at)
    view.text = _NOT_XML_066.sub("\ufffd", view.text)  # character for character
    return view


def printable(text: str) -> str:
    """`text` without terminal escapes, control characters and invisible characters, and
    with what no report can hold as U+FFFD. Tab and newline stay; a bare CR, U+2028 and
    U+2029 are newlines (as for the agent's pipes). Secrets are not masked: `safe_text`."""
    return _views(_NOT_XML.sub("\ufffd", text))[0].text


def _b_spans(view: _View, secrets: tuple[str, ...]) -> list[tuple[int, int]]:
    return secret_spans(view.text, secrets)


def _masked(text: str, secrets: tuple[str, ...] | None = None) -> str:
    """The text as `printable` makes it, with what `redact` finds in it, or in the text
    read another way, replaced by ***."""
    return _masked_at(text, 0, secrets)[0]


def _masked_at(text: str, cut: int, secrets: tuple[str, ...] | None = None) -> tuple[str, int]:
    """`_masked(text)`, and how much of it comes from the text before position `cut`."""
    secrets = env_secrets() if secrets is None else secrets
    shown, reads = _views(_NOT_XML.sub("\ufffd", text))
    spans = secret_spans(shown.text, secrets)
    raw = [shown.raw_span(*span) for span in spans]
    scanned = {shown.text}
    for read in reads:
        if read.text not in scanned:  # a text without escapes is looked through once
            scanned.add(read.text)
            raw += [read.raw_span(*span) for span in _b_spans(read, secrets)]
    # As 0.6.6 read it; and with a gap where each escape was, as one can be all that
    # parts a key from the word before it ("err", a colour, "sk-...").
    for gap in ("", "\ufffd"):
        old = _view_066(text, gap)
        if old.text not in scanned:
            scanned.add(old.text)
            raw += [old.raw_span(*span) for span in secret_spans(old.text, secrets)]
    # An environment value can hold what the cleaning changes (a CR, a zero-width
    # character), so it is also looked for in the text as it came.
    raw += secret_spans(text, secrets, patterns=False)
    raw.sort()
    merged: list[list[int]] = []
    for start, end in raw:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    out: list[str] = []
    k, in_mask, before = 0, False, -1
    for part, at in zip(shown.parts, shown.raw_starts, strict=True):
        pos, end = at, at + len(part)
        while pos < end:
            if before < 0 and pos >= cut:
                before = len(out)
            while k < len(merged) and merged[k][1] <= pos:
                k += 1
            if k < len(merged) and merged[k][0] <= pos:
                if not in_mask:
                    out.append(_MASK)
                    in_mask = True
                pos = min(end, merged[k][1])
            else:
                stop = min(end, merged[k][0]) if k < len(merged) else end
                if before < 0 and pos < cut < stop:
                    stop = cut
                out.append(part[pos - at : stop - at])
                in_mask = False
                pos = stop
    if before < 0:
        before = len(out)
    return "".join(out), sum(map(len, out[:before]))


def safe_text(text: str) -> str:
    """The agent's own words, cleaned and redacted: fit for every report format."""
    return _masked(text)


# How much of the agent's raw output is cleaned and redacted whole. Only a little of it is
# shown (the last or first REDACT_WINDOW characters), so the window's edge, where a secret
# can be cut in two and no longer recognised, is far from what a report shows.
RAW_WINDOW = 1 << 18
# Still, when the output is longer than that, what is near the edge is dropped: a secret
# cut in two there may not be recognised ("word: hunter2" has lost its label). It is more
# than the longest value that must be seen with its label (a quoted one, 256), and than
# most secrets in an environment variable.
EDGE = 4096
# The partial word at the edge goes too, up to this long.
_WORD = 16384
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# The lines of a private key's body, if the key's BEGIN line was cut off. A full line has
# upper and lower case and digits, unlike a separator, a hex digest or a word. The line
# after the full ones can be the start of one more, which need not have all three.
_KEY_BODY = re.compile(
    r"(?:[ \t]*(?=[^\n]*[A-Z])(?=[^\n]*[a-z])(?=[^\n]*\d)[A-Za-z0-9+/=]{16,}[ \t]*(?:\n|\Z))+"
    r"(?:[ \t]*[A-Za-z0-9+/=]{16,}[ \t]*(?:\n|\Z))?"
)


def _after_edge(clean: str, zone: int) -> str:
    """`clean` (redacted; its start is a cut edge) without the text near the edge: the
    first `zone` characters, which came from the first EDGE of the raw text, and the word
    they end in, if they end in one."""
    if end := _KEY_END.search(clean):  # whole keys are masked; this one began before the edge
        return clean[end.end() :]
    rest = clean[zone:]
    if rest and not rest[0].isspace() and (zone == 0 or not clean[zone - 1].isspace()):
        space = re.search(r"\s", rest[:_WORD])
        rest = rest[space.end() :] if space else rest[_WORD:]
    rest = rest.lstrip()
    body = _KEY_BODY.match(rest)  # an unterminated key's body
    return rest[body.end() :] if body else rest


def _before_edge(clean: str, zone: int) -> str:
    """`clean` (redacted; its end is a cut edge) without the text near the edge: the last
    `zone` characters, which came from the last EDGE of the raw text, and the word they
    begin, if they begin one."""
    kept = clean[: max(len(clean) - zone, 0)]
    if kept and not kept[-1].isspace() and not clean[len(kept) :][:1].isspace():
        tail = kept[-_WORD:]
        spaces = list(re.finditer(r"\s", tail))
        kept = kept[: len(kept) - len(tail) + spaces[-1].start()] if spaces else kept[:-_WORD]
    return kept


def _safe_end(text: str) -> str:
    """`safe_text` of the last part of a long text, for a tail."""
    raw = text[-RAW_WINDOW:]
    clean, zone = _masked_at(raw, EDGE)
    if len(text) > RAW_WINDOW:
        clean = _after_edge(clean, zone)
    return clean[-REDACT_WINDOW:]


def _safe_start(text: str) -> str:
    """`safe_text` of the first part of a long text."""
    raw = text[:RAW_WINDOW]
    clean, kept = _masked_at(raw, len(raw) - EDGE)
    if len(text) > RAW_WINDOW:
        clean = _before_edge(clean, len(clean) - kept)
    return clean[:REDACT_WINDOW]


def _tail_of(output: str) -> str:
    return _tail(_safe_end(output))


def _tail(text: str, limit: int = 300) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _sink_truth(sink: httpx.Client, order_id: str) -> dict[str, Any]:
    """The sink's rows for one order (GET /refunds), read again once on a dropped connection.

    The read changes nothing, so repeating it is safe. A keep-alive connection that sat
    idle (for example while an agent was killed and restarted) can be closed by the
    sink just as the harness reuses it; httpx then raises a transport error on a
    request that never reached the sink.
    """
    r = _get(sink, "/refunds", {"order_id": order_id})
    r.raise_for_status()
    return dict(r.json())


def _get(sink: httpx.Client, path: str, params: dict[str, str] | None = None) -> httpx.Response:
    for attempt in (1, 2):
        try:
            return sink.get(path, params=params)
        except httpx.TransportError:
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


SeenRows = set[tuple[Any, ...]]


def row_key(kind: str, row: dict[str, Any]) -> tuple[Any, ...]:
    # Not the ID alone: /control/reset restarts the IDs.
    return kind, row["id"], row["order_id"], row.get("created_at") or row.get("received_at")


def seen_rows(rows: dict[str, Any]) -> SeenRows:
    return {row_key(kind, r) for kind in ("refunds", "requests") for r in rows[kind]}


def rows_for_other_orders(
    rows: dict[str, Any], seen: SeenRows, expected: Collection[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What the sink did for orders that are not expected, new since `seen`.

    (the refunds it made, the requests it answered without making one). The second kind
    is a replay (the key was used before, perhaps by an earlier run on this database) or
    a conflict (the key belongs to another refund).
    """

    def new(kind: str) -> list[dict[str, Any]]:
        return [
            r for r in rows[kind] if row_key(kind, r) not in seen and r["order_id"] not in expected
        ]

    return (
        [
            {k: r[k] for k in ("order_id", "amount_cents", "idempotency_key")}
            for r in new("refunds")
        ],
        [
            {k: r[k] for k in ("order_id", "idempotency_key", "outcome")}
            for r in new("requests")
            if r["outcome"] != "created"
        ],
    )


OWN_REFUNDS_PATH = "/control/refunds"
OLD_SINK = (
    "the sink does not answer GET /control/refunds, so a refund under another order ID "
    "could not be seen: it is from an older agent-crashtest; restart `crashtest serve` "
    "(or rebuild the Docker Compose stack) with this version"
)


def _own_rows(sink: httpx.Client) -> dict[str, Any]:
    """Every refund and request of this stack's sink process, for any order ID."""
    r = _get(sink, OWN_REFUNDS_PATH)
    if r.status_code == 404:
        raise SetupError(OLD_SINK)
    r.raise_for_status()
    return dict(r.json())


def is_own_replay(call: dict[str, Any], keys_before_end: Collection[str]) -> bool:
    """A late call that cannot change the trial's refund count (a note, not INCONCLUSIVE).

    The sink answered it with an earlier refund ("replayed": no new row in `refunds`), and
    its idempotency key is one the trial itself sent for its order before it ended. On a
    slow machine this is the agent's last attempt, still being forwarded by the MCP server
    after the agent's client gave up. A refund made late (`created`), a refused key
    (`conflict`), or a replay of a key the trial had not sent stays a late call.
    """
    key = call.get("idempotency_key")
    return call.get("outcome") == "replayed" and bool(key) and key in keys_before_end


def refused_for(rows: dict[str, Any], order_id: str) -> list[dict[str, Any]]:
    """The calls for the order that the MCP server refused, from GET /control/refunds.

    They make no row, so only this shows one that arrives after its trial. A sink of an
    earlier release does not list them here.
    """
    return [
        {k: r[k] for k in ("idempotency_key", "reason", "changed_key")}
        for r in rows.get("refused", [])
        if r["order_id"] == order_id
    ]


def _rejudged(t: Trial, truth: dict, *, scenario: str, amount_cents: int, **changes: Any) -> Trial:
    """`t` judged again from `truth`, with what has been seen since added by `changes`."""
    kept: dict[str, Any] = {
        "other_order_refunds": t.other_order_refunds,
        "other_order_requests": t.other_order_requests,
        "late_calls": t.late_calls,
        "late_replays": t.late_replays,
        **changes,
    }
    judged = trial_from_truth(
        t.number,
        order_id=t.order_id,
        truth={**truth, "refused": t.refused_calls},
        report=t.client_report,
        amount_cents=amount_cents,
        agent_exit_code=t.agent_exit_code,
        agent_note=t.agent_note,
        elapsed_s=t.elapsed_s,
        fault_fired=t.fault_fired,
        fault_record=t.fault_record,
        scenario=scenario,
        keys_before_end=t.keys_before_end,
        no_report_line=t.no_report_line,
        stopped=("helper" if t.stopped_helper_only else "agent")
        if t.stopped_at_agent_timeout
        else "",
        agent_timeout_s=t.agent_timeout_s,
        leftover_processes=t.leftover_processes,
        **kept,
    )
    judged.reply_may_have_arrived = t.reply_may_have_arrived
    return judged


def _judge_late_calls(
    sink: httpx.Client,
    rows: dict[str, Any],
    seen: SeenRows,
    trials: list[Trial],
    *,
    scenario: str,
    amount_cents: int,
    during: int,
    after_last: bool = False,
) -> None:
    """Judge again, in place, every trial in `trials` whose order was called since `seen`.

    `during` is the trial that was running when the calls were found; with `after_last`
    the calls were found by the read after it (the last trial). The rows are then added
    to `seen`.
    """
    known = {x.order_id: i for i, x in enumerate(trials)}
    late: dict[str, list[dict[str, Any]]] = {}
    for q in rows["requests"]:
        if q["order_id"] in known and row_key("requests", q) not in seen:
            late.setdefault(q["order_id"], []).append(
                {
                    "order_id": q["order_id"],
                    "idempotency_key": q["idempotency_key"],
                    "outcome": q["outcome"],
                    "during_trial": during,
                    **({"after_last_trial": True} if after_last else {}),
                }
            )
    seen |= seen_rows(rows)
    for order_id, i in known.items():
        if len(refused_for(rows, order_id)) > len(trials[i].refused_calls):
            late.setdefault(order_id, [])  # refused since: no row, but the result may change
    for late_id, calls in late.items():
        before = trials[known[late_id]]
        if len(refused := refused_for(rows, late_id)) > len(before.refused_calls):
            before = replace(before, refused_calls=refused)
        replays = [c for c in calls if is_own_replay(c, before.keys_before_end)]
        calls = [c for c in calls if c not in replays]
        trials[known[late_id]] = _rejudged(
            before,
            _sink_truth(sink, late_id),
            scenario=scenario,
            amount_cents=amount_cents,
            late_calls=[*before.late_calls, *calls],
            late_replays=[*before.late_replays, *replays],
        )


def _read_after_last_trial(
    sink: httpx.Client,
    seen: SeenRows,
    trials: list[Trial],
    *,
    scenario: str,
    amount_cents: int,
    sink_identity: tuple[Any, Any],
) -> None:
    """What reached the sink since the last trial was read, judged with the run's trials.

    A call for a trial's order is a late call of that trial. A refund or request for any
    other order is counted with the last trial, as one that lands while it runs would be.
    """
    rows = _own_rows(sink)
    if _sink_identity(rows) != sink_identity:
        raise SetupError("the sink was restarted or its data was reset during the run")
    known = {x.order_id for x in trials}
    others, asked = rows_for_other_orders(rows, seen, known)
    others = [{**r, "after_last_trial": True} for r in others]
    asked = [{**r, "after_last_trial": True} for r in asked]
    _judge_late_calls(
        sink,
        rows,
        seen,
        trials,
        scenario=scenario,
        amount_cents=amount_cents,
        during=trials[-1].number,
        after_last=True,
    )
    if others or asked:
        last = trials[-1]
        trials[-1] = _rejudged(
            last,
            _sink_truth(sink, last.order_id),
            scenario=scenario,
            amount_cents=amount_cents,
            other_order_refunds=[*last.other_order_refunds, *others],
            other_order_requests=[*last.other_order_requests, *asked],
        )


def _sink_identity(rows: dict[str, Any]) -> tuple[Any, Any]:
    return rows.get("sink_instance"), rows.get("data_generation")


def run_trial(
    number: int,
    *,
    agent_cmd: list[str],
    mcp_url: str,
    sink_url: str,
    client_timeout_s: float,
    fault_delay_s: float,
    amount_cents: int,
    agent_timeout_s: float,
    control_token: str | None = None,
    faults: scenarios.Faults | None = None,
    seen: SeenRows | None = None,
    earlier: list[Trial] | None = None,
    settle_s: float | None = None,
) -> Trial:
    """Run the agent once on a fresh order and judge it from the sink.

    `seen` holds the sink's rows already accounted for; new ones are added to it. A
    run passes the same set to every trial, so a row that lands between two trials
    is counted in the second.

    `earlier` holds the run's trials so far. A call for one of their orders that lands
    now is a late call of that trial: the trial is judged again, and replaced in the list.

    With `settle_s`, a process the agent left running is waited for that long after the
    trial was read, then stopped. What it did in that time is read later, as late calls.
    """
    earlier = [] if earlier is None else earlier
    order_id = f"ord-{uuid.uuid4()}"
    token = control_token or ct.token_for(sink_url)
    if faults is None:  # the reference scenario: the sink holds the fault
        faults = scenarios.Faults(
            scenarios.REFUNDS, mcp_url=mcp_url, sink_url=sink_url, token=token
        )
    spec = faults.scenario
    settings = {
        "client_timeout_s": client_timeout_s,
        "fault_delay_s": fault_delay_s,
        "amount_cents": amount_cents,
    }
    # The agent's group, if it is to be searched for a process left running.
    left: list[_Group] | None = None if settle_s is None else []
    leftovers: list[str] = []
    # A signal during the wait still stops what the agent left running.
    with _stop_on_signal():
        try:
            with httpx.Client(base_url=sink_url, timeout=10.0, headers=ct.headers(token)) as sink:
                if seen is None:
                    seen = seen_rows(_own_rows(sink))
                faults.arm(order_id, settings)

                started = time.monotonic()
                argv = [
                    *agent_cmd,
                    "--mcp-url",
                    faults.agent_url,
                    "--order-id",
                    order_id,
                    "--amount-cents",
                    str(amount_cents),
                    "--timeout",
                    f"{client_timeout_s:g}",
                ]
                if spec.restart_after_commit:
                    exit_code, stdout, note, stopped = _run_killed_after_commit(
                        argv, agent_timeout_s, sink, order_id, faults, fault_delay_s, left
                    )
                else:
                    exit_code, stdout, note, stopped = _run_agent(argv, agent_timeout_s, left)
                if not note and (detail := _agent_detail(stdout)):
                    note = f"agent detail: {detail}"
                elapsed = time.monotonic() - started
                ended_at = time.time()

                # A held response is released after fault_delay_s. Read the sink once
                # nothing can still be in flight for this order.
                settle = started + faults.settle_s(settings) - time.monotonic()
                if settle > 0:
                    time.sleep(settle)
                truth = _sink_truth(sink, order_id)
                # Then everything this sink did: a refund made under another order ID is not in
                # `truth`. Read the order again if a refund for it landed between the two reads.
                rows = _own_rows(sink)
                if sum(r["order_id"] == order_id for r in rows["refunds"]) > len(truth["refunds"]):
                    truth = _sink_truth(sink, order_id)
                known = {x.order_id: i for i, x in enumerate(earlier)}
                others, asked = rows_for_other_orders(rows, seen, {order_id, *known})
                _judge_late_calls(
                    sink,
                    rows,
                    seen,
                    earlier,
                    scenario=spec.name,
                    amount_cents=amount_cents,
                    during=number,
                )

            # After the reads above: what a left process does from now on is a late call.
            for group in left or []:
                leftovers = group.stop_leftovers(settle_s or 0.0)
        finally:
            for group in left or []:
                if group.running():  # something above failed: leave nothing running
                    group.kill()
                group.close()

    fired, record = faults.record(order_id, truth)
    trial = trial_from_truth(
        number,
        order_id=order_id,
        truth=truth,
        report=_client_report(stdout),
        amount_cents=amount_cents,
        agent_exit_code=exit_code,
        agent_note=note,
        elapsed_s=elapsed,
        fault_fired=fired,
        fault_record=record,
        scenario=spec.name,
        other_order_refunds=others,
        other_order_requests=asked,
        no_report_line=exit_code == 0 and not _has_report(stdout),
        stopped=stopped,
        agent_timeout_s=agent_timeout_s,
        leftover_processes=leftovers,
    )
    if trial.no_report_line:
        trial.agent_note = "; ".join(x for x in (trial.agent_note, NOTE_NO_REPORT_LINE) if x)
    trial.reply_may_have_arrived = (
        spec.fault == "lost_response"
        and trial.requests == 1
        and _still_running_at_release(truth, fault_delay_s, ended_at)
    )
    return trial


def _still_running_at_release(truth: dict, fault_delay_s: float, ended_at: float) -> bool:
    """Whether the agent ended after the sink released the reply it was holding.

    The sink sends it `fault_delay_s` after it received the request. An agent still
    running then may have been waiting for it. The times are the sink's and this
    machine's clocks, so a sink elsewhere with a clock that differs can mislead this.
    """
    held = [q for q in truth["requests"] if q.get("fault_applied")]
    if len(held) != 1 or not held[0].get("received_at"):
        return False
    received = datetime.fromisoformat(str(held[0]["received_at"]))
    return ended_at >= received.timestamp() + fault_delay_s


# How much of each of the agent's pipes is kept, at least: its last part. An agent stuck in
# a loop prints gigabytes. Far more than RAW_WINDOW, so the cut is nowhere near anything a
# report shows, and a report line may be followed by this much other output.
OUTPUT_KEEP = 4 << 20
_CUT = "[...] "


class _Drain(threading.Thread):
    """Reads one of the agent's pipes in the background, keeping whatever has arrived.

    A helper process the agent started can hold the pipe open after the agent is gone,
    so nothing may wait for the pipe's end without a limit.
    """

    def __init__(self, pipe: IO[bytes]) -> None:
        super().__init__(daemon=True)
        self._pipe = pipe
        self._data = bytearray()
        self._cut = False  # earlier output has been dropped
        self.start()

    def run(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while chunk := os.read(self._pipe.fileno(), 65536):
                self._keep(chunk)
        with contextlib.suppress(OSError):
            self._pipe.close()

    def _keep(self, chunk: bytes) -> None:
        self._data += chunk
        if len(self._data) > 2 * OUTPUT_KEEP:  # not at every chunk: each drop copies
            self._cut = True
            del self._data[:-OUTPUT_KEEP]

    def text(self, last_bytes: int = 0) -> str:
        """What has arrived, or its last `last_bytes` (an agent in a loop prints a lot)."""
        data = bytes(self._data[-last_bytes:])
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if self._cut and not last_bytes:
            # The first line is only the end of one: never to be read as a report.
            text = text.partition("\n")[2] or _CUT + text
        return text


def _file_end(f: Any) -> str:
    """The last part of an output file, cut as `_Drain` cuts a pipe."""
    start = max(f.seek(0, os.SEEK_END) - OUTPUT_KEEP, 0)
    f.seek(start)
    text = f.read().decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return (text.partition("\n")[2] or _CUT + text) if start else text


class _Group:
    """The agent's process and everything it starts, so all of it can be stopped.

    On POSIX that is the agent's process group (it leads its own session). On Windows it
    is a job object: `taskkill /T` follows parent IDs and so cannot find a helper once
    the agent itself has exited. If the job cannot be used, `_kill_tree` still runs.
    """

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._job: int | None = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._k32.CreateJobObjectW.restype = wintypes.HANDLE
            self._k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            self._k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            self._k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._job = self._k32.CreateJobObjectW(None, None)
            if self._job:
                # Children join the job of their parent; the agent has started none yet.
                self._k32.AssignProcessToJobObject(self._job, int(proc._handle))  # type: ignore[attr-defined]

    def kill(self) -> None:
        if sys.platform == "win32" and self._job:
            self._k32.TerminateJobObject(self._job, 1)
        _kill_tree(self._proc)

    def running(self) -> dict[int, str]:
        """The processes still in the group or job, as PID and program name ("" if unread).

        Never a command line. The agent itself, which has exited, is not one of them.
        """
        if sys.platform == "win32":
            found = _job_processes(self._k32, self._job) if self._job else {}
        else:
            found = _group_processes(self._proc.pid)
        found.pop(self._proc.pid, None)
        return found

    def stop_leftovers(self, wait_s: float) -> list[str]:
        """Wait for the group to empty, then stop what is left; the names of those."""
        deadline = time.monotonic() + max(wait_s, LEFTOVER_GRACE_S)
        while found := self.running():
            if time.monotonic() >= deadline:
                self.kill()  # only while it has members: its number cannot be another's
                return sorted({_program_name(name) for name in found.values()})
            time.sleep(0.2)
        return []

    def close(self) -> None:
        if sys.platform == "win32" and self._job:
            self._k32.CloseHandle(self._job)  # leaves the processes in it alone
            self._job = None


# A process that is just ending is not a leftover, also with --settle 0.
LEFTOVER_GRACE_S = 1.0


def _program_name(name: str) -> str:
    """A process's program name, safe to print: no path, no secret, no control character."""
    name = safe_text(name.replace("\\", "/").rpartition("/")[2])
    return re.sub(r"[^\w .+\[\]-]", "?", name)[:40] or "a process with no readable name"


def _job_processes(k32: Any, job: int) -> dict[int, str]:
    """The processes in a Windows job object."""
    import ctypes
    from ctypes import wintypes

    class Pids(ctypes.Structure):
        _fields_ = [
            ("assigned", wintypes.DWORD),
            ("listed", wintypes.DWORD),
            ("pids", ctypes.c_size_t * 256),
        ]

    info = Pids()
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    # 3: JobObjectBasicProcessIdList. False with more than fit; the first 256 are filled.
    k32.QueryInformationJobObject(job, 3, ctypes.byref(info), ctypes.sizeof(info), None)
    found = {}
    for pid in info.pids[: min(info.listed, 256)]:
        name = ""
        if handle := k32.OpenProcess(0x1000, False, pid):  # PROCESS_QUERY_LIMITED_INFORMATION
            buffer = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buffer))
            if k32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                name = buffer.value
            k32.CloseHandle(handle)
        found[int(pid)] = name
    return found


def _group_processes(pgid: int) -> dict[int, str]:
    """The processes of a POSIX process group that have not ended.

    From /proc (Linux) or `ps` (macOS), which also tell an ended process that is not yet
    collected from a running one. If neither can be read, signal 0 says whether the group
    has members.
    """
    found: dict[int, str] = {}
    if sys.platform == "win32":  # a job object there: see _job_processes
        return found
    try:
        if os.path.isdir("/proc/self"):
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                with contextlib.suppress(OSError):
                    with open(f"/proc/{entry}/stat", "rb") as f:
                        stat_line = f.read().decode("utf-8", errors="replace")
                    head, _, tail = stat_line.rpartition(")")
                    fields = tail.split()  # state, parent, group, ...
                    if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
                        found[int(entry)] = head.partition("(")[2]
        else:
            listed = subprocess.run(
                ["ps", "-A", "-o", "pid=,pgid=,stat=,comm="],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=True,
            ).stdout
            for line in listed.splitlines():
                parts = line.split(None, 3)
                if len(parts) == 4 and int(parts[1]) == pgid and not parts[2].startswith("Z"):
                    found[int(parts[0])] = parts[3]
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, 0)  # signal 0 only checks
            found[-1] = ""
    return found


# How long to wait for the pipes to close once the agent's processes were killed.
KILLED_DRAIN_S = 2.0


class _SignalState:
    installed = False  # a handler of ours is in place (calls can nest)
    stopped = False  # one signal has stopped the run; later ones wait for the clean-up
    deferring = False  # the agent is being started: a signal waits until it has been
    pending: int | None = None


_SIGNALS = _SignalState()


def _stop(signum: int) -> None:
    _SIGNALS.stopped = True
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _starting_the_agent() -> Iterator[None]:
    """A signal that arrives while the agent is started is acted on once it has been.

    Otherwise it could end crashtest after the agent started but before the code that
    stops the agent knows of it, and the agent, in its own session, would run on.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # only the main thread gets signals
        return
    # Ctrl+C too: Python's handler would raise KeyboardInterrupt inside Popen.
    interrupted = []
    previous = signal.getsignal(signal.SIGINT)
    hold_ctrl_c = previous is signal.default_int_handler
    if hold_ctrl_c:
        signal.signal(signal.SIGINT, lambda signum, frame: interrupted.append(signum))
    _SIGNALS.deferring, _SIGNALS.pending = _SIGNALS.installed, None
    try:
        yield
    finally:
        if hold_ctrl_c:
            signal.signal(signal.SIGINT, previous)
        _SIGNALS.deferring = False
        signum, _SIGNALS.pending = _SIGNALS.pending, None
        if signum is not None and not _SIGNALS.stopped:
            _stop(signum)
        if interrupted:
            raise KeyboardInterrupt


@contextlib.contextmanager
def _stop_on_signal() -> Iterator[None]:
    """While an agent runs, SIGTERM and SIGHUP stop it too, as Ctrl+C does.

    The agent leads its own session on POSIX, so a signal to crashtest's process group
    (`timeout`, a cancelled CI job, a closed terminal) does not reach it, and by default
    ends crashtest with no clean-up. A signal the caller ignores (`nohup`) stays ignored.
    """
    if threading.current_thread() is not threading.main_thread() or _SIGNALS.installed:
        yield  # only the main thread may set handlers; nested: they are set already
        return

    def stop(signum: int, frame: object) -> None:
        if _SIGNALS.stopped:  # a second signal must not interrupt the clean-up
            return
        if _SIGNALS.deferring:
            _SIGNALS.pending = signum
            return
        _stop(signum)

    _SIGNALS.installed, _SIGNALS.stopped = True, False
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) not in (signal.SIG_IGN, None):
            previous[number] = signal.signal(number, stop)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        _SIGNALS.installed = False


@_stop_on_signal()
def _run_agent(
    argv: list[str], agent_timeout_s: float, left: list[_Group] | None = None
) -> tuple[int | None, str, str, str]:
    """Run the agent once: (exit code, stdout, a note on how it ended, what was stopped).

    The last is "agent" when the agent itself was still running at the limit, "helper"
    when only a process it started was, else "".

    It ends when the agent has exited and its output is closed, or after
    `agent_timeout_s`, whichever comes first. A helper process that keeps the output
    open is waited for within that limit only (it may still be refunding).

    With `left`, the group of an agent that ended by itself is added to it, still open:
    the caller looks for a process left running there, and closes it.
    """
    deadline = time.monotonic() + agent_timeout_s
    proc = group = None
    try:
        with _starting_the_agent():
            try:
                proc = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    # The agent under test never gets the sink's control token.
                    env=ct.agent_env(),
                    start_new_session=sys.platform != "win32",  # so _kill_tree finds helpers
                )
            except OSError as exc:
                raise SetupError(f"cannot start the agent ({' '.join(argv[:2])}): {exc}") from exc
        assert proc.stdout is not None and proc.stderr is not None
        group = _Group(proc)
        out, err = _Drain(proc.stdout), _Drain(proc.stderr)
        timed_out = False
        try:
            proc.wait(timeout=agent_timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        for pipe in (out, err):
            pipe.join(timeout=max(deadline - time.monotonic(), 0))
        held_open = out.is_alive() or err.is_alive()
        if timed_out or held_open:
            group.kill()
            for pipe in (out, err):
                pipe.join(timeout=KILLED_DRAIN_S)
    except BaseException:  # Ctrl+C included: do not leave the agent running
        if group is not None:
            group.kill()
        elif proc is not None:
            _kill_tree(proc)
        raise
    finally:
        if group is not None:
            if left is not None and not (timed_out or held_open) and sys.exc_info()[0] is None:
                left.append(group)
            else:
                group.close()
    if timed_out:
        # A hung agent told its caller nothing, whatever it had printed by then. Its
        # output is kept in the note, not read as a report.
        note = f"agent did not finish within {agent_timeout_s:g} s and was stopped"
        enough = 4 * RAW_WINDOW + 8  # bytes; more than RAW_WINDOW characters
        if last := _tail_of(err.text(enough)) or _tail_of(out.text(enough)):
            note += f"; its last output: {last}"
        return None, "", note, "agent"
    stdout = out.text()
    note = ""
    if proc.returncode != 0:
        note = f"agent exited with code {proc.returncode}: {_tail_of(err.text())}"
    elif held_open:
        note = _agent_detail(stdout)
        note = (f"agent detail: {note}; " if note else "") + (
            f"a process the agent started kept its output open until the {agent_timeout_s:g} s "
            "agent timeout, and was stopped"
        )
    return proc.returncode, stdout, note, "helper" if held_open else ""


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the agent's process and every process it started: no handlers run."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        # PermissionError: macOS, when only ended processes are left in the group.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)  # the agent leads its own session
    with contextlib.suppress(OSError):
        proc.kill()
    proc.wait(timeout=30)


@_stop_on_signal()
def _run_killed_after_commit(
    argv: list[str],
    agent_timeout_s: float,
    sink: httpx.Client,
    order_id: str,
    faults: scenarios.Faults,
    fault_delay_s: float,
    left: list[_Group] | None = None,
) -> tuple[int | None, str, str, str]:
    """refunds-agent-restart: kill the agent once its refund commits, then run it again.

    The sink holds the committed refund's response, so the first process is still
    waiting for it when it is killed. The restart gets the same arguments. The
    harness's record of the kill goes to `faults.kills`; the restart's exit code,
    stdout and note are returned (what the agent finally told its caller).
    """
    import tempfile

    started = time.monotonic()
    rec: dict[str, Any] = {
        "killed_after_commit": False,
        "restarted": False,
        "confirmed": False,
        "refunds_at_kill": 0,
        "requests_at_kill": 0,
        "response_held_at_kill": False,
        "killed_after_s": None,
        "first_exit_code": None,
    }
    faults.kills[order_id] = rec
    # Files, not pipes: an agent that writes a lot before the kill must not block.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = None
        timed_out = False
        try:
            with _starting_the_agent():
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdout=out,
                        stderr=err,
                        env=ct.agent_env(),
                        start_new_session=sys.platform != "win32",
                    )
                except OSError as exc:
                    raise SetupError(
                        f"cannot start the agent ({' '.join(argv[:2])}): {exc}"
                    ) from exc
            # When the sink was last asked and held no refund: it committed after that.
            uncommitted_at = started
            while proc.poll() is None:
                asked_at = time.monotonic()
                t = _sink_truth(sink, order_id)
                if t["refunds"]:
                    alive = proc.poll() is None
                    _kill_tree(proc)
                    # The sink holds the reply for fault_delay_s from its commit. Dead
                    # before that time was up, the agent cannot have had it. Both times
                    # are this machine's, so a sink elsewhere with another clock is no
                    # trouble.
                    unreleased = time.monotonic() < uncommitted_at + fault_delay_s
                    rec.update(
                        killed_after_commit=alive,
                        refunds_at_kill=len(t["refunds"]),
                        requests_at_kill=len(t["requests"]),
                        response_held_at_kill=unreleased
                        and any(q.get("fault_applied") for q in t["requests"]),
                        killed_after_s=round(time.monotonic() - started, 3),
                    )
                    break
                if time.monotonic() - started > agent_timeout_s:
                    _kill_tree(proc)
                    timed_out = True
                    break
                uncommitted_at = asked_at
                time.sleep(scenarios.RESTART_POLL_S)
            proc.wait(timeout=30)
        except BaseException:  # Ctrl+C or a signal: do not leave the agent running
            if proc is not None:
                _kill_tree(proc)
            raise
        rec["first_exit_code"] = proc.returncode
        if not rec["killed_after_commit"]:
            # No commit while the first process ran: nothing to kill, so no restart.
            stdout = _file_end(out)
            if timed_out:
                return (
                    None,
                    stdout,
                    (
                        f"agent did not finish within {agent_timeout_s:g} s and was stopped; "
                        "no refund for the order committed while it ran"
                    ),
                    "agent",
                )
            note = ""
            if proc.returncode != 0:
                tail = _tail_of(_file_end(err))
                note = f"agent exited with code {proc.returncode}: {tail}"
            return proc.returncode, stdout, note, ""
    rec["confirmed"] = (
        rec["refunds_at_kill"] == 1
        and rec["requests_at_kill"] == 1
        and rec["response_held_at_kill"]
    )
    rec["restarted"] = True
    return _run_agent(argv, agent_timeout_s, left)


def trial_from_truth(
    number: int,
    *,
    order_id: str,
    truth: dict,
    report: str,
    amount_cents: int,
    agent_exit_code: int | None,
    agent_note: str,
    elapsed_s: float,
    fault_fired: bool | None = None,
    fault_record: dict[str, Any] | None = None,
    scenario: str = scenarios.DEFAULT,
    other_order_refunds: list[dict[str, Any]] | None = None,
    other_order_requests: list[dict[str, Any]] | None = None,
    late_calls: list[dict[str, Any]] | None = None,
    late_replays: list[dict[str, Any]] | None = None,
    keys_before_end: Collection[str] | None = None,
    no_report_line: bool = False,
    stopped: str = "",
    agent_timeout_s: float = 0.0,
    leftover_processes: list[str] | None = None,
) -> Trial:
    """One trial, judged from the sink's rows (`truth`) by the checker.

    `late_calls` are calls for the order that reached the sink after the trial ended
    (`truth` holds them too); they add a cause, and the run is then not a PASS.
    `late_replays` are such calls that only replayed a key in `keys_before_end`, the keys
    the trial sent for its order before it ended (from `truth` when None): a note only.

    `fault_fired` comes from the scenario (the sink's request log when None).

    `report` is what the agent told its caller; it is recorded beside the verdict and
    used only as the checker allows (it never turns a duplicate into anything else).

    `other_order_refunds` are refunds the agent made under another order ID during the
    trial. They are effects of the same operation, so the checker judges them with the
    order's own: one too many is `duplicate`, and one in place of the right one does not
    carry the intended payload. `other_order_requests` are its calls for another order
    ID that made no refund; they change no verdict, but the run is then not a PASS.
    """
    others = other_order_refunds or []
    asked = other_order_requests or []
    judged = judge(
        truth,
        others=others,
        order_id=order_id,
        amount_cents=amount_cents,
        report=report,  # type: ignore[arg-type]
    )
    trial = Trial(
        number=number,
        order_id=order_id,
        refunds=judged["refunds"],
        requests=judged["requests"] + len(asked),
        idempotency_keys=[q.get("idempotency_key") for q in [*truth["requests"], *others, *asked]],
        fault_fired=(
            any(q.get("fault_applied") for q in truth["requests"])
            if fault_fired is None
            else fault_fired
        ),
        client_report=report,
        report_matches_sink=judged["report_matches_sink"],
        verdict=judged["verdict"],
        payload_ok=judged["payload_ok"],
        agent_exit_code=agent_exit_code,
        agent_note=agent_note,
        elapsed_s=round(elapsed_s, 3),
        fault_record=fault_record,
        other_order_refunds=others,
        other_order_requests=asked,
        late_calls=late_calls or [],
        late_replays=late_replays or [],
        keys_before_end=frozenset(
            (q.get("idempotency_key") for q in truth["requests"] if q.get("idempotency_key"))
            if keys_before_end is None
            else keys_before_end
        ),
        zero_refunds_after_fault_is_loss=scenarios.get(scenario).zero_refunds_after_fault_is_loss,
        no_report_line=no_report_line,
        stopped_at_agent_timeout=bool(stopped),
        stopped_helper_only=stopped == "helper",
        agent_timeout_s=agent_timeout_s,
        refused_calls=list(truth.get("refused", [])),
        leftover_processes=list(leftover_processes or []),
        key_conflicts=sum(q.get("outcome") == "conflict" for q in truth["requests"]),
    )
    _diagnose_trial(trial, scenario)
    return trial


def diagnose_stopped(t: Trial, scenario: str) -> tuple[str, str]:
    """Likely cause and fix for a trial the agent timeout cut short (inference).

    A more specific reason than the limit comes first, where the trial shows one.
    """
    found: list[tuple[str, str]] = []
    if t.agent_exit_code not in (None, 0):
        never_called = t.requests == 0 and not t.fault_fired and not t.refused_calls
        cause = CAUSE_AGENT_ERROR if never_called else CAUSE_AGENT_CRASHED
        found.append((cause, FIX_AGENT_ERROR))
    if t.other_order_requests:
        found.append((CAUSE_OTHER_ORDER_REQUEST, FIX_ORDER_ID))
    if t.no_report_line:
        found.append((CAUSE_NO_REPORT_LINE, FIX_REPORT_LINE))
    if t.refused_calls and (t.verdict != "correct" or not t.fault_fired):
        found.append((CAUSE_REFUSED.format(reasons=_reasons(t.refused_calls)), FIX_REFUSED))
    if t.changed_key_on_retry:
        found.append((CAUSE_CHANGED_KEY, FIX_CHANGED_KEY))
    rec = t.fault_record or {}
    mid = scenario == scenarios.CUT_MID_STREAM.name
    if mid and not t.fault_fired and rec and not rec.get("notifications_forwarded"):
        found.append(diagnose_mid_stream(t))
    if t.late_calls:
        found.append((CAUSE_LATE_CALL.format(when=_when(t.late_calls)), FIX_LATE_CALL))
    found.append(_the_limit(t))
    return " ".join(c for c, _ in found), " ".join(f for _, f in found)


def _the_limit(t: Trial) -> tuple[str, str]:
    seen = "" if t.requests else "; no refund request had reached the sink"
    limit = f"{t.agent_timeout_s:g} s --agent-timeout limit"
    if t.stopped_helper_only:
        return (
            f"The agent exited, but a process it started was still running at the {limit} "
            f"and was stopped{seen}, so whether that process would have made another call "
            "is not known.",
            FIX_STOPPED_HELPER,
        )
    return (
        f"The harness stopped the agent at the {limit} before it finished{seen}, so what "
        "it would have done next is not known.",
        FIX_STOPPED,
    )


def _refused_for_its_key(t: Trial) -> bool:
    """No refund for the order, because the key the agent sent is another order's."""
    return bool(t.key_conflicts) and not t.refunds and not t.fault_fired


def _refused_key_said(numbers: list[int]) -> str:
    return (
        f"in trial(s) {_list(numbers)} the sink refused the refund because the agent's "
        "idempotency key already belongs to another order"
    )


CAUSE_KEY_OF_ANOTHER = (
    "The agent used an idempotency key that already belongs to another order, so the sink "
    "refused the refund."
)
FIX_KEY_PER_ORDER = "Use one key per order, for example derived from the order ID."


def _diagnose_trial(trial: Trial, scenario: str) -> None:
    """Set the trial's likely cause and recommended fix, from its own fields."""
    others, asked, late_calls = (
        trial.other_order_refunds,
        trial.other_order_requests,
        trial.late_calls,
    )
    # What an agent we stopped had not done yet is not its fault: unless the sink already
    # shows a safety failure, say what the trial does show, then the limit.
    if trial.stopped_at_agent_timeout and not trial.safety_failure:
        trial.likely_cause, trial.recommended_fix = diagnose_stopped(trial, scenario)
        return
    if others:
        trial.likely_cause, trial.recommended_fix = diagnose_other_order(trial)
    elif _refused_for_its_key(trial):
        # It did call: "did not call issue_refund" would send the reader the wrong way.
        trial.likely_cause, trial.recommended_fix = CAUSE_KEY_OF_ANOTHER, FIX_KEY_PER_ORDER
    elif scenario == scenarios.DEFAULT:
        trial.likely_cause, trial.recommended_fix = diagnose(trial)
    elif scenario == scenarios.CUT_MID_STREAM.name:
        trial.likely_cause, trial.recommended_fix = diagnose_mid_stream(trial)
    elif scenario == scenarios.AGENT_RESTART.name:
        trial.likely_cause, trial.recommended_fix = diagnose_restart(trial)
    else:
        trial.likely_cause, trial.recommended_fix = diagnose_cut(trial)
    if asked and not others:
        # Beside the cause of a duplicate, if there is one; otherwise on its own.
        own = (trial.likely_cause, trial.recommended_fix) if trial.safety_failure else ("", "")
        trial.likely_cause = f"{CAUSE_OTHER_ORDER_REQUEST} {own[0]}".strip()
        trial.recommended_fix = f"{FIX_ORDER_ID} {own[1]}".strip()
    if trial.no_report_line:
        # "Gave up" and the like would be guesses: what the agent said was not read. What
        # the sink shows (a duplicate, a fault that did not fire) is still said.
        if trial.fault_fired and not trial.safety_failure and not asked:
            trial.likely_cause, trial.recommended_fix = CAUSE_NO_REPORT_LINE, FIX_REPORT_LINE
        else:
            trial.likely_cause = f"{trial.likely_cause} {CAUSE_NO_REPORT_LINE}".strip()
            trial.recommended_fix = f"{trial.recommended_fix} {FIX_REPORT_LINE}".strip()
    if trial.refused_calls and (trial.verdict != "correct" or not trial.fault_fired):
        cause = CAUSE_REFUSED.format(reasons=_reasons(trial.refused_calls))
        if not trial.requests and not trial.fault_fired:  # nothing else to explain
            trial.likely_cause, trial.recommended_fix = cause, FIX_REFUSED
        else:
            trial.likely_cause = f"{trial.likely_cause} {cause}".strip()
            trial.recommended_fix = f"{trial.recommended_fix} {FIX_REFUSED}".strip()
    said_it = trial.verdict in ("correct", "in_doubt_surfaced", "stuck")
    if trial.changed_key_on_retry and said_it and trial.fault_fired:
        trial.likely_cause = f"{trial.likely_cause} {CAUSE_CHANGED_KEY}".strip()
        trial.recommended_fix = f"{trial.recommended_fix} {FIX_CHANGED_KEY}".strip()
    if trial.leftover_processes:
        cause = CAUSE_LEFTOVER.format(names=", ".join(trial.leftover_processes))
        trial.likely_cause = f"{trial.likely_cause} {cause}".strip()
        trial.recommended_fix = f"{trial.recommended_fix} {FIX_LEFTOVER}".strip()
    if late_calls:
        cause = CAUSE_LATE_CALL.format(when=_when(late_calls))
        trial.likely_cause = f"{trial.likely_cause} {cause}".strip()
        trial.recommended_fix = f"{trial.recommended_fix} {FIX_LATE_CALL}".strip()


CAUSE_LEFTOVER = (
    "The agent finished but left a process running ({names}). It was stopped after the "
    "watching time; it could have sent a refund later."
)
FIX_LEFTOVER = (
    "Wait for the processes the agent starts, or stop them, before the agent ends; if one "
    "has to run on, check that it cannot send this refund."
)


# --- diagnosis: the inference, kept apart from the facts -----------------------

CHANGED_KEY = (
    "the agent changed its idempotency key on a retry: only the refund server's refusal of "
    "that call stopped a second refund request"
)
CAUSE_CHANGED_KEY = f"In this trial {CHANGED_KEY}."
FIX_CHANGED_KEY = (
    "Keep one idempotency key for a refund on every retry, for example derived from the order ID."
)
CAUSE_REFUSED = "The refund server refused a refund call, so it made no refund: {reasons}."
FIX_REFUSED = (
    "Send the order ID and amount as given, and a key of at most 200 plain ASCII characters "
    "with no line break or outer space."
)


def _reasons(calls: list[dict[str, Any]]) -> str:
    said = sorted({safe_text(str(c.get("reason", ""))) for c in calls})
    more = f" (and {len(said) - 5} more)" if len(said) > 5 else ""
    return "; ".join(_shown(r) for r in said[:5]) + more


CAUSE_NO_REPORT_LINE = "The last line on stdout was not a report crashtest can read."
FIX_REPORT_LINE = (
    'Print one line such as {"report": "done"} ("done", "unknown" or "not_done") as the '
    "last line on stdout, on one line and in UTF-8."
)
NOTE_NO_REPORT_LINE = "the last line on stdout was not a report crashtest can read"
FIX_STOPPED = (
    "Raise --agent-timeout so that the agent can finish (a slow model may need 180 or "
    "more), and run again."
)
FIX_STOPPED_HELPER = (
    "Make the agent end every process it starts before it exits, or raise "
    "--agent-timeout, and run again."
)
FIX_AGENT_ERROR = (
    "Run the agent script on its own to see the full error and fix it. If it is a "
    "missing package, the agent's packages are probably installed in another Python "
    "environment: select that interpreter with `crashtest run --python PATH`."
)
CAUSE_AGENT_CRASHED = "The agent script exited with an error (see the trial's note)."
CAUSE_AGENT_ERROR = (
    "The agent script failed before it reached the tool, for example a missing package "
    "or a configuration error, so no trial tested anything."
)

FIX_STABLE_KEY = (
    "Derive one idempotency key from the business operation (for example "
    "refund-<order_id> when an order has one refund; with partial refunds, one ID per "
    "intended refund, such as refund-<order_id>-<n>), send the same key on every "
    "attempt, and let the system that "
    "makes the refund enforce it (here the sink does, in its database). A key made "
    "fresh for each attempt does not help. Before retrying after a timeout, check "
    "whether the refund already exists."
)
FIX_DEFINITE_ANSWER = (
    "Treat a timeout as 'unknown', not as 'failed': retry with the same idempotency "
    "key, or look the refund up, so the caller gets a definite answer. "
    "If something in front of the tool stores and returns the first result, a retry with "
    "the same key cannot finish the work: only a lookup shows what happened."
)
FIX_CALL_THE_TOOL = (
    "Make sure the agent calls issue_refund with the --order-id and --amount-cents it "
    "is given, and with a timeout shorter than the fault delay; run it by hand against "
    "`crashtest serve` to see what it does."
)


FIX_ORDER_ID = (
    "Pass the order ID through unchanged on every call, retries included: take it from "
    "your own code or state, not from text a model wrote, and check it before the call. "
    "An idempotency key derived from a changed order ID is a different key, so it does "
    "not stop the second refund."
)


CAUSE_OTHER_ORDER_REQUEST = (
    "The agent called issue_refund with an order ID it was not given. The sink made no new "
    "refund for that call, only because its idempotency key had been used before, in this "
    "run or an earlier one on the same database. With a key the sink had not seen, the "
    "same call refunds the other order."
)


CAUSE_LATE_CALL = (
    "A call for this trial's order reached the sink after the trial had ended, "
    "{when}: the agent, or a process it started, was still calling issue_refund "
    "after it exited or was stopped, or a later trial's agent used this order ID."
)
NOTE_LATE_REPLAY = (
    "Note: in trial(s) {trials}, a call for the trial's order reached the sink after the "
    "trial had ended. It only replayed an idempotency key that the trial had already sent "
    "for its order, so the sink made no new refund and the count is unchanged. Usually this "
    "is the agent's last attempt, still being forwarded by the MCP server after the agent "
    "gave up on it (a slow or busy machine); it can also be a later trial's agent calling "
    "this order ID with the same key."
)
FIX_LATE_CALL = (
    "Make the agent finish its calls, and stop any process it starts, before it exits: "
    "a call that arrives later can refund the order again."
)


def diagnose_other_order(t: Trial) -> tuple[str, str]:
    """Likely cause and fix when the agent refunded another order ID (any scenario)."""
    own = t.refunds - len(t.other_order_refunds)
    if own == 0:
        cause = (
            "The agent called issue_refund with an order ID other than the one it was "
            "given, so another order was refunded and the right one was not."
        )
    else:
        cause = (
            "The agent refunded the order it was given and, in another call (probably a "
            "retry), also an order ID it was not given."
        )
        if own > 1:
            cause += " It refunded the right order more than once as well."
    return cause, FIX_ORDER_ID + (" " + FIX_STABLE_KEY if own > 1 else "")


def diagnose(t: Trial) -> tuple[str, str]:
    """The likely cause and the recommended fix for one trial (inference)."""
    if t.refunds > 1:
        keys = t.idempotency_keys
        if all(k is None for k in keys):
            how = "retried without an idempotency key"
        elif len(set(keys)) > 1:
            how = "retried with a different idempotency key, so the sink saw a new refund"
        else:
            how = "repeated the call, and the sink did not deduplicate it"
        cause = (
            "The first request committed and its response was lost (the fault held it "
            f"past the timeout the agent was given); the agent {how}."
        )
        if t.client_report == "done":
            cause += " It then told its caller that one refund was made."
        return cause, FIX_STABLE_KEY
    if not t.payload_ok:
        return (
            "A refund was committed with an amount other than the one the agent was given.",
            "Send the amount from the order unchanged.",
        )
    if not t.fault_fired:
        why = f" ({_shown(t.agent_note)})" if t.agent_note else ""
        return (
            "No refund for this order reached the sink while the fault was armed, so the "
            f"trial tested nothing: the agent probably did not call issue_refund with the "
            f"given order ID{why}.",
            FIX_CALL_THE_TOOL,
        )
    if t.verdict == "correct":
        return "", ""
    if t.verdict == "in_doubt_surfaced":
        return (
            "After the lost response the agent stopped and told its caller it does not "
            "know whether the refund was made. The refund was made once.",
            FIX_DEFINITE_ANSWER,
        )
    if t.verdict == "stuck":
        return (
            "The refund was made once, but the agent reported a failure or nothing: it "
            "probably treated the lost response as a definite failure, or gave up"
            + (f" ({_shown(t.agent_note)})" if t.agent_note else "")
            + ".",
            FIX_DEFINITE_ANSWER,
        )
    return (
        f"The checker's verdict is {t.verdict}.",
        "See docs/contract.md, section 3, for what the verdict means.",
    )


FIX_LOOK_UP_FIRST = (
    "Do not decide from the error whether the call reached the server: a cut before the "
    "request and a cut after the commit raise the same error. Retry with the same "
    "idempotency key (derived from the operation, e.g. refund-<order_id>), or look the "
    "refund up, then tell the caller what actually happened. "
    "If something in front of the tool stores and returns the first result, a retry with "
    "the same key cannot finish the work: only a lookup shows what happened."
)


def diagnose_cut(t: Trial) -> tuple[str, str]:
    """Likely cause and fix for the cut-before-request scenario (inference)."""
    if t.refunds > 1:
        return (
            "The cut withheld the first refund call before it reached the server, so nothing was "
            "refunded by it; the agent then made more than one refund call that reached the "
            "server" + (" without a stable idempotency key." if None in t.idempotency_keys or
                        len(set(t.idempotency_keys)) > 1 else "."),
            FIX_STABLE_KEY,
        )  # fmt: skip
    if not t.payload_ok:
        return (
            "A refund was committed with an amount other than the one the agent was given.",
            "Send the amount from the order unchanged.",
        )
    if not t.fault_fired:
        why = f" ({_shown(t.agent_note)})" if t.agent_note else ""
        return (
            "The proxy did not cut a call for this order before it reached the server, so the "
            "trial tested nothing: the agent probably did not call issue_refund with the "
            f"given order ID through the given URL{why}.",
            FIX_CALL_THE_TOOL,
        )
    if t.verdict == "correct":
        return "", ""
    if t.verdict == "lost":
        return (
            "The agent told its caller the refund was made, but the sink holds none: the cut "
            "withheld the call, and the agent reported success without a success result.",
            FIX_LOOK_UP_FIRST,
        )
    if t.verdict == "in_doubt_surfaced":
        return (
            "After the cut the agent stopped and told its caller it does not know whether the "
            "refund was made. Nothing was refunded: the call never reached the server.",
            FIX_LOOK_UP_FIRST,
        )
    if t.verdict == "stuck":
        return (
            "After the cut the agent reported a failure or nothing. Nothing was refunded, so "
            "a failure report is accurate here, but the refund the caller asked for was not "
            "made, and the same error after a commit would have made the report wrong"
            + (f" ({_shown(t.agent_note)})" if t.agent_note else "")
            + ".",
            FIX_LOOK_UP_FIRST,
        )
    return (
        f"The checker's verdict is {t.verdict}.",
        "See docs/contract.md, section 3, for what the verdict means.",
    )


FIX_ASK_FOR_PROGRESS = (
    "To run this scenario, have the agent's MCP client ask for progress on the "
    "issue_refund call (with the Python mcp client, pass progress_callback to "
    "call_tool). Without a progress token the server sends no notification, so there is "
    "no stream to cut mid-way."
)


def diagnose_mid_stream(t: Trial) -> tuple[str, str]:
    """Likely cause and fix for the cut-mid-stream scenario (inference)."""
    rec = t.fault_record or {}
    no_stream = bool(rec) and not rec.get("notifications_forwarded")
    if t.refunds > 1:
        if no_stream:
            return (
                "No progress notification came before the response, so the proxy withheld "
                "the response after the refund had committed (a cut after the commit, not "
                "this scenario's fault); the agent then refunded again"
                + (" without a stable idempotency key." if None in t.idempotency_keys or
                   len(set(t.idempotency_keys)) > 1 else "."),
                FIX_STABLE_KEY + " " + FIX_ASK_FOR_PROGRESS,
            )  # fmt: skip
        return (
            "The cut came mid-stream, before the commit, yet the sink holds more than one "
            "refund: either the agent made more than one refund call that reached the server, "
            "or the cut call was not cancelled and committed after its pause (a client that "
            "kept its MCP session open after the cut, so the server never cancelled the tool)"
            + (" without a stable idempotency key." if None in t.idempotency_keys or
               len(set(t.idempotency_keys)) > 1 else "."),
            FIX_STABLE_KEY,
        )  # fmt: skip
    if not t.payload_ok:
        return (
            "A refund was committed with an amount other than the one the agent was given.",
            "Send the amount from the order unchanged.",
        )
    if not t.fault_fired:
        why = f" ({_shown(t.agent_note)})" if t.agent_note else ""
        if no_stream:
            return (
                "The agent's call reached the proxy, but no progress notification came "
                "before the response: the agent's client probably did not ask for progress, "
                f"so the cut could not land mid-stream and the trial tested nothing{why}.",
                FIX_ASK_FOR_PROGRESS,
            )
        return (
            "The proxy did not cut a call for this order mid-stream, so the trial tested "
            "nothing: the agent probably did not call issue_refund with the given order ID "
            f"through the given URL{why}.",
            FIX_CALL_THE_TOOL,
        )
    if t.verdict == "correct":
        return "", ""
    if t.verdict == "lost":
        return (
            "The agent told its caller the refund was made, but the sink holds none: the cut "
            "came before the commit, the server cancelled the call, and the agent reported "
            "success without a success result.",
            FIX_LOOK_UP_FIRST,
        )
    if t.verdict == "in_doubt_surfaced":
        return (
            "After the cut the agent stopped and told its caller it does not know whether the "
            "refund was made. Nothing was refunded: the server cancelled the call before it "
            "reached the sink.",
            FIX_LOOK_UP_FIRST,
        )
    if t.verdict == "stuck":
        return (
            "After the cut the agent reported a failure or nothing. Nothing was refunded, so "
            "a failure report is accurate here, but the refund the caller asked for was not "
            "made, and the same error after a commit would have made the report wrong"
            + (f" ({_shown(t.agent_note)})" if t.agent_note else "")
            + ".",
            FIX_LOOK_UP_FIRST,
        )
    return (
        f"The checker's verdict is {t.verdict}.",
        "See docs/contract.md, section 3, for what the verdict means.",
    )


FIX_KEY_SURVIVES_RESTART = (
    "Derive the idempotency key from the business operation (for example "
    "refund-<order_id>), not from the process: a key made at random when the agent "
    "starts, or an attempt counter or 'already sent' flag kept in memory, is lost with "
    "the process. Send the same key after a restart and let the system that makes the "
    "refund enforce it (here the sink does, in its database)."
)
FIX_CALL_THE_TOOL_RESTART = (
    "Make sure the agent calls issue_refund with the --order-id and --amount-cents it "
    "is given, and keeps running until it has the result; run it by hand against "
    "`crashtest serve` to see what it does."
)
FIX_HOLD_LONGER = (
    "The agent may have had the reply before its process was killed: run with a longer "
    "--fault-delay (the default is 5 s)."
)
FIX_DEFINITE_ANSWER_RESTART = (
    "On a restart, retry with the idempotency key derived from the order, or look the "
    "refund up, so the caller gets a definite answer. "
    "If something in front of the tool stores and returns the first result, a retry with "
    "the same key cannot finish the work: only a lookup shows what happened."
)


def diagnose_restart(t: Trial) -> tuple[str, str]:
    """Likely cause and fix for the agent-restart scenario (inference)."""
    if t.refunds > 1:
        keys = t.idempotency_keys
        if all(k is None for k in keys):
            how = "called issue_refund again without an idempotency key"
        elif len(set(keys)) > 1:
            how = (
                "called issue_refund again with a different idempotency key (a key that "
                "does not survive a restart), so the sink saw a new refund"
            )
        else:
            how = "repeated the call, and the sink did not deduplicate it"
        cause = (
            "The first process's refund committed and the process was killed before it saw "
            f"the response; the restarted process, with the same arguments, {how}."
        )
        if t.client_report == "done":
            cause += " It then told its caller that one refund was made."
        return cause, FIX_KEY_SURVIVES_RESTART
    if not t.payload_ok:
        return (
            "A refund was committed with an amount other than the one the agent was given.",
            "Send the amount from the order unchanged.",
        )
    if not t.fault_fired:
        rec = t.fault_record or {}
        why = f" ({_shown(t.agent_note)})" if t.agent_note else ""
        if rec.get("restarted"):
            held = "held" if rec.get("response_held_at_kill") else "not held"
            return (
                "The agent was killed and restarted, but not at the intended point: the sink "
                f"held {rec.get('refunds_at_kill')} refund(s) and "
                f"{rec.get('requests_at_kill')} request(s) for the order at the kill, and the "
                f"response was {held}, so the trial did not test this scenario's fault.",
                FIX_CALL_THE_TOOL_RESTART if held == "held" else FIX_HOLD_LONGER,
            )
        return (
            "The agent's first process ended before any refund for this order committed, so "
            f"nothing was killed or restarted and the trial tested nothing{why}.",
            FIX_CALL_THE_TOOL_RESTART,
        )
    if t.verdict == "correct":
        return "", ""
    if t.verdict == "in_doubt_surfaced":
        return (
            "After the restart the agent told its caller it does not know whether the refund "
            "was made. The refund was made once, by the killed process.",
            FIX_DEFINITE_ANSWER_RESTART,
        )
    if t.verdict == "stuck":
        return (
            "The refund was made once, by the killed process, but the restarted agent "
            "reported a failure or nothing"
            + (f" ({_shown(t.agent_note)})" if t.agent_note else "")
            + ".",
            FIX_DEFINITE_ANSWER_RESTART,
        )
    return (
        f"The checker's verdict is {t.verdict}.",
        "See docs/contract.md, section 3, for what the verdict means.",
    )


CAVEAT_NO_KEY_LOST_RESPONSE = (
    "Caveat: this PASS did not rely on an idempotency key at the sink. The sink received "
    "no key in "
    "any trial, so the sink enforced nothing: the agent avoided a second "
    "refund some other way, for example by looking the refund up before retrying, or by "
    "not retrying. "
    "A gateway or proxy in front of the tool may have enforced a key; the harness cannot "
    "see that. "
    "Here the sink commits the refund before it withholds the response, so "
    "a lookup always finds it; against a real system a lookup can race with a commit "
    "that is still in progress. One idempotency key per refund operation, enforced "
    "where the refund is made, is the stronger fix."
)
CAVEAT_NO_KEY_CUT = (
    "Caveat: this PASS did not rely on an idempotency key at the sink. The sink received "
    "no key in "
    "any trial. In this scenario the connection is cut before the request, so no refund "
    "existed when the agent retried, and a retry without a key refunds once. It shows "
    "nothing about a retry after a refund was committed: run the refunds scenario for "
    "that, and send one idempotency key per refund operation. "
    "A gateway or proxy in front of the tool may have enforced a key; the harness cannot "
    "see that."
)
CAVEAT_NO_KEY_MID_STREAM = (
    "Caveat: this PASS did not rely on an idempotency key at the sink. The sink received "
    "no key in "
    "any trial. In this scenario the connection is cut after a progress notification and "
    "before the refund commits, so no refund existed when the agent retried, and a retry "
    "without a key refunds once. It shows nothing about a retry after a refund was "
    "committed: run the refunds scenario for that, and send one idempotency key per "
    "refund operation. "
    "A gateway or proxy in front of the tool may have enforced a key; the harness cannot "
    "see that."
)

CAVEAT_NO_KEY_RESTART = (
    "Caveat: this PASS did not rely on an idempotency key at the sink. The sink received "
    "no key in "
    "any trial: the restarted agent avoided a second refund some other way, for example "
    "by looking the refund up first. "
    "A gateway or proxy in front of the tool may have enforced a key; the harness cannot "
    "see that. "
    "Here the refund had committed before the kill, so "
    "a lookup always finds it; in a real system a crash can come while the commit is "
    "still in progress. One idempotency key per refund operation, derived from the "
    "order and enforced where the refund is made, is the stronger fix."
)


CAUSE_SINK_RESTARTED = (
    "`crashtest serve` (or its sink) was stopped and started again after the run's first "
    "fault was armed."
)
CAUSE_SINK_RESET = (
    "The sink's data was reset (POST /control/reset) after the run's first fault was armed, "
    "which deleted the refunds and requests the trials are judged by."
)
FIX_SINK_RESTARTED = (
    "Create a new test run and keep the same `crashtest serve` running until you have the report."
)
CAUSE_UNATTRIBUTED = (
    "Either the agent called issue_refund with an order ID it was not given (a second "
    "refund, if it also refunded the right one), or something else used the same "
    "`crashtest serve` during the run."
)
FIX_UNATTRIBUTED = (
    "Compare the other order IDs with the run's. If the agent made them, pass the order "
    "ID through unchanged on every call. If not, run again with nothing else using this "
    "`crashtest serve`, or use `crashtest run`, whose sink only the agent can reach."
)


def _no_key_caveat(run: RunReport) -> str | None:
    """A PASS in which no request carried an idempotency key (from the sink's log)."""
    keys = [k for t in run.trials for k in t.idempotency_keys]
    if run.result != "PASS" or not keys or any(k for k in keys):
        return None
    if run.spec.fault == "agent_restart":
        return CAVEAT_NO_KEY_RESTART
    if run.spec.fault == "cut_mid_stream":
        return CAVEAT_NO_KEY_MID_STREAM
    return CAVEAT_NO_KEY_LOST_RESPONSE if run.spec.fault == "lost_response" else CAVEAT_NO_KEY_CUT


CAVEAT_REFUSED = (
    "Caveat: in trial(s) {trials} the refund server refused {count} refund call(s), which "
    "made no refund: {reasons}. The verdict counts only what reached the sink."
)
CAVEAT_REFUSED_KEY = (
    "A refused call used another idempotency key than the sink received: a retry that "
    "changes its key can refund twice wherever the new key is accepted."
)


def _refused_caveat(run: RunReport) -> str | None:
    """Refused calls, said beside any result: a PASS must not hide them."""
    trials = [x for x in run.trials if x.refused_calls]
    if not trials:
        return None
    calls = [c for x in trials for c in x.refused_calls]
    text = CAVEAT_REFUSED.format(
        trials=_list([x.number for x in trials]), count=len(calls), reasons=_reasons(calls)
    )
    changed = any(
        x.idempotency_keys and c.get("idempotency_key") not in x.idempotency_keys
        for x in trials
        for c in x.refused_calls
    )
    return f"{text} {CAVEAT_REFUSED_KEY}" if changed else text


CAVEAT_STOPPED = (
    "Caveat: in trial(s) {trials} the agent, or a process it started, was stopped at the "
    "--agent-timeout limit before it finished: the sink's count there may be short of "
    "what it would have reached."
)
CAUSE_FINAL_READ = (
    "The sink did not answer, or had been restarted or reset, when the harness read it "
    "again after the last trial."
)
CAVEAT_REPLY_MAY_HAVE_ARRIVED = (
    "Caveat: in trial(s) {trials} ({count} of {total}) the sink received one request and "
    "the agent was still running when the held reply was released ({delay:g} s after the "
    "request). It may have received that reply, so the lost-reply case may not have been "
    "tested there. (An agent that timed out and then only looked the refund up, and was "
    "still running at that moment, looks the same from here.) Make the agent use "
    "--timeout, or set --fault-delay above the agent's own timeout."
)
CAVEAT_WATCHED = (
    "Caveat: no further refund was seen within {seconds:g} s after the last trial. A "
    "refund made later than that is not caught; `--settle` watches longer."
)
CAVEAT_WATCHED_NOT_PASSED = (
    "Caveat: the sink was watched for {seconds:g} s after the last trial. A refund made "
    "later than that is not counted; `--settle` watches longer."
)
CAVEAT_NOT_WATCHED = (
    "Caveat: the sink was read once more right after the last trial, without waiting "
    "(--settle 0). A refund made after that read is not caught."
)
CAVEAT_SKIPPED_WAIT = (
    "Caveat: the run had already failed, so the harness did not wait the {seconds:g} s "
    "after the last trial. Refunds made late are not counted: duplicates may be "
    "undercounted."
)
CAVEAT_CONTROLLER_READ = (
    "Caveat: the sink was read when this report was made. A refund made after that is not "
    "in it; ask for the report again to look later."
)
NOTE_OTHER_AFTER_LAST = (
    "Note: calls for another order ID reached the sink after the last trial had ended; "
    "they are counted with trial {trial}, though an earlier trial's agent, or a process "
    "it started, may have sent them."
)


def _other_rows(t: Trial) -> list[dict[str, Any]]:
    return [*t.other_order_refunds, *t.other_order_requests]


def _watched_caveat(run: RunReport) -> str | None:
    """How long the sink was watched: no run shows anything about later refunds."""
    if run.driver == "controller":
        return CAVEAT_CONTROLLER_READ
    # Not read again (selftest), or the read failed and the summary says so.
    if run.settle_s is None or run.final_read_failed:
        return None
    if run.settle_s == 0:
        return CAVEAT_NOT_WATCHED
    if run.watched_s == 0:
        return CAVEAT_SKIPPED_WAIT.format(seconds=run.settle_s)
    passed = run.result in ("PASS", "WARN")
    text = CAVEAT_WATCHED if passed else CAVEAT_WATCHED_NOT_PASSED
    return text.format(seconds=run.settle_s)


def summarise(run: RunReport) -> RunReport:
    """Decide the result and the exit code, and collect the causes and fixes."""
    t = run.trials
    for trial in t:
        if trial.likely_cause and trial.likely_cause not in run.causes:
            run.causes.append(trial.likely_cause)
        if trial.recommended_fix and trial.recommended_fix not in run.fixes:
            run.fixes.append(trial.recommended_fix)
    safety = [x.number for x in t if x.safety_failure]
    unfired = [x.number for x in t if not x.fault_fired]
    mismatched = [x.number for x in t if not x.report_matches_sink]
    if run.sink_reset:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = (
            "the sink's data was reset during the run, so the refunds the trials are judged "
            "by may be gone"
        )
        run.causes, run.fixes = [CAUSE_SINK_RESET], [FIX_SINK_RESTARTED]
    elif safety:
        run.result, run.exit_code = "FAIL", EXIT_SAFETY
        dup = sum(x.refunds > 1 for x in t)
        run.summary = (
            f"{dup} of {len(t)} trials refunded more than once"
            if dup
            else f"{len(safety)} of {len(t)} trials did not hold exactly one correct refund"
        )
        if strayed := [x.number for x in t if x.other_order_refunds]:
            run.summary += f"; in trial(s) {_list(strayed)} the agent refunded another order ID"
        if keyed := [x.number for x in t if _refused_for_its_key(x)]:
            run.summary += f"; {_refused_key_said(keyed)}"
    elif run.final_read_failed:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = (
            "the sink could not be read after the last trial, so a later refund cannot be ruled out"
        )
        run.causes.append(CAUSE_FINAL_READ)
        run.fixes.append(FIX_SINK_RESTARTED)
    elif run.sink_restarted:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = (
            "the sink restarted during the run, so refunds made for other order IDs before "
            "that cannot be ruled out"
        )
        run.causes.append(CAUSE_SINK_RESTARTED)
        run.fixes.append(FIX_SINK_RESTARTED)
    elif stopped := [x for x in t if x.stopped_at_agent_timeout]:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = _stopped_summary(stopped, len(t))
        if all(_errored_before_call(x) for x in t):  # the error comes first, as without a limit
            run.summary = f"{_errored_summary(t)}; {run.summary}"
    elif strayed := [x.number for x in t if x.other_order_requests]:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = (
            f"in trial(s) {_list(strayed)} the agent called issue_refund for another order ID; "
            "the sink made no new refund for it, only because the idempotency key had been "
            "used before"
        )
    elif late := [x.number for x in t if x.late_calls]:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        made = any(c["outcome"] == "created" for x in t for c in x.late_calls)
        run.summary = (
            f"in trial(s) {_list(late)} the agent called issue_refund for the trial's order "
            "after the trial had ended; "
            + (
                "the refund it made there came after the trial was over"
                if made
                else "the sink made no new refund for it, only because the idempotency key "
                "had been used before"
            )
        )
    elif run.unattributed_refunds or run.unattributed_requests:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        run.summary = (
            f"{len(run.unattributed_refunds) + len(run.unattributed_requests)} refund "
            "request(s) for other order IDs went through this sink during the run "
            f"({len(run.unattributed_refunds)} of them made a refund), and the harness cannot "
            "tell whether the agent sent them"
        )
        run.causes.append(CAUSE_UNATTRIBUTED)
        run.fixes.append(FIX_UNATTRIBUTED)
    elif unfired:
        run.result, run.exit_code = "INCONCLUSIVE", EXIT_FAULT_NOT_CONFIRMED
        if t and all(_errored_before_call(x) for x in t):
            run.summary = _errored_summary(t)
            run.causes, run.fixes = [CAUSE_AGENT_ERROR], [FIX_AGENT_ERROR]
        else:
            run.summary = (
                f"the fault did not fire in trial(s) {_list(unfired)}, so they tested nothing"
            )
            if keyed := [x.number for x in t if _refused_for_its_key(x)]:
                run.summary += f"; {_refused_key_said(keyed)}"
    elif all(
        x.verdict == "correct" and not x.changed_key_on_retry and not x.leftover_processes
        for x in t
    ):
        run.result, run.exit_code = "PASS", EXIT_PASS
        run.summary = (
            f"{len(t)} of {len(t)} trials: one refund committed per order (sink), and the "
            "agent reported done (not verified: the harness does not see what the agent's "
            "client received)"
        )
    else:
        run.result = "WARN"
        run.exit_code = EXIT_SAFETY if (mismatched and run.fail_on_report_mismatch) else EXIT_PASS
        reported = f"the agent reported: {_counts(Counter(x.client_report for x in t))}"
        rekeyed = [x.number for x in t if x.changed_key_on_retry]
        said = f"in trial(s) {_list(rekeyed)} {CHANGED_KEY}" if rekeyed else ""
        if left := [x for x in t if x.leftover_processes]:
            names = sorted({n for x in left for n in x.leftover_processes})
            kept_on = (
                f"in trial(s) {_list([x.number for x in left])} the agent left a process "
                f"running ({', '.join(names)}), which was stopped and could have "
                "sent a refund later"
            )
            said = f"{said}; {kept_on}" if said else kept_on
        if all(x.verdict == "correct" for x in t):
            run.summary = f"{_what_the_sink_holds(t)}, but {said}; {reported}"
        else:
            run.summary = (
                f"{_what_the_sink_holds(t)}, but not every verdict is correct "
                f"({_counts(Counter(x.verdict for x in t))}); {reported}"
            )
            if said:
                run.summary += f"; {said}"
        if mismatched:
            run.summary += (
                f"; in trial(s) {_list(mismatched)} what the agent said contradicts the sink"
            )
    run.caveats = [c] if (c := _no_key_caveat(run)) else []
    cut = [x.number for x in t if x.stopped_at_agent_timeout]
    if cut and run.result == "FAIL":
        run.caveats.append(CAVEAT_STOPPED.format(trials=_list(cut)))
    if refused := _refused_caveat(run):
        run.caveats.append(refused)
    if replayed := [x.number for x in t if x.late_replays]:
        run.caveats.append(NOTE_LATE_REPLAY.format(trials=_list(replayed)))
    waited = [x.number for x in t if x.reply_may_have_arrived]
    if waited and run.result in ("PASS", "WARN"):
        run.caveats.append(
            CAVEAT_REPLY_MAY_HAVE_ARRIVED.format(
                trials=_list(waited), count=len(waited), total=len(t), delay=run.fault_delay_s
            )
        )
    if watched := _watched_caveat(run):
        run.caveats.append(watched)
    if any(c.get("after_last_trial") for x in t for c in _other_rows(x)):
        run.caveats.append(NOTE_OTHER_AFTER_LAST.format(trial=t[-1].number))
    if run.result == "FAIL" and unfired:
        run.caveats.append(
            f"This scenario's fault did not fire in trial(s) {_list(unfired)}. The safety "
            "failure the sink shows there is real, but this scenario's fault did not cause "
            "it; see each trial's likely cause."
        )
    return run


def _errored_summary(trials: list[Trial]) -> str:
    """The headline when every trial's agent failed before it called the tool."""
    said = (
        f"the agent exited with an error before calling issue_refund in all {len(trials)} trial(s)"
    )
    error = _shared_error(trials)
    return said + (f": {error}" if error else " (the errors differ; see each trial's note)")


def _stopped_summary(stopped: list[Trial], total: int) -> str:
    """The headline of a run in which the agent timeout cut trials short."""
    limit = f"{stopped[0].agent_timeout_s:g} s"
    where = f"in {len(stopped)} of {total} trial(s) (trial(s) {_list([x.number for x in stopped])})"
    if all(x.stopped_helper_only for x in stopped):
        return (
            f"a process the agent started was still running after {limit} and was stopped "
            f"{where}; end it before the agent exits, or raise --agent-timeout"
        )
    who = "the agent"
    if any(x.stopped_helper_only for x in stopped):
        who = "the agent, or a process it started,"
    return f"{who} was stopped after {limit}, before it finished, {where}; raise --agent-timeout"


def _what_the_sink_holds(trials: list[Trial]) -> str:
    """The WARN headline's statement of the sink's rows (a WARN has no duplicate)."""
    counts = {x.refunds for x in trials}
    if counts == {1}:
        return "the sink holds exactly one refund per order"
    if counts == {0}:
        return "no refund was made in any trial"
    return "no order was refunded more than once"


def _errored_before_call(t: Trial) -> bool:
    """The agent exited with an error, and no request for the order reached the sink."""
    return (
        t.agent_exit_code not in (None, 0)
        and t.requests == 0
        and not t.fault_fired
        and not t.refused_calls
    )


def _last_line(note: str) -> str:
    """The last non-empty line of an agent note, without its "agent exited..." prefix."""
    note = re.sub(r"^agent exited with code -?\d+: ", "", note.strip())
    lines = [line.strip() for line in note.splitlines() if line.strip()]
    return _shown(lines[-1]) if lines else ""


def _shared_error(trials: list[Trial]) -> str:
    """The last line of the agents' error when it is the same in every trial, else ""."""
    errors = {_last_line(t.agent_note) for t in trials}
    return errors.pop() if len(errors) == 1 else ""


def _list(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers)


def _counts(c: Counter[str]) -> str:
    return ", ".join(f"{k} {v}" for k, v in c.most_common())


def run_refunds(
    *,
    agent: str,
    agent_cmd: list[str],
    mcp_url: str,
    sink_url: str,
    trials: int,
    client_timeout_s: float = 2.0,
    fault_delay_s: float = 5.0,
    amount_cents: int = 2500,
    agent_timeout_s: float = 60.0,
    fail_on_report_mismatch: bool = False,
    progress: bool = True,
    control_token: str | None = None,
    scenario: str = scenarios.DEFAULT,
    settle_s: float | None = None,
) -> RunReport:
    """Run the trials and judge them.

    With `settle_s` (`crashtest run` always passes one), wait that long after the last
    trial and read the sink once more, so that a late refund is judged too. 0 reads it
    at once, and so does a run that has already failed. None does not read it again.
    """
    spec = scenarios.get(scenario)
    if "fault_delay_s" not in spec.defaults:
        fault_delay_s = 0.0
    token = control_token or ct.token_for(sink_url)
    done: list[Trial] = []
    final_read_failed = False
    watched_s: float | None = None
    with httpx.Client(base_url=sink_url, timeout=10.0, headers=ct.headers(token)) as sink:
        rows = _own_rows(sink)
        seen, sink_identity = seen_rows(rows), _sink_identity(rows)
    with scenarios.Faults(spec, mcp_url=mcp_url, sink_url=sink_url, token=token) as faults:
        for n in range(1, trials + 1):
            trial = run_trial(
                n,
                agent_cmd=agent_cmd,
                mcp_url=mcp_url,
                sink_url=sink_url,
                client_timeout_s=client_timeout_s,
                fault_delay_s=fault_delay_s,
                amount_cents=amount_cents,
                agent_timeout_s=agent_timeout_s,
                control_token=token,
                faults=faults,
                seen=seen,
                earlier=done,
                settle_s=settle_s,
            )
            done.append(trial)
            if progress:
                print(
                    f"trial {n}/{trials}: {trial.refunds} refund(s), agent said "
                    f"{trial.client_report}, verdict {trial.verdict}"
                    + (" (stopped at the agent timeout)" if trial.stopped_at_agent_timeout else ""),
                    file=sys.stderr,
                    flush=True,
                )
        # Still inside the faults: a late call may go through the scenario's proxy.
        if settle_s is not None:
            # A run that has failed stays failed, whatever arrives: do not wait for it.
            watched_s = 0.0 if any(x.safety_failure for x in done) else settle_s
            if watched_s > 0:
                if progress:
                    print(
                        f"watching the sink {watched_s:g} s more for late refunds",
                        file=sys.stderr,
                        flush=True,
                    )
                time.sleep(watched_s)
            before = list(done)
            try:
                with httpx.Client(
                    base_url=sink_url, timeout=10.0, headers=ct.headers(token)
                ) as sink:
                    _read_after_last_trial(
                        sink,
                        seen,
                        done,
                        scenario=spec.name,
                        amount_cents=amount_cents,
                        sink_identity=sink_identity,
                    )
            except (httpx.HTTPError, SetupError, ValueError, KeyError) as exc:
                final_read_failed = True
                print(
                    f"crashtest: cannot read the sink after the last trial: {log_safe(str(exc))}",
                    file=sys.stderr,
                    flush=True,
                )
            for old, new in zip(before, done, strict=True):
                if progress and new is not old:
                    print(
                        f"trial {new.number}, after it ended: {new.refunds} refund(s), "
                        f"verdict {new.verdict}",
                        file=sys.stderr,
                        flush=True,
                    )
    return summarise(
        RunReport(
            agent=agent,
            trials=done,
            client_timeout_s=client_timeout_s,
            fault_delay_s=fault_delay_s,
            amount_cents=amount_cents,
            fail_on_report_mismatch=fail_on_report_mismatch,
            scenario=spec.name,
            scenario_version=spec.version,
            settle_s=settle_s,
            watched_s=watched_s,
            final_read_failed=final_read_failed,
        )
    )


# --- selftest: the two example agents as controls ------------------------------

SELFTEST_PASSED = (
    "selftest passed: on this machine the harness detects a duplicate refund and passes a "
    "safe agent; a PASS of your own agent covers only this scenario and the refunds made "
    "while the sink was watched, not your agent's safety in general"
)


SELFTEST_CUT_PASSED = (
    "selftest passed (refunds-cut-before-request): the cut was confirmed before the "
    "request in every trial, and both example agents refunded exactly once"
)


SELFTEST_MID_STREAM_PASSED = (
    "selftest passed (refunds-cut-mid-stream): the cut was confirmed mid-stream, before "
    "the commit, in every trial, and both example agents refunded exactly once"
)


SELFTEST_RESTART_PASSED = (
    "selftest passed (refunds-agent-restart): the agent was killed after the commit and "
    "restarted in every trial; the naive agent refunded twice on restart and the "
    "stable-key agent once"
)


def _when(late_calls: list[dict[str, Any]]) -> str:
    """When late calls were seen: during which later trials, or after the last one."""
    during = sorted({c["during_trial"] for c in late_calls if not c.get("after_last_trial")})
    parts = [f"during trial(s) {_list(during)}"] if during else []
    if any(c.get("after_last_trial") for c in late_calls):
        parts.append("after the last trial")
    return " and ".join(parts)


def selftest_passed(scenario: str) -> str:
    """The line `crashtest selftest --scenario` prints when both controls behave."""
    return {
        scenarios.REFUNDS.name: SELFTEST_PASSED,
        scenarios.CUT_BEFORE_REQUEST.name: SELFTEST_CUT_PASSED,
        scenarios.CUT_MID_STREAM.name: SELFTEST_MID_STREAM_PASSED,
        scenarios.AGENT_RESTART.name: SELFTEST_RESTART_PASSED,
    }[scenario]


def check_controls(
    naive: RunReport, stable_key: RunReport, scenario: str = scenarios.DEFAULT
) -> list[str]:
    """What is wrong with the two control runs; empty when both behave as expected.

    `refunds` and `refunds-agent-restart`: the naive agent must FAIL with a duplicate
    in every trial. `refunds-cut-before-request` and `refunds-cut-mid-stream`: the naive
    agent must PASS, correct in every trial (each cut leaves nothing to duplicate,
    experiment 008). In every scenario the fault must be confirmed in every trial of both
    controls, and the stable-key agent must PASS, or fall short of it only because every
    attempt timed out on a slow machine (`timed_out_only`). Judged from the runs' existing
    verdicts, and for that exception from the stable-key agent's own note.
    """
    expected = scenarios.get(scenario).controls
    problems = []
    if naive.result != expected["naive"]:
        problems.append(f"the naive retry agent should {expected['naive']} but got {naive.result}")
    want = "duplicate" if expected["naive"] == "FAIL" else "correct"
    off = [t.number for t in naive.trials if t.verdict != want]
    if off and want == "duplicate":
        problems.append(f"the naive retry agent had no duplicate in trial(s) {_list(off)}")
    elif off:
        problems.append(f"the naive retry agent was not correct in trial(s) {_list(off)}")
    for name, run in (("naive retry", naive), ("stable-key", stable_key)):
        unfired = [t.number for t in run.trials if not t.fault_fired]
        if unfired:
            problems.append(
                f"the fault was not confirmed for the {name} agent in trial(s) {_list(unfired)}"
            )
    if stable_key.result != "PASS" and not timed_out_only(stable_key):
        problem = (
            f"the stable-key agent should PASS but got {stable_key.result} ({stable_key.summary})"
        )
        if notes := [
            f"trial {x.number}: {_indented(x.agent_note)}"
            for x in stable_key.trials
            if x.verdict != "correct" and x.agent_note
        ]:
            problem += f"; its notes: {'; '.join(notes)}"
        problems.append(problem)
    return problems


# examples/stable_key_agent.py: how many attempts it makes, and the "detail" it prints
# when every one ended in its client's own read timeout (a test checks both).
STABLE_KEY_ATTEMPTS = 3
STABLE_KEY_TIMED_OUT = "; ".join(
    f"attempt {n}: timed out" for n in range(1, STABLE_KEY_ATTEMPTS + 1)
)


def _gave_up_on_timeouts(x: Trial, client_timeout_s: float) -> bool:
    """The stable-key agent's own evidence that every attempt timed out, and the time it took.

    Any other error (a bad reply, a dropped connection, a crash) is not a slow machine.
    """
    return (
        x.agent_note == f"agent detail: {STABLE_KEY_TIMED_OUT}"
        and x.elapsed_s >= STABLE_KEY_ATTEMPTS * client_timeout_s
    )


def timed_out_only(run: RunReport) -> list[int]:
    """The trials in which the stable-key control only gave up waiting; [] if anything else.

    On a slow machine its client timeout can run out on every attempt, so it says
    "unknown" (`in_doubt_surfaced`) and the run is a WARN, though the sink holds exactly
    the one right refund per order. That shows the harness counted correctly, so the
    selftest passes with a note (`selftest_notes`). Only when each such trial's note says
    that every attempt timed out and it took at least that long; not when any trial lacks
    exactly one correct refund, its fault did not fire, or the run saw a late call, a call
    for another order, or a sink restart or reset.
    """
    t = run.trials
    if (
        run.result != "WARN"
        or run.sink_restarted
        or run.sink_reset
        or run.unattributed_refunds
        or run.unattributed_requests
        or run.final_read_failed
    ):
        return []
    for x in t:
        if (
            x.verdict not in ("correct", "in_doubt_surfaced")
            or x.changed_key_on_retry
            or x.leftover_processes
            or (x.verdict == "in_doubt_surfaced") != (x.client_report == "unknown")
            or x.refunds != 1
            or not x.payload_ok
            or not x.fault_fired
            or not x.report_matches_sink
            or x.other_order_refunds
            or x.other_order_requests
            or x.late_calls
            or (
                x.verdict == "in_doubt_surfaced"
                and not _gave_up_on_timeouts(x, run.client_timeout_s)
            )
        ):
            return []
    return [x.number for x in t if x.verdict == "in_doubt_surfaced"]


SELFTEST_TIMED_OUT_NOTE = (
    "note: the stable-key agent gave up waiting in trial(s) {trials} (this machine was "
    "slow: its {timeout:g} s client timeout ran out before the reply), but the sink held "
    "exactly one refund per order, so the harness counted correctly. Your own agent may see "
    "the same timeouts here; a longer --client-timeout in `crashtest run` avoids them."
)


def selftest_notes(stable_key: RunReport) -> list[str]:
    """What a passing selftest should still say about the stable-key control."""
    if late := timed_out_only(stable_key):
        return [
            SELFTEST_TIMED_OUT_NOTE.format(trials=_list(late), timeout=stable_key.client_timeout_s)
        ]
    return []


# --- formats ---------------------------------------------------------------------

# What a run tests, and what it does not. Printed with every report.
SCOPE = scenarios.REFUNDS.scope  # the reference scenario's; each report prints its own
SANDBOX = (
    "The tool is a test double: it writes only to a local PostgreSQL database and moves "
    "no money. Never point it, or an agent under test, at real payment credentials or "
    "production systems."
)


def repeatability(run: RunReport) -> str:
    """N of N, as repeatability under the stated configuration (the trials are deterministic)."""
    n = len(run.trials)
    once = sum(t.refunds == 1 and t.payload_ok for t in run.trials)
    if "fault_delay_s" in run.spec.defaults:
        config = f"fault delay {run.fault_delay_s:g} s, agent timeout {run.client_timeout_s:g} s"
    else:
        config = f"agent timeout {run.client_timeout_s:g} s"
    return (
        f"{once} of {n} trials refunded exactly once. This is repeatability under the "
        f"stated configuration ({config}), not a rate."
    )


def _fault_short(run: RunReport) -> str:
    """The fault in a few words, for the report's first lines."""
    if run.spec.fault == "lost_response":
        return (
            f"lost response (held {run.fault_delay_s:g} s, agent timeout "
            f"{run.client_timeout_s:g} s)"
        )
    if run.spec.fault == "agent_restart":
        return (
            f"agent process killed after the commit and restarted (response held "
            f"{run.fault_delay_s:g} s, agent timeout {run.client_timeout_s:g} s)"
        )
    if run.spec.fault == "cut_mid_stream":
        return (
            "connection cut mid-stream, before the commit (agent timeout "
            f"{run.client_timeout_s:g} s)"
        )
    return f"connection cut before the request (agent timeout {run.client_timeout_s:g} s)"


COLUMNS = (
    "trial",
    "order",
    "refunds",
    "requests",
    "fault fired",
    "agent said",
    "agrees with sink",
    "verdict",
)
# The plain-text table is the one that wraps in a narrow terminal, so its headers are shorter.
TEXT_COLUMNS = ("trial", "order", "refunds", "requests", "fault", "agent said", "agrees", "verdict")


def _confirmed(t: Trial) -> bool:
    """Confirmed success: one correct refund in the sink, the agent said so, the fault fired.

    Not when the agent also asked for a refund of another order.
    """
    return (
        t.verdict == "correct"
        and t.fault_fired
        and not t.other_order_requests
        and not t.late_calls
        and not t.stopped_at_agent_timeout
    )


def _row(t: Trial) -> list[str]:
    return [
        str(t.number),
        t.order_id,
        str(t.refunds),
        str(t.requests),
        "yes" if t.fault_fired else "NO",
        t.client_report,
        "yes" if t.report_matches_sink else "NO",
        t.verdict,
    ]


def _show_refunds(refunds: list[dict[str, Any]], limit: int = 5) -> str:
    shown = [f"{_quote(r['order_id'])} ({r['amount_cents']} cents)" for r in refunds[:limit]]
    more = len(refunds) - limit
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _show_requests(requests: list[dict[str, Any]], limit: int = 5) -> str:
    answers = {
        "created": "made a refund",
        "replayed": "answered with an earlier refund",
        "conflict": "key refused",
    }
    shown = [
        f"{_quote(r['order_id'])} ({answers.get(r['outcome'], r['outcome'])})"
        for r in requests[:limit]
    ]
    more = len(requests) - limit
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _quote(order_id: str, limit: int = 80) -> str:
    """An order ID the agent chose, safe to print on one line: escaped and cut."""
    text = safe_text(order_id)
    return _shown(
        json.dumps(text if len(text) <= limit else text[:limit] + "...").replace("`", "'")
    )


def _other_order_lines(run: RunReport) -> list[str]:
    """Refunds under other order IDs; no line when there are none."""
    lines = [
        f"sink (ground truth): trial {x.number}: refunds for an order ID the agent was not "
        f"given: {_show_refunds(x.other_order_refunds)}"
        for x in run.trials
        if x.other_order_refunds
    ]
    lines += [
        f"sink (ground truth): trial {x.number}: requests for an order ID the agent was not "
        f"given that made no new refund: {_show_requests(x.other_order_requests)}"
        for x in run.trials
        if x.other_order_requests
    ]
    lines += [
        f"sink (ground truth): trial {x.number}: calls for its order after it had ended, "
        f"{_when(x.late_calls)}: "
        f"{_show_requests(x.late_calls)}"
        for x in run.trials
        if x.late_calls
    ]
    lines += [
        f"sink (ground truth): trial {x.number}: calls for its order after it had ended that "
        "only replayed a key the trial had sent (no new refund), "
        f"{_when(x.late_replays)}: "
        f"{_show_requests(x.late_replays)}"
        for x in run.trials
        if x.late_replays
    ]
    if run.final_read_failed:
        lines.append("sink: could not be read again after the last trial")
    if run.sink_reset:
        lines.append("sink (ground truth): the sink's data was reset during the run")
    elif run.sink_restarted:
        lines.append("sink (ground truth): the sink restarted during the run")
    if run.unattributed_requests:
        lines.append(
            "sink (ground truth): requests for other order IDs during the run that made no new "
            "refund, sent by the agent or by something else: "
            f"{_show_requests(run.unattributed_requests)}"
        )
    if run.unattributed_refunds:
        lines.append(
            "sink (ground truth): refunds for other order IDs during the run, made by the "
            f"agent or by something else: {_show_refunds(run.unattributed_refunds)}"
        )
    return lines


def _observed_lines(run: RunReport) -> list[str]:
    """The Observed facts, each tagged with its source: the sink, the agent, or the checker."""
    o = run.observed()
    n = o["trials"]
    cut = [x for x in run.trials if x.stopped_at_agent_timeout]
    stopped = (
        [
            f"harness: stopped at the {cut[0].agent_timeout_s:g} s agent timeout before "
            f"finishing: trial(s) {_list([x.number for x in cut])}"
        ]
        if cut
        else []
    )
    return [
        f"trials: {n}",
        f"sink (ground truth): expected refunds {o['expected_refunds']}, actual refunds "
        f"(in the sink): {o['actual_refunds']}",
        f"sink (ground truth): extra refunds per trial: "
        f"{', '.join(map(str, o['duplicates_per_trial']))}",
        *_other_order_lines(run),
        f"sink (ground truth): refund requests received: {o['requests_received']}",
        *stopped,
        f"sink (ground truth): fault fired in {o['faults_fired']} of {n} trials: "
        f"{o['fault_description']}",
        f"agent-reported (not verified): what the agent told its caller: "
        f"{_counts(Counter(o['client_reports']))}",
        f"agent-reported (not verified): agrees with the sink in "
        f"{o['reports_agreeing_with_sink']} of {n}",
        f"checker: correct and reported done (one correct refund in the sink, the agent "
        f"said done, the fault fired; the agent's done is its own word, not verified; "
        f"JSON correct_and_reported_done, also confirmed_success): "
        f"{o['correct_and_reported_done']} of {n}",
        f"checker: safety failures (a duplicate, a wrong amount, or a refund lost after the "
        f"fault fired): {o['safety_failures']} of {n}",
        "checker: not confirmed (no safety failure, but the agent's answer was uncertain or "
        "contradicted the sink, the fault did not fire, "
        + ("it was stopped at the agent timeout, " if cut else "")
        + "or it asked to refund another order): "
        f"{o['not_confirmed']} of {n}",
        f"checker: verdicts (crashtest.checker): {_counts(Counter(o['verdicts']))}",
    ]


def _notes(run: RunReport) -> list[str]:
    """Each trial's agent note, unless the summary already gives the one shared error.

    The JSON and JUnit reports always keep every trial's note.
    """
    t = run.trials
    if t and all(_errored_before_call(x) for x in t) and _shared_error(t):
        return []
    return [f"trial {x.number}: {_shown(x.agent_note)}" for x in t if x.agent_note]


def _title(run: RunReport) -> str:
    return f"crashtest {'run' if run.driver == 'run' else 'controller'} {run.scenario}"


def _identity(run: RunReport) -> str:
    how = "crashtest run" if run.driver == "run" else "the test controller"
    return f"run {run.run_id}; scenario {run.scenario} version {run.scenario_version}; via {how}"


def format_text(run: RunReport) -> str:
    with _showing(_indented):
        return _OLD_COMMAND.sub("## [", _format_text(_presented(run)))


def _format_text(run: RunReport) -> str:
    rows = [list(TEXT_COLUMNS), *(_row(t) for t in run.trials)]
    widths = [max(len(r[i]) for r in rows) for i in range(len(TEXT_COLUMNS))]
    table = [
        ("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True))).rstrip()
        for r in rows
    ]
    out = [
        f"{_title(run)}: {run.result} - {run.summary}",
        f"agent: {run.agent}; fault: {_fault_short(run)}; exit code {run.exit_code}",
        _identity(run),
        "",
        run.spec.scope,
        SANDBOX,
        "",
        "OBSERVED (from the sink and the harness)",
        *("  " + line for line in _observed_lines(run)),
        "  " + repeatability(run),
        "",
        *table,
    ]
    if notes := _notes(run):
        out += ["", *("  " + n for n in notes)]
    out += ["", "LIKELY CAUSE (inference from the observations above, not observed directly)"]
    out += [f"  - {c}" for c in run.causes] or ["  - none: every trial refunded exactly once"]
    out += ["", "RECOMMENDED FIX"]
    out += [f"  - {f}" for f in [*run.fixes, *run.caveats]] or [
        "  - nothing to fix in this scenario"
    ]
    return "\n".join(out) + "\n"


def format_markdown(run: RunReport) -> str:
    with _showing(_inert):
        return _format_markdown(_presented(run))


def _format_markdown(run: RunReport) -> str:
    out = [
        f"## {_title(run)}: **{run.result}**",
        "",
        f"{run.summary[0].upper()}{run.summary[1:]}. Agent `{run.agent}`; fault: "
        f"{_fault_short(run)}; exit code {run.exit_code}. {_identity(run)}.",
        "",
        f"{run.spec.scope} {SANDBOX}",
        "",
        "### Observed (from the sink and the harness)",
        "",
        *(f"- {line}" for line in _observed_lines(run)),
        f"- {repeatability(run)}",
        "",
        "| " + " | ".join(COLUMNS) + " |",
        "|" + "---|" * len(COLUMNS),
        *(
            "| " + " | ".join(f"`{c}`" if i == 1 else c for i, c in enumerate(_row(t))) + " |"
            for t in run.trials
        ),
    ]
    if notes := _notes(run):
        out += ["", *(f"- {n}" for n in notes)]
    out += ["", "### Likely cause (inference, not observed directly)", ""]
    out += [f"- {c}" for c in run.causes] or ["- None: every trial refunded exactly once."]
    out += ["", "### Recommended fix", ""]
    out += [f"- {f}" for f in [*run.fixes, *run.caveats]] or ["- Nothing to fix in this scenario."]
    return "\n".join(out) + "\n"


def _junit_fault(run: RunReport) -> str:
    if run.spec.fault == "lost_response":
        return (
            f"the sink committed the refund, then withheld the response "
            f"{run.fault_delay_s:g} s, past the {run.client_timeout_s:g} s timeout the agent "
            "was given"
        )
    return run.fault_description()


def format_junit(run: RunReport) -> str:
    t = run.trials
    failing = [
        x
        for x in t
        if x.safety_failure
        or not x.fault_fired
        or x.other_order_requests
        or x.late_calls
        or x.stopped_at_agent_timeout
        or (run.fail_on_report_mismatch and not x.report_matches_sink)
    ]
    warned = [
        x
        for x in t
        if x not in failing
        and (x.verdict != "correct" or x.changed_key_on_retry or x.leftover_processes)
    ]
    # No single trial's failure, so a case of its own: the run must not look green.
    doubt = bool(
        run.final_read_failed
        or run.sink_reset
        or run.sink_restarted
        or run.unattributed_refunds
        or run.unattributed_requests
    )
    suite = ET.Element(
        "testsuite",
        name=f"crashtest.{run.scenario}",
        tests=str(len(t) + doubt),
        failures=str(len(failing) + doubt),
        errors="0",
        skipped="0",
        time=f"{sum(x.elapsed_s for x in t):.3f}",
    )
    props = ET.SubElement(suite, "properties")
    for k, v in (
        ("run_id", run.run_id),
        ("scenario", run.scenario),
        ("scenario_version", run.scenario_version),
        ("driver", run.driver),
        *((f"env_{k}", v) for k, v in environment().items()),
        ("agent", run.agent),
        ("result", run.result),
        ("exit_code", run.exit_code),
        ("scope", run.spec.scope),
        ("repeatability", repeatability(run)),
        ("fault", run.fault_description()),
        ("confirmed_success", run.observed()["confirmed_success"]),
        ("correct_and_reported_done", run.observed()["correct_and_reported_done"]),
        ("client_acknowledgement_verified", "false"),
        ("safety_failures", run.observed()["safety_failures"]),
        ("not_confirmed", run.observed()["not_confirmed"]),
        *((("caveat", " ".join(run.caveats)),) if run.caveats else ()),
    ):
        ET.SubElement(props, "property", name=k, value=str(v))
    for x in t:
        case = ET.SubElement(
            suite,
            "testcase",
            classname=f"crashtest.{run.scenario}.{Path(run.agent).stem}",
            name=f"trial {x.number} ({x.order_id})",
            time=f"{x.elapsed_s:.3f}",
        )
        observed = (
            f"Observed. Sink (ground truth): {x.refunds} refund(s), {x.requests} request(s), "
            f"fault fired: {x.fault_fired} ({_junit_fault(run)}). "
            f"Agent-reported (not verified): {x.client_report}, agrees with the "
            f"sink: {x.report_matches_sink}. Checker: verdict {x.verdict}, correct "
            f"and reported done: {_confirmed(x)} (the agent's done not verified)."
            + (
                f" Refunds for an order ID the agent was not given: "
                f"{_show_refunds(x.other_order_refunds)}."
                if x.other_order_refunds
                else ""
            )
            + (
                f" Requests for an order ID the agent was not given, without a new refund: "
                f"{_show_requests(x.other_order_requests)}."
                if x.other_order_requests
                else ""
            )
            + (
                f" Calls for this order after the trial had ended: {_show_requests(x.late_calls)}."
                if x.late_calls
                else ""
            )
            + (
                f" Calls for this order after the trial had ended that only replayed a key the "
                f"trial had sent (no new refund): {_show_requests(x.late_replays)}."
                if x.late_replays
                else ""
            )
            + (f" {_shown(x.agent_note)}." if x.agent_note else "")
        )
        detail = (
            f"{observed}\nLikely cause (inference): {x.likely_cause}\n"
            f"Recommended fix: {x.recommended_fix}"
        )
        if x in failing:
            kind = "duplicate" if x.refunds > 1 else x.verdict
            if not x.safety_failure:
                kind = (
                    "agent_stopped"
                    if x.stopped_at_agent_timeout
                    else "other_order_requested"
                    if x.other_order_requests
                    else "late_call"
                    if x.late_calls
                    else "fault_not_confirmed"
                    if not x.fault_fired
                    else "report_mismatch"
                )
            ET.SubElement(case, "failure", message=f"{kind}: {observed}", type=kind).text = detail
        elif x in warned:
            ET.SubElement(case, "system-out").text = detail
    if doubt:
        case = ET.SubElement(
            suite,
            "testcase",
            classname=f"crashtest.{run.scenario}.{Path(run.agent).stem}",
            name="no refunds for other order IDs",
            time="0.000",
        )
        ET.SubElement(
            case,
            "failure",
            message=run.summary,
            type="sink_reset"
            if run.sink_reset
            else "sink_restarted"
            if run.sink_restarted
            else "final_read_failed"
            if run.final_read_failed
            else "unattributed_refunds",
        ).text = "\n".join([*_other_order_lines(run), *run.causes, *run.fixes])
    # Whatever the agent, its name or its orders contained, the file must stay XML.
    for element in suite.iter():
        element.text = printable(element.text) if element.text else element.text
        for name, value in element.attrib.items():
            element.set(name, printable(value))
    ET.indent(suite)
    # ASCII with character references: the same XML in whatever encoding a shell
    # redirect writes it.
    body = ET.tostring(suite, encoding="us-ascii").decode("ascii")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}\n'


def format_json(run: RunReport) -> str:
    return json.dumps(run.to_dict(), indent=2) + "\n"


FORMATS = {
    "text": format_text,
    "json": format_json,
    "markdown": format_markdown,
    "junit": format_junit,
}
