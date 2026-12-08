"""Report wording found wrong by the framework runs of 8 December 2026."""

from crashtest import refund_run as rr

MID = "refunds-cut-mid-stream"


def _trial(refunds: int, fired: bool, verdict: str, record=None) -> rr.Trial:
    return rr.Trial(
        1, "o", refunds, refunds, [None] * refunds, fired, "done", refunds == 1,
        verdict, True, 0, "", 0.1, fault_record=record,
    )  # fmt: skip


def _summarise(trial: rr.Trial) -> rr.RunReport:
    return rr.summarise(
        rr.RunReport(agent="x", trials=[trial], client_timeout_s=2, fault_delay_s=0,
                     amount_cents=2500, scenario=MID)
    )  # fmt: skip


def test_a_fail_without_the_fault_says_the_fault_did_not_fire():
    run = _summarise(_trial(2, False, "duplicate", {"notifications_forwarded": 0}))
    assert run.result == "FAIL"
    assert any("fault did not fire in trial(s) 1" in c for c in run.caveats)


def test_a_fail_with_the_fault_has_no_such_caveat():
    run = _summarise(_trial(2, True, "duplicate", {"notifications_forwarded": 1}))
    assert run.result == "FAIL"
    assert not any("did not fire" in c for c in run.caveats)


def test_a_mid_stream_duplicate_allows_for_an_uncancelled_cut_call():
    cause, _fix = rr.diagnose_mid_stream(
        _trial(2, True, "duplicate", {"notifications_forwarded": 1})
    )
    assert "nothing was refunded by the cut call" not in cause
    assert "kept its MCP session open" in cause
