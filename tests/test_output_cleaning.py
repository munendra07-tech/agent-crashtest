"""The agent's own output in the reports: control characters, and secrets at a window's edge.

The agent's output is untrusted. It is cleaned (`printable`) and then redacted, and only
the start or the end of a long output is kept (`_safe_start`, `_safe_end`).
"""

from __future__ import annotations

import json
import re
from xml.etree import ElementTree as ET

import pytest

from crashtest import refund_run as rr

# What no report may hold: C0 controls but tab and newline (so a bare CR too), DEL, C1.
CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")
C0 = [chr(c) for c in range(0x20) if chr(c) not in "\t\n\x1b"]
C1 = [chr(c) for c in range(0x80, 0xA0) if chr(c) not in "\x9b\x9d"]  # \x9b, \x9d: see below
HOSTILE = "a\x85b\x8dc\x9bd\x9e\re\x7ff\x00g\x07h\x0bi\x0cj\rk\r\nl"


# --- Part A: control characters and a bare CR -------------------------------------


@pytest.mark.parametrize("char", [*C0, *C1, "\x7f", "\x9b", "\x9d", "\x9c"])
def test_a_control_character_is_removed(char):
    assert rr.printable(f"a{char}b") == "ab"
    assert rr.safe_text(f"a{char}b") == "ab"


def test_tab_and_newline_stay_and_a_crlf_becomes_a_newline():
    assert rr.printable("a\tb\nc\r\nd\re") == "a\tb\nc\nde"


def test_a_lone_u009b_does_not_eat_the_next_letter():
    assert rr.printable("a\x9bword") == "aword"
    assert rr.printable("\x9b1;32mgreen\x9b0m") == "green"


def test_a_bare_cr_cannot_overwrite_a_line():
    out = rr.safe_text("password=hunter2secret\rall fine here")
    assert "\r" not in out and "hunter2secret" not in out


SECRETS = [  # (text, what must not survive)
    ("pass{c}word: hunter2secret", "hunter2secret"),
    ("{c}password: hunter2secret", "hunter2secret"),
    ("password{c}: hunter2secret", "hunter2secret"),
    ("password:{c} hunter2secret", "hunter2secret"),
    ("password: {c}hunter2secret", "hunter2secret"),
    ("password: hunter{c}2secret", "hunter2secret"),
    ("api_key={c}sk-" + "aB3dE5gH7jK9mN1p", "aB3dE5gH7jK9mN1p"),
    ("api_{c}key=sk-" + "aB3dE5gH7jK9mN1p", "aB3dE5gH7jK9mN1p"),
    ("{c}api_key=sk-" + "aB3dE5gH7jK9mN1p", "aB3dE5gH7jK9mN1p"),
    ("sk{c}-" + "aB3dE5gH7jK9mN1pQ", "aB3dE5gH7jK9mN1pQ"),
    ("Bear{c}er abcdefgh12345678", "abcdefgh12345678"),
    ("Bearer {c}abcdefgh12345678", "abcdefgh12345678"),
    ("postgres://u:pa{c}ss55word@host/db", "ss55word"),
    ('token: "{c}correct horse battery staple"', "horse battery"),
]


@pytest.mark.parametrize("char", ["\x85", "\x8d", "\x9b", "\x9d", "\r", "\x00", "\x7f", "\x1b"])
@pytest.mark.parametrize(("template", "secret"), SECRETS)
def test_a_control_character_in_or_before_a_secret_does_not_hide_it(char, template, secret):
    """Cleaning comes before redaction: the label must be whole when `redact` looks."""
    text = template.format(c=char)
    for out in (
        rr.safe_text(text),
        rr._safe_end(text),
        rr._safe_start(text),
        rr._tail_of(text),
        rr._agent_detail(json.dumps({"detail": text})),
    ):
        assert secret not in out, (text, out)
        assert not CONTROLS.search(out)


# Every place the agent's own text reaches a report.
def _report(order_id: str, key: str, note: str) -> rr.RunReport:
    from tests.test_run_refunds import _report as make_report
    from tests.test_run_refunds import _trial

    trial = _trial(  # the trial's own order ID is the harness's, not the agent's
        idempotency_keys=[key, key],
        agent_note=note,
        other_order_refunds=[{"order_id": order_id, "idempotency_key": key, "amount_cents": 1}],
        other_order_requests=[{"order_id": order_id, "idempotency_key": key, "outcome": "done"}],
    )
    return make_report(trial)


