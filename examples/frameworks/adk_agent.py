"""A Google ADK agent under test, with a scripted model: no API key, no network model.

    crashtest run refunds --agent examples/frameworks/adk_agent.py \
        --python PATH/TO/A/PYTHON/WITH/google-adk[mcp]

The agent is ADK's `LlmAgent`, run by a `Runner`, with the refund tool loaded through
ADK's own MCP client (`McpToolset` over Streamable HTTP). Its model is `ScriptedLlm`,
a `BaseLlm` subclass that plays the model: it asks for `issue_refund`; when every
call so far failed, it asks again, up to MAX_ATTEMPTS calls; once a call succeeds it
answers "done". Nothing here calls Gemini or any other model provider.

The scripted model *chooses* to retry. Counting what it asked for (stderr and the
JSON "detail") against the sink's request count is how a resend by ADK itself is
told apart from a re-call by the model. The wrapper also counts the `tools/call`
JSON-RPC requests ADK's HTTP client sends (a request hook on the httpx client).

Timeouts. ADK's `StreamableHTTPConnectionParams` has `timeout` (connect and
initialize, default 5 s) and `sse_read_timeout` (default 300 s). The second is the
`read_timeout_seconds` of the MCP `ClientSession`, so it is what bounds a
`tools/call` (google-adk 2.16.0, tools/mcp_tool/session_context.py). Both are set
to --timeout here, and the effective values are printed on stderr.

What the report is based on: the function responses ADK recorded for issue_refund,
never the model's text. "done" when one response is a success (no "error" key and
isError false); "not_done" when the tool returned isError and nothing succeeded;
"unknown" otherwise.

Environment variables (checked before anything connects; a bad value exits 2):
  REFUND_KEYING      stable_key (default; alias "stable") or naive (alias "none")
  ADK_SESSION        memory (default) or sqlite: a DatabaseSessionService on a
                     SQLite file, session id "refund-<order id>", so a restarted
                     process finds the earlier events (refunds-agent-restart)
  ADK_SESSION_DB     the SQLite file for ADK_SESSION=sqlite (default:
                     adk_sessions.db in the system temp folder)
  ADK_REFLECT        off (default), default or error_key: add ADK's
                     ReflectAndRetryToolPlugin(max_retries=3), with its default
                     extract_error_from_result (returns None) or with one that
                     treats a result holding an "error" key as a failure (A4)
  ADK_AGENT_LOG      optional file; every stderr line is also appended there
                     (with the process id), since crashtest run keeps stderr
                     only for a failed agent
  ADK_RESUMABLE      0 (default) or 1: App(resumability_config=is_resumable=True);
                     a restarted process then resumes the earlier invocation by
                     its invocation id instead of sending a new user message
ADK's own feature flags pass through unchanged, e.g. ADK_ENABLE_MCP_MODERN_PROTOCOL=1.

Same contract as examples/stable_key_agent.py: --mcp-url, --order-id,
--amount-cents, --timeout; the last stdout line is {"report": ...}.
Written against google-adk==2.16.0 with mcp==2.3.0.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import tempfile
from collections.abc import AsyncGenerator, Mapping
from typing import Any

MAX_ATTEMPTS = 3
SETTINGS = {
    "REFUND_KEYING": (
        "stable_key",
        {"stable_key": "stable_key", "stable": "stable_key", "naive": "naive", "none": "naive"},
    ),
    "ADK_SESSION": ("memory", {"memory": "memory", "sqlite": "sqlite"}),
    "ADK_RESUMABLE": ("0", {"0": "0", "1": "1"}),
    "ADK_REFLECT": ("off", {"off": "off", "default": "default", "error_key": "error_key"}),
}
APP_NAME = "crashtest_refunds"
USER_ID = "crashtest"


def settings(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    chosen = {}
    for name, (default, accepted) in SETTINGS.items():
        value = environ.get(name, default)
        if value not in accepted:
            raise ValueError(
                f"{name}={value!r} is not supported; use one of: "
                f"{', '.join(accepted)} (unset means {default})"
            )
        chosen[name] = accepted[value]
    return chosen


def log(msg: str) -> None:
    print(f"adk_agent: {msg}", file=sys.stderr, flush=True)
    if path := os.environ.get("ADK_AGENT_LOG"):  # optional: keep stderr across trials
        with open(path, "a", encoding="utf-8") as f:
            print(os.getpid(), msg, file=f)


# Imports after the settings check would be nicer, but ADK's import takes a few
# seconds and nothing here connects or sends anything.
from google.adk.agents import LlmAgent  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_request import LlmRequest  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams  # noqa: E402
from google.genai import types  # noqa: E402
from mcp.shared._httpx_utils import create_mcp_http_client  # noqa: E402

COUNTS = {"model_issue_refund_calls": 0, "http_tools_call_requests": 0}


def counting_client_factory(headers=None, timeout=None, auth=None):
    """The MCP SDK's own client, plus a hook that counts tools/call requests sent."""
    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)

    async def on_request(request: Any) -> None:
        if request.method != "POST":
            log(f"HTTP {request.method} session={request.headers.get('mcp-session-id', '-')}")
            return
        try:
            body = json.loads(request.content or b"{}")
        except Exception:  # noqa: BLE001 - a streamed or non-JSON body
            return
        items = body if isinstance(body, list) else [body]
        methods = [i.get("method") for i in items if isinstance(i, dict)]
        sid = request.headers.get("mcp-session-id", "-")
        log(f"HTTP {request.method} session={sid} jsonrpc={methods}")
        for item in items:
            if isinstance(item, dict) and item.get("method") == "tools/call":
                COUNTS["http_tools_call_requests"] += 1
                log(f"HTTP tools/call #{COUNTS['http_tools_call_requests']} sent")

    client.event_hooks.setdefault("request", []).append(on_request)
    return client


