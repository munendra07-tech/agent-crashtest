"""Tester report 53: a gateway that stores the first result, in front of the refund tool."""

import pytest

from crashtest import refund_run as rr


@pytest.mark.parametrize(
    "fix",
    [rr.FIX_DEFINITE_ANSWER, rr.FIX_DEFINITE_ANSWER_RESTART, rr.FIX_LOOK_UP_FIRST],
)
def test_the_retry_advice_says_that_a_stored_result_needs_a_lookup(fix):
    assert (
        "If something in front of the tool stores and returns the first result, a retry "
        "with the same key cannot finish the work: only a lookup shows what happened."
    ) in fix


@pytest.mark.parametrize(
    "caveat",
    [
        rr.CAVEAT_NO_KEY_LOST_RESPONSE,
        rr.CAVEAT_NO_KEY_RESTART,
        rr.CAVEAT_NO_KEY_CUT,
        rr.CAVEAT_NO_KEY_MID_STREAM,
    ],
)
def test_a_pass_without_a_key_at_the_sink_allows_for_a_gateway(caveat):
    assert (
        "A gateway or proxy in front of the tool may have enforced a key; the harness "
        "cannot see that."
    ) in caveat
    # nothing here may claim that no key was used anywhere
    assert "did not rely on an idempotency key at the sink." in caveat
    assert "nothing enforced" not in caveat
