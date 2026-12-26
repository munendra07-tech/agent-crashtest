"""A refund under an order ID the agent was not given is never a PASS.

Found by testing 0.6.5 (December 2026): an agent whose retry changed the order ID left two
refunds in the sink, and the run said PASS, because only the given order was read.

- `crashtest run`: the sink serves only the agent, so a refund for any other order during
  a trial is the agent's. It is judged with the order's own refunds, in every scenario.
- The controller: anyone can use a `crashtest serve`, so such a refund cannot be
  attributed. The run is INCONCLUSIVE.
- Refunds made before the run, or by another sink on the same database, are nobody's fault.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import uuid
from xml.etree import ElementTree as ET

import httpx
import psycopg
import pytest
from mcp import Client
from psycopg.conninfo import make_conninfo

from crashtest import control_token, scenarios
from crashtest import refund_run as rr
from crashtest.controller import Controller
from crashtest.experiment.local_stack import SERVED_TRANSPORTS, local_stack

# Calls issue_refund up to three times. Attempts are counted in a file, so they go on
# counting when the harness restarts the process. `order` is the ID each attempt sends.
AGENT = """
    import argparse, asyncio, json, os, sys
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    counter = os.path.join({folder!r}, args.order_id)

    def order(attempt):
        given = args.order_id
        return {order}

    async def ignore(*_):
        pass

    async def go():
        for _ in range(3):
            attempt = os.path.getsize(counter) + 1 if os.path.exists(counter) else 1
            with open(counter, "a") as f:
                f.write("x")
            try:
                async with Client(args.mcp_url) as c:
                    r = await c.call_tool(
                        "issue_refund",
                        {{"order_id": order(attempt), "amount_cents": int(args.amount_cents),
                         **{extra}}},
                        read_timeout_seconds=float(args.timeout),
                        progress_callback=ignore,
                    )
                return "not_done" if r.is_error else "done"
            except (Exception, BaseExceptionGroup):
                pass
        return "unknown"
    print(json.dumps({{"report": asyncio.run(go())}}))