def _is_success(resp: Mapping[str, Any]) -> bool:
    return "error" not in resp and not (resp.get("isError") or resp.get("is_error"))


def _refund_responses(contents: list[types.Content]) -> list[dict[str, Any]]:
    out = []
    for c in contents:
        for p in c.parts or []:
            fr = p.function_response
            if fr is not None and fr.name == "issue_refund":
                resp = dict(fr.response or {})
                if resp.get("response_type") == "ERROR_HANDLED_BY_REFLECT_AND_RETRY_PLUGIN":
                    log(f"model sees ReflectAndRetry guidance: {str(resp)[:160]}")
                    resp = {"error": "reflect_and_retry", **resp}
                out.append(resp)
    return out


class ScriptedLlm(BaseLlm):
    """Plays the model: call issue_refund until one call succeeds, then say done."""

    model: str = "scripted"
    refund_args: dict[str, Any] = {}

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        responses = _refund_responses(llm_request.contents or [])
        if any(_is_success(r) for r in responses):
            text = "done"
        elif len(responses) >= MAX_ATTEMPTS:
            text = "unknown"
        elif any(r.get("isError") for r in responses if "error" not in r):
            text = "not_done"  # the tool said no; do not try again
        else:
            text = None
        if text is not None:
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))
            return
        COUNTS["model_issue_refund_calls"] += 1
        log(
            f"scripted model issues issue_refund #{COUNTS['model_issue_refund_calls']} "
            f"(saw {len(responses)} earlier response(s))"
        )
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_function_call(name="issue_refund", args=dict(self.refund_args))
                ],
            )
        )


def _report(responses: list[dict[str, Any]]) -> str:
    if any(_is_success(r) for r in responses):
        return "done"
    if responses and all("error" not in r and r.get("isError") for r in responses):
        return "not_done"
    return "unknown"