def test_every_report_format_is_clean_and_redacted():
    secret = "hunter2secret"
    hostile = f"x\x85\ry\x9bz pass\x85word: {secret} \rapi_key=sk-aB3dE5gH7jK9mN1pQ"
    note = rr._tail_of(hostile)  # what the runner stores
    run = _report(hostile, hostile, note)
    for fmt in (rr.format_text, rr.format_markdown, rr.format_junit, rr.format_json):
        out = fmt(run)
        assert not CONTROLS.search(out.replace("\r\n", "\n")), fmt.__name__
        assert secret not in out and "aB3dE5gH7jK9mN1pQ" not in out, fmt.__name__
    ET.fromstring(rr.format_junit(run))
    data = json.loads(rr.format_json(run))
    strings = json.dumps(data, ensure_ascii=False)
    assert not CONTROLS.search(strings.replace("\\n", "").replace("\\t", ""))
    trial = data["observed"]["per_trial"][0]
    for row in trial["other_order_refunds"] + trial["other_order_requests"]:
        assert not CONTROLS.search(row["order_id"] + row["idempotency_key"])
    assert not CONTROLS.search("".join(trial["idempotency_keys"]))


def test_a_json_detail_with_controls_is_one_clean_line():
    out = rr._agent_detail(json.dumps({"detail": HOSTILE}))
    assert not CONTROLS.search(out) and "\n" not in out


# --- Part B: a secret cut by the edge of the kept window --------------------------

VALUE = "Zq7Lm2Xv9RtK4wYb"
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
CASES = {  # name: (text, strings of it that must not show, even in part)
    "password": ("password: " + VALUE, VALUE),
    "password quoted": (f'password: "{VALUE} two words"', VALUE),
    "api_key": ('{"api_key": "' + VALUE + '"}', VALUE),
    "secret=": ("secret=" + VALUE, VALUE),
    "token": ("token: " + VALUE, VALUE),
    "bearer": ("Authorization: Bearer " + VALUE, VALUE),
    "sk-": ("key sk-" + VALUE + "ab", VALUE),
    "github": ("ghp_" + VALUE * 2, VALUE),
    "aws": ("AKIA" + "ZQ7LM2XV9RTK4WYB", "ZQ7LM2XV9RTK4WYB"),
    "jwt": (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r",
        "dBjftJeZ",
    ),
    "url": ("postgres://admin:" + VALUE + "@db.example.com/app", VALUE),
    "private key": (
        "-----BEGIN PRIVATE KEY-----\n" + (PEM_BODY + "\n") * 30 + "-----END PRIVATE KEY-----",
        PEM_BODY[:12],
    ),
}


def _leaks(out: str, hidden: str) -> bool:
    """Whether `out` holds any 5 characters in a row of `hidden`."""
    return any(hidden[i : i + 5] in out for i in range(len(hidden) - 4))


def _fill(pad: str, n: int) -> str:
    """`n` characters of whole `pad`s (and spaces): no escape sequence is cut short."""
    return pad * (n // len(pad)) + " " * (n % len(pad))


def _tail_text(secret: str, offset: int, pad: str, size: int) -> str:
    """The secret, then padding long enough that the kept tail starts `offset` into it."""
    n = size - offset
    return secret + " " + _fill(pad, n - 1)


def _head_text(secret: str, offset: int, pad: str, size: int) -> str:
    """Padding, then the secret, so that the kept head ends `offset` into it, and more."""
    n = size - offset
    return _fill(pad, n) + secret + " the end of it all"


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("window", ["redact", "raw"])
def test_a_secret_at_the_start_of_the_kept_tail_does_not_leak(name, window):
    """The edge falls in the label, between label and value, in the value, just after it."""
    secret, hidden = CASES[name]
    for offset in range(0, len(secret) + 6):
        if window == "redact":
            text = _tail_text(secret, offset, "ok ", rr.REDACT_WINDOW)
        else:  # escape sequences fill the raw window; the cut comes before cleaning
            text = _tail_text(secret, offset, "\x1b[31m", rr.RAW_WINDOW) + " done fine"
        for out in (rr._safe_end(text), rr._tail_of(text)):
            assert not _leaks(out, hidden), (name, offset, out[:100])


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("window", ["redact", "raw"])
def test_a_secret_at_the_end_of_the_kept_head_does_not_leak(name, window):
    secret, hidden = CASES[name]
    for offset in range(0, len(secret) + 6):
        if window == "redact":
            text = _head_text(secret, offset, "ok ", rr.REDACT_WINDOW)
        else:
            text = _head_text(secret, offset, "\x1b[31m", rr.RAW_WINDOW)
        out = rr._safe_start(text)
        assert not _leaks(out, hidden), (name, offset, out[-100:])
        # `detail` shows only its first 300 characters, so also put the edge in view.
        short = "ok " * 20 + text[-(len(secret) + 600) :] if window == "redact" else text
        detail = rr._agent_detail(json.dumps({"detail": short}))
        assert not _leaks(detail, hidden), (name, offset, detail)


def test_the_kept_part_still_shows_the_end_and_the_start_of_the_output():
    tail = rr._tail_of("start " + "ok " * 20000 + "the last words")
    assert tail.endswith("the last words")
    head = rr._agent_detail(json.dumps({"detail": "the first words " + "ok " * 20000}))
    assert head.startswith("the first words")