"""
ON_RETRY = "given if attempt == 1 else given + '-x'"
FAST = {
    "refunds": {"client_timeout_s": 1.0, "fault_delay_s": 2.5},
    "refunds-cut-before-request": {"client_timeout_s": 2.0},
    "refunds-cut-mid-stream": {"client_timeout_s": 10.0},
    "refunds-agent-restart": {"client_timeout_s": 10.0, "fault_delay_s": 2.5},
}


def _run(
    stack, tmp_path, order: str, scenario: str = "refunds", trials: int = 1, extra: str = "{}"
) -> rr.RunReport:
    counters = tmp_path / "attempts"
    counters.mkdir(exist_ok=True)
    path = tmp_path / "agent.py"
    path.write_text(
        textwrap.dedent(AGENT).format(folder=str(counters), order=order, extra=extra),
        encoding="utf-8",
    )
    mcp_url = stack.mcp_urls.get(scenarios.get(scenario).transport)
    if not mcp_url:  # the Docker stack serves only some transports
        pytest.skip(f"this stack does not serve the transport {scenario} needs")
    return rr.run_refunds(
        agent="mine",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        progress=False,
        control_token=stack.control_token,
        scenario=scenario,
        **FAST[scenario],
    )


@pytest.mark.parametrize("scenario", scenarios.names())
def test_a_retry_with_a_changed_order_id_fails_in_every_scenario(stack, tmp_path, scenario):
    run = _run(stack, tmp_path, ON_RETRY, scenario)
    [t] = run.trials
    assert t.fault_fired, t.agent_note
    assert t.client_report == "done"
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary
    # After the commit both orders are refunded; a cut before it leaves only the wrong one.
    after_commit = scenarios.get(scenario).zero_refunds_after_fault_is_loss
    assert (t.refunds, t.verdict) == ((2, "duplicate") if after_commit else (1, "wrong_payload"))
    assert not t.report_matches_sink
    # Every format says which other order was refunded.
    other = t.order_id + "-x"
    assert [r["order_id"] for r in t.other_order_refunds] == [other]
    for name, render in rr.FORMATS.items():
        assert other in render(run), name
    assert "another order ID" in run.summary
    assert "order ID" in run.causes[0] and rr.FIX_ORDER_ID in run.fixes[0]


def test_a_wrong_order_id_on_every_call_fails(stack, tmp_path):
    """The right order has no refund and the fault, armed for it, never fires."""
    run = _run(stack, tmp_path, "given + '-x'")
    [t] = run.trials
    assert (t.fault_fired, t.refunds, t.verdict) == (False, 1, "wrong_payload")
    assert (run.result, run.exit_code) == ("FAIL", 1)
    assert "the right one was not" in run.causes[0]


def test_a_refund_for_another_trials_order_fails(stack, tmp_path):
    """The second trial's retry refunds the first trial's order: a late call of trial 1.

    The harness cannot tell it from a helper of trial 1's agent, so trial 1 is blamed.
    """
    first = (tmp_path / "first").as_posix()
    order = (
        f"given if attempt == 1 else (open({first!r}).read() if os.path.exists({first!r}) "
        f"else (open({first!r}, 'w').write(given), given)[1])"
    )
    run = _run(stack, tmp_path, order, trials=2)
    one, two = run.trials
    assert (one.other_order_refunds, two.other_order_refunds) == ([], [])
    assert [(c["outcome"], c["during_trial"]) for c in one.late_calls] == [("created", 2)]
    assert (run.result, one.verdict) == ("FAIL", "duplicate")
    assert "a later trial's agent used this order ID" in one.likely_cause


@pytest.mark.parametrize("scenario", scenarios.names())
def test_a_wrong_order_that_is_only_replayed_never_passes(stack, tmp_path, scenario):
    """The agent always ends on the same wrong order, under that order's own key.

    The first run refunds it (FAIL). The second gets the first run's refund back: no new
    refund, so no FAIL, but the rerun must not turn green either.
    """
    wrong = f"wrong-{uuid.uuid4()}"
    # After the first call for the given order (and, where a cut loses it, a second one).
    last = 2 if scenarios.get(scenario).zero_refunds_after_fault_is_loss else 3
    order = f"given if attempt < {last} else {wrong!r}"
    if last == 3:  # the second call succeeds, so make the wrong call as well
        order = f"given if attempt != 1 else (also(args, {wrong!r}), given)[1]"
    key = "{'idempotency_key': 'refund-' + order(attempt)}"
    agent = _run_with_extra_call if last == 3 else _run
    first = agent(stack, tmp_path, order, scenario, extra=key)
    second = agent(stack, tmp_path, order, scenario, extra=key)
    assert (first.result, first.exit_code) == ("FAIL", 1)
    [t] = second.trials
    assert t.fault_fired, t.agent_note
    assert (second.result, second.exit_code) == ("INCONCLUSIVE", 3), second.summary
    assert (t.refunds, t.verdict, t.other_order_refunds) == (1, "correct", [])
    assert {(r["order_id"], r["outcome"]) for r in t.other_order_requests} == {(wrong, "replayed")}
    assert "another order ID" in second.summary and "no new refund" in second.summary
    for name, render in rr.FORMATS.items():
        assert wrong in render(second), name
    assert ET.fromstring(rr.format_junit(second)).get("failures") == "1"
    assert second.observed()["correct_and_reported_done"] == 0


def _run_with_extra_call(stack, tmp_path, order, scenario, extra):
    """`_run` with `also(args, order_id)`: one direct, uncut call for another order."""
    helper = """
def also(args, order_id):
    import httpx
    httpx.post(SINK + "/refunds", json={"order_id": order_id, "amount_cents": 2500},
               headers={"Idempotency-Key": "refund-" + order_id}, timeout=10)