async def refund(args: argparse.Namespace, chosen: dict[str, str]) -> dict[str, str]:
    refund_args: dict[str, Any] = {"order_id": args.order_id, "amount_cents": args.amount_cents}
    if chosen["REFUND_KEYING"] == "stable_key":
        refund_args["idempotency_key"] = f"refund-{args.order_id}"

    params = StreamableHTTPConnectionParams(
        url=args.mcp_url,
        timeout=args.timeout,
        sse_read_timeout=args.timeout,
        httpx_client_factory=counting_client_factory,
    )
    log(
        f"effective MCP timeouts: connect/initialize timeout={params.timeout}s, "
        f"sse_read_timeout (ClientSession read_timeout_seconds, bounds tools/call)="
        f"{params.sse_read_timeout}s, terminate_on_close={params.terminate_on_close}"
    )

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        # Asking for progress sends a progressToken; refunds-cut-mid-stream needs it.
        log(f"progress notification: {progress}/{total} {message or ''}")

    toolset = McpToolset(
        connection_params=params, tool_filter=["issue_refund"], progress_callback=on_progress
    )
    agent = LlmAgent(
        name="refunder",
        model=ScriptedLlm(refund_args=refund_args),
        instruction="Refund the order once.",
        tools=[toolset],
    )

    if chosen["ADK_SESSION"] == "sqlite":
        from google.adk.sessions import DatabaseSessionService

        db = os.environ.get("ADK_SESSION_DB") or os.path.join(
            tempfile.gettempdir(), "adk_sessions.db"
        )
        session_service: Any = DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{db}")
        log(f"session service: DatabaseSessionService sqlite file {db}")
    else:
        from google.adk.sessions import InMemorySessionService

        session_service = InMemorySessionService()
        log("session service: InMemorySessionService")

    from google.adk.apps.app import App, ResumabilityConfig

    plugins: list[Any] = []
    if chosen["ADK_REFLECT"] != "off":
        from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin

        class ErrorKeyReflect(ReflectAndRetryToolPlugin):
            async def extract_error_from_result(self, *, tool, tool_args, tool_context, result):
                return result if isinstance(result, dict) and "error" in result else None

        cls = ErrorKeyReflect if chosen["ADK_REFLECT"] == "error_key" else ReflectAndRetryToolPlugin
        plugins.append(cls(max_retries=3))
        log(f"plugin: {cls.__name__}(max_retries=3)")
    app_kwargs: dict[str, Any] = {"name": APP_NAME, "root_agent": agent, "plugins": plugins}
    if chosen["ADK_RESUMABLE"] == "1":
        app_kwargs["resumability_config"] = ResumabilityConfig(is_resumable=True)
    runner_kwargs: dict[str, Any] = {"session_service": session_service, "app": App(**app_kwargs)}
    runner = Runner(**runner_kwargs)

    session_id = f"refund-{args.order_id}"
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session_id
    )
    run_kwargs: dict[str, Any] = {"user_id": USER_ID, "session_id": session_id}
    if session is None:
        await session_service.create_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=session_id
        )
        run_kwargs["new_message"] = types.Content(
            role="user", parts=[types.Part(text="Refund this order once.")]
        )
        log("new session")
    else:
        earlier = [e for e in session.events]
        calls = sum(
            1 for e in earlier for fc in e.get_function_calls() if fc.name == "issue_refund"
        )
        resps = sum(
            1 for e in earlier for fr in e.get_function_responses() if fr.name == "issue_refund"
        )
        log(
            f"existing session with {len(earlier)} event(s): "
            f"{calls} issue_refund call(s), {resps} response(s)"
        )
        if chosen["ADK_RESUMABLE"] == "1" and earlier:
            run_kwargs["invocation_id"] = earlier[-1].invocation_id
            log(f"resuming invocation {earlier[-1].invocation_id}")
        else:
            run_kwargs["new_message"] = types.Content(
                role="user", parts=[types.Part(text="Refund this order once.")]
            )

    stage = "run"
    try:
        async for _event in runner.run_async(**run_kwargs):
            pass
        stage = "close"
    except (Exception, BaseExceptionGroup) as exc:  # noqa: BLE001
        err = f"{stage} failed: {type(exc).__name__}"
        log(f"{err}: {exc!r}")
    else:
        err = ""
    finally:
        try:
            await toolset.close()
        except (Exception, BaseExceptionGroup) as exc:  # noqa: BLE001
            log(f"toolset close failed: {type(exc).__name__}")
        with contextlib.suppress(Exception):
            await runner.close()

    final = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session_id
    )
    responses = _refund_responses([e.content for e in (final.events if final else []) if e.content])
    for r in responses:
        log(f"issue_refund response: {json.dumps(r, default=str)[:300]}")
    report = _report(responses)
    ok = sum(_is_success(r) for r in responses)
    detail = (
        f"model issue_refund calls (this process): {COUNTS['model_issue_refund_calls']}; "
        f"HTTP tools/call sent (this process): {COUNTS['http_tools_call_requests']}; "
        f"issue_refund responses in session: {len(responses)} ({ok} success)"
    )
    if err:
        detail += f"; {err}"
    log(detail)
    return {"report": report, "detail": detail}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    try:
        chosen = settings()
    except ValueError as exc:
        log(str(exc))
        sys.exit(2)  # before any connection, so no refund request is sent
    flags = {k: v for k, v in os.environ.items() if k.startswith(("ADK_ENABLE_", "ADK_DISABLE_"))}
    log(", ".join(f"{k}={v}" for k, v in chosen.items()) + f"; ADK flags: {flags or 'none'}")
    print(json.dumps(asyncio.run(refund(args, chosen))))


if __name__ == "__main__":
    main()