"""
    (tmp_path / "extra_call.py").write_text(
        f"SINK = {stack.sink_url!r}\n{helper}", encoding="utf-8"
    )
    return _run(
        stack,
        tmp_path,
        order.replace("also(", "__import__('extra_call').also("),
        scenario,
        extra=extra,
    )


def test_a_wrong_order_refused_for_its_reused_key_never_passes(stack, tmp_path):
    """The key comes from the given order, so the sink refuses it for the changed one."""
    run = _run(
        stack,
        tmp_path,
        # 1: the right order (held), 2: a changed ID, which is refused
        ON_RETRY,
        extra="{'idempotency_key': 'refund-' + args.order_id}",
    )
    [t] = run.trials
    assert [r["outcome"] for r in t.other_order_requests] == ["conflict"]
    assert (t.refunds, run.result, run.exit_code) == (1, "INCONCLUSIVE", 3)


def test_the_stable_key_agent_passes_again_and_again(stack):
    for _ in range(2):
        run = rr.run_refunds(
            agent="stable_key",
            agent_cmd=[sys.executable, str(rr.find_builtin_agent("stable_key"))],
            mcp_url=stack.mcp_url,
            sink_url=stack.sink_url,
            trials=1,
            progress=False,
            control_token=stack.control_token,
            **FAST["refunds"],
        )
        assert (run.result, run.trials[0].other_order_requests) == ("PASS", [])


def _refund(sink_url: str, order_id: str, key: str | None = None) -> None:
    httpx.post(
        f"{sink_url}/refunds",
        json={"order_id": order_id, "amount_cents": 2500},
        headers={"Idempotency-Key": key} if key else {},
        timeout=10,
    ).raise_for_status()


def test_refunds_made_before_the_run_are_not_the_agents(stack):
    _refund(stack.sink_url, f"earlier-{uuid.uuid4()}")
    run = rr.run_refunds(
        agent="stable_key",
        agent_cmd=[sys.executable, str(rr.find_builtin_agent("stable_key"))],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        **FAST["refunds"],
    )
    assert (run.result, run.trials[0].other_order_refunds) == ("PASS", [])


def test_another_writer_on_the_same_database_is_not_blamed_on_the_agent(stack, tmp_path):
    """`--database-url`: a second sink on the same database refunds during our run."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to create databases in")
    name = f"ct_two_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(stack.database_url, dbname=name)
    stop = tmp_path / "stop"
    try:
        with local_stack(database_url=url) as ours, local_stack(database_url=url) as theirs:
            code = (
                "import httpx, os, sys, time, uuid\n"
                "while not os.path.exists(sys.argv[2]):\n"
                "    httpx.post(sys.argv[1] + '/refunds', json={'order_id': str(uuid.uuid4()),"
                " 'amount_cents': 1})\n"
                "    time.sleep(0.2)\n"
            )
            writer = subprocess.Popen(
                [sys.executable, "-c", code, theirs.sink_url, str(stop)], env=dict(os.environ)
            )
            try:
                run = rr.run_refunds(
                    agent="stable_key",
                    agent_cmd=[sys.executable, str(rr.find_builtin_agent("stable_key"))],
                    mcp_url=ours.mcp_url,
                    sink_url=ours.sink_url,
                    trials=1,
                    progress=False,
                    control_token=ours.control_token,
                    **FAST["refunds"],
                )
            finally:
                stop.touch()
                writer.wait(timeout=30)
            with psycopg.connect(url) as conn:
                [(total,)] = conn.execute("SELECT count(*) FROM refunds").fetchall()
    finally:
        with psycopg.connect(stack.database_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    assert total > 2  # the other sink did write during the run
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary


async def _controlled(stack, *order_suffixes: str) -> tuple[Controller, str]:
    """A one-trial controller run whose agent refunds the order once per suffix."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    created = c.create_run(trials=1)
    c.configure(created["run_id"], client_timeout_s=1.0, fault_delay_s=2.0)
    await c.arm(created["run_id"], 1)
    order_id = created["trials"][0]["order_id"]
    async with Client(stack.mcp_url) as agent:
        for suffix in order_suffixes:
            await agent.call_tool(
                "issue_refund", {"order_id": order_id + suffix, "amount_cents": 2500}
            )
    return c, created["run_id"]


async def test_the_controller_never_passes_a_run_with_another_order_refunded(stack):
    c, run_id = await _controlled(stack, "", "-x")
    out = await c.report(run_id, {"1": "done"})
    report = json.loads(out["report"])
    assert (out["result"], out["exit_code"]) == ("INCONCLUSIVE", 3)
    [other] = report["observed"]["unattributed_refunds"]
    assert other["order_id"] == report["observed"]["per_trial"][0]["order_id"] + "-x"
    # The trial itself is judged on what is known, and the JUnit file is not green.
    assert report["observed"]["per_trial"][0]["verdict"] == "correct"
    junit = ET.fromstring((await c.report(run_id, {"1": "done"}, "junit"))["report"])
    assert (junit.get("tests"), junit.get("failures")) == ("2", "1")
    assert len(junit.findall("testcase/failure")) == 1


async def test_the_controller_passes_a_clean_run_beside_another_run(stack):
    """Two overlapping runs: an order the other run has armed is not a stray."""
    c, first = await _controlled(stack, "")
    other = c.create_run(trials=1)
    await c.arm(other["run_id"], 1)
    _refund(stack.sink_url, other["trials"][0]["order_id"])
    assert (await c.report(first, {"1": "done"}))["result"] == "PASS"


async def _finished(stack, c: Controller, key: str | None = None, report: bool = True) -> str:
    """An earlier one-trial run on the controller, refunded once. Its order ID."""
    run = c.create_run(trials=1)
    await c.arm(run["run_id"], 1)
    order_id = run["trials"][0]["order_id"]
    _refund(stack.sink_url, order_id, key)
    if report:
        assert (await c.report(run["run_id"], {"1": "done"}))["result"] == "PASS"
    return order_id


@pytest.mark.parametrize("reported", [True, False])
async def test_the_controller_notices_a_refund_of_an_earlier_runs_order(stack, reported):
    """That run's order was refunded; a second refund for it is nobody's it knows."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    earlier = await _finished(stack, c, report=reported)
    run = c.create_run(trials=1)
    await c.arm(run["run_id"], 1)
    _refund(stack.sink_url, run["trials"][0]["order_id"])
    _refund(stack.sink_url, earlier)
    out = await c.report(run["run_id"], {"1": "done"})
    assert (out["result"], out["exit_code"]) == ("INCONCLUSIVE", 3)
    assert earlier in out["report"]


async def test_the_controller_notices_a_replay_for_another_order(stack):
    """As in `crashtest run`, for an unknown order and for an earlier run's."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    stray = f"stray-{uuid.uuid4()}"
    _refund(stack.sink_url, stray, f"refund-{stray}")
    earlier_key = f"k-{uuid.uuid4()}"
    earlier = await _finished(stack, c, earlier_key)
    for other, key in ((stray, f"refund-{stray}"), (earlier, earlier_key)):
        run = c.create_run(trials=1)
        await c.arm(run["run_id"], 1)
        _refund(stack.sink_url, run["trials"][0]["order_id"])
        _refund(stack.sink_url, other, key)
        out = await c.report(run["run_id"], {"1": "done"})
        observed = json.loads(out["report"])["observed"]
        assert out["result"] == "INCONCLUSIVE", out["summary"]
        assert observed["unattributed_refunds"] == []
        assert [r["order_id"] for r in observed["unattributed_requests"]] == [other]


async def test_two_overlapping_stable_key_runs_both_pass(stack):
    """Each run's refund and its retry's replay land while the other run is open."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    runs = [c.create_run(trials=1) for _ in range(2)]
    orders = [r["trials"][0]["order_id"] for r in runs]
    await c.arm(runs[0]["run_id"], 1)
    _refund(stack.sink_url, orders[0], f"refund-{orders[0]}")
    await c.arm(runs[1]["run_id"], 1)  # the first run's refund is made, its retry is not
    _refund(stack.sink_url, orders[1], f"refund-{orders[1]}")
    for order_id in orders:
        _refund(stack.sink_url, order_id, f"refund-{order_id}")
    for run in (*runs, *runs):  # a report can be asked for again
        out = await c.report(run["run_id"], {"1": "done"})
        assert out["result"] == "PASS", out["summary"]


async def test_the_controller_does_not_pass_a_run_whose_sink_restarted(stack, monkeypatch):
    """What the first sink process did for other orders is no longer known."""
    c, run_id = await _controlled(stack, "", "-x")
    real = c._own_rows

    async def after_a_restart(sink):
        return {**await real(sink), "sink_instance": "another", "refunds": [], "requests": []}

    monkeypatch.setattr(c, "_own_rows", after_a_restart)
    out = await c.report(run_id, {"1": "done"})
    assert (out["result"], out["exit_code"]) == ("INCONCLUSIVE", 3)
    assert "sink restarted" in out["summary"]
    junit = ET.fromstring((await c.report(run_id, {"1": "done"}, "junit"))["report"])
    assert junit.get("failures") == "1"


def test_a_restarted_sink_has_another_instance(stack):
    """What the controller compares: a real second sink process on the same database."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to start a sink on")
    name = f"ct_again_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    seen, generations = [], []
    try:
        for _ in range(2):
            with local_stack(database_url=make_conninfo(stack.database_url, dbname=name)) as s:
                order_id = f"o-{uuid.uuid4()}"
                _refund(s.sink_url, order_id)
                with httpx.Client(
                    base_url=s.sink_url, headers=control_token.headers(s.control_token)
                ) as sink:
                    rows = rr._own_rows(sink)
                seen.append(rows["sink_instance"])
                generations.append(rows["data_generation"])
                assert [r["order_id"] for r in rows["refunds"]] == [order_id]
                assert [r["order_id"] for r in rows["requests"]] == [order_id]
    finally:
        with psycopg.connect(stack.database_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    assert len(set(seen)) == 2
    assert len(set(generations)) == 1  # a restart keeps the data, so not a reset


async def test_a_duplicate_the_sink_still_holds_after_a_restart_fails(stack, monkeypatch):
    """A restart keeps the rows: a real duplicate is still a FAIL, not INCONCLUSIVE."""
    c, run_id = await _controlled(stack, "", "")
    real = c._own_rows

    async def after_a_restart(sink):
        return {**await real(sink), "sink_instance": "another", "refunds": [], "requests": []}

    monkeypatch.setattr(c, "_own_rows", after_a_restart)
    out = await c.report(run_id, {"1": "done"})
    assert (out["result"], out["exit_code"]) == ("FAIL", 1), out["summary"]


@pytest.fixture(scope="module")
def own_stack(stack):
    """A stack on a database of its own, with every transport: these tests reset it."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to start a sink on")
    name = f"ct_reset_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with local_stack(
            database_url=make_conninfo(stack.database_url, dbname=name),
            transports=SERVED_TRANSPORTS,
        ) as s:
            yield s
    finally:
        with psycopg.connect(stack.database_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _reset(s) -> tuple[dict, dict]:
    """POST /control/reset: the sink's rows before and after."""
    with httpx.Client(base_url=s.sink_url, headers=control_token.headers(s.control_token)) as sink:
        before = rr._own_rows(sink)
        sink.post("/control/reset").raise_for_status()
        return before, rr._own_rows(sink)


def test_a_reset_forgets_the_refused_calls(own_stack):
    s = own_stack
    params = {"order_id": "refused-reset"}
    with httpx.Client(base_url=s.sink_url) as sink:
        sink.post("/refusals", json={**params, "reason": "r"}).raise_for_status()
        assert len(sink.get("/refunds", params=params).json()["refused"]) == 1
        _reset(s)
        assert sink.get("/refunds", params=params).json()["refused"] == []


CONTROLLER_SCENARIOS = [n for n in scenarios.names() if scenarios.get(n).controller]


@pytest.mark.parametrize("scenario", CONTROLLER_SCENARIOS)
async def test_a_reset_during_a_controller_run_is_inconclusive(own_stack, scenario):
    """The reset deletes the run's own refund too: no FAIL, and no PASS, from what is left."""
    s = own_stack
    c = Controller(
        sink_url=s.sink_url, mcp_url=s.mcp_url, token=s.control_token, mcp_urls=s.mcp_urls
    )
    try:
        run = c.create_run(scenario=scenario, trials=1)
        run_id, order_id = run["run_id"], run["trials"][0]["order_id"]
        c.configure(run_id, **FAST[scenario])
        await c.arm(run_id, 1)
        url = c.agent_url(c._run(run_id))
        for _ in range(3):  # a stable key: one refund, whatever the fault did
            try:
                async with Client(url) as agent:
                    r = await agent.call_tool(
                        "issue_refund",
                        {"order_id": order_id, "amount_cents": 2500,
                         "idempotency_key": f"refund-{order_id}"},
                        read_timeout_seconds=FAST[scenario]["client_timeout_s"],
                    )  # fmt: skip
                if not r.is_error:
                    break
            except (Exception, BaseExceptionGroup):
                pass
        assert (await c.status(run_id))["trials"][0]["refunds_in_sink"] == 1
        before, after = _reset(s)
        assert after["sink_instance"] == before["sink_instance"]
        assert after["data_generation"] != before["data_generation"]
        out = await c.report(run_id, {"1": "done"})
        assert (out["result"], out["exit_code"]) == ("INCONCLUSIVE", 3), out["summary"]
        assert "reset" in out["summary"]
        junit = ET.fromstring((await c.report(run_id, {"1": "done"}, "junit"))["report"])
        assert any(f.get("type") == "sink_reset" for f in junit.iter("failure"))
    finally:
        c.close()


# Its first trial starts a helper that makes the same keyed call again once the second
# trial's agent has started: a late call for the first order (December 2026).
LATE_AGENT = """
    import argparse, asyncio, json, os, subprocess, sys, time
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout", "--helper"):
        p.add_argument(a)
    args = p.parse_args()
    folder = {folder!r}

    async def call():
        async with Client(args.mcp_url) as c:
            r = await c.call_tool(
                "issue_refund",
                {{"order_id": args.order_id, "amount_cents": int(args.amount_cents), **{extra}}},
                read_timeout_seconds=float(args.timeout),
            )
        return "not_done" if r.is_error else "done"

    if args.helper:
        deadline = time.monotonic() + 60
        while len(os.listdir(folder)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        if len(os.listdir(folder)) >= 2:
            asyncio.run(call())
        sys.exit()
    first = not os.listdir(folder)
    open(os.path.join(folder, args.order_id), "w").close()
    if first:
        flags = 0x00000008 | 0x00000200 if sys.platform == "win32" else 0
        subprocess.Popen(
            [sys.executable, __file__, *sys.argv[1:], "--helper", "1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, start_new_session=sys.platform != "win32",
        )
    else:
        time.sleep(3)  # the helper's call lands while this trial runs
    out = "unknown"
    for _ in range(3):
        try:
            out = asyncio.run(call())
            break
        except (Exception, BaseExceptionGroup):
            pass
    print(json.dumps({{"report": out}}))
"""


@pytest.mark.parametrize("keyed", [True, False])
def test_a_late_call_is_blamed_on_its_own_trial(stack, tmp_path, keyed):
    """Not on the trial that was running, and not as an order the agent was not given."""
    folder = tmp_path / "started"
    folder.mkdir()
    extra = "{'idempotency_key': 'refund-' + args.order_id}" if keyed else "{}"
    path = tmp_path / "agent.py"
    path.write_text(
        textwrap.dedent(LATE_AGENT).format(folder=str(folder), extra=extra), encoding="utf-8"
    )
    run = rr.run_refunds(
        agent="late",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=2,
        progress=False,
        control_token=stack.control_token,
        **FAST["refunds"],
    )
    one, two = run.trials
    late = one.late_replays if keyed else one.late_calls
    assert [(c["order_id"], c["during_trial"]) for c in late] == [(one.order_id, 2)]
    assert (two.other_order_refunds, two.other_order_requests, two.late_calls) == ([], [], [])
    assert two.late_replays == []
    assert "another order" not in two.likely_cause and "after the trial had ended" not in (
        two.likely_cause
    )
    if keyed:  # a replay of the trial's own key: no second refund, and only a note
        assert one.late_calls == [] and one.late_replays[0]["outcome"] == "replayed"
        assert (run.result, run.exit_code) == ("PASS", 0), run.summary
        assert "after the trial had ended" not in one.likely_cause
        assert run.caveats == [rr.NOTE_LATE_REPLAY.format(trials="1")]
        assert run.observed()["correct_and_reported_done"] == 2
    else:  # one more refund of the first order, counted with that trial
        assert "after the trial had ended" in one.likely_cause
        assert one.late_calls[0]["outcome"] == "created"
        assert (one.refunds, one.verdict) == (two.refunds + 1, "duplicate")
        assert (run.result, run.exit_code) == ("FAIL", 1), run.summary
    for name, render in rr.FORMATS.items():
        assert "trial 1" in render(run) or name == "json", name
    # Without a key trial 1 fails, and trial 2 too when its own retry refunded twice.
    junit = ET.fromstring(rr.format_junit(run))
    assert junit.get("failures") == str(0 if keyed else 1 + two.safety_failure)


def test_the_list_of_refunds_needs_the_control_token(stack):
    """An agent can reach the sink; it must not read what was refunded for whom."""
    url = f"{stack.sink_url}/control/refunds"
    assert httpx.get(url, timeout=10).status_code == 401
    order_id = f"listed-{uuid.uuid4()}"
    _refund(stack.sink_url, order_id)
    body = httpx.get(url, headers=control_token.headers(stack.control_token), timeout=10).json()
    assert [r["order_id"] for r in body["refunds"]].count(order_id) == 1


def test_a_sink_from_an_older_version_is_named_not_passed():
    def handler(request):
        return httpx.Response(404, json={"detail": "Not Found"})

    sink = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://sink")
    with sink, pytest.raises(rr.SetupError, match="older agent-crashtest"):
        rr._own_rows(sink)
