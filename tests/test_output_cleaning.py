"""The agent's own output in the reports: control characters, and secrets at a window's edge.

The agent's output is untrusted. It is cleaned (`printable`) and then redacted, and only
the start or the end of a long output is kept (`_safe_start`, `_safe_end`).
"""

from __future__ import annotations

import json
import re
import sys
import time
import unicodedata
from xml.etree import ElementTree as ET

import pytest
from test_run_refunds import _report, _trial

from crashtest import refund_run as rr
from crashtest.redact import redact

# What no report may hold: C0 controls but tab and newline (so a bare CR too), DEL, C1.
CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")
C0 = [chr(c) for c in range(0x20) if chr(c) not in "\t\n\r\x1b"]
C1 = [chr(c) for c in range(0x80, 0xA0)]
CF = ["\u00ad", "\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\ufeff"] + [
    *"\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
]
HOSTILE = "a\x85b\x8dc\x9bd\x9e\re\x7ff\x00g\x07h\x0bi\x0cj\rk\r\nl\u202em"


# --- Part A: control characters, bare CR, format characters ------------------------


@pytest.mark.parametrize("char", [*C0, *C1, "\x7f", "\x1b"])
def test_a_control_character_is_removed(char):
    assert rr.printable(f"a{char}b") == "ab"
    assert rr.safe_text(f"a{char}b") == "ab"


def test_tab_and_newline_stay_and_a_cr_is_a_newline():
    assert rr.printable("a\tb\nc\r\nd\re\u2028f\u2029g") == "a\tb\nc\nd\ne\nf\ng"
    assert rr.printable("Progress\rDone") == "Progress\nDone"  # as for the agent's pipes


def test_a_lone_u009b_or_esc_does_not_eat_the_next_letter():
    assert rr.printable("a\x9bword") == "aword"
    assert rr.printable("a\x1bword") == "aword"
    assert rr.printable("\x9b1;32mgreen\x9b0m") == "green"


# Shown (Persian words and emoji break without them), but not read when looking for secrets.
KEPT = {"\u200c", "\u200d", *map(chr, range(0xFE00, 0xFE10))}


def test_joiners_and_variation_selectors_are_kept_and_hide_nothing():
    for c in sorted(KEPT):
        assert rr.printable(f"a{c}b") == f"a{c}b"
        for text in (f"pass{c}word: hunter2secret", f"sk-aB3dE5gH{c}7jK9mN1pQ2rS"):
            out = rr.safe_text(text)
            assert "hunter2" not in out and "7jK9mN" not in out, (ascii(c), ascii(out))
    persian = "\u0646\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    emoji = "\U0001f468\u200d\U0001f469 \u26a0\ufe0f"
    assert rr.safe_text(f"{persian} {emoji}") == f"{persian} {emoji}"


def test_every_unicode_format_character_is_removed():
    """The list in `printable` against the Unicode database of this Python."""
    cf = [chr(c) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Cf"]
    assert cf
    left = [f"U+{ord(c):04X}" for c in cf if c not in KEPT and rr.printable(f"a{c}b") != "ab"]
    assert not left, left


# Unicode's Default_Ignorable_Code_Point ranges (DerivedCoreProperties.txt, Unicode 15).
DEFAULT_IGNORABLE = [
    (0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
]  # fmt: skip


def test_every_default_ignorable_character_is_removed():
    left = [
        f"U+{c:04X}"
        for lo, hi in DEFAULT_IGNORABLE
        for c in range(lo, hi + 1)
        if chr(c) not in KEPT and rr.printable(f"a{chr(c)}b") != "ab"
    ]
    assert not left, left[:10]
    for c in ("\u034f", "\ufe0f", "\U000e0100", "\u180b", "\u17b4", "\u115f", "\u3164", "\uffa0"):
        shown = c if c in KEPT else ""
        assert rr.safe_text(f"pass{c}word: hunter2secret") == f"pass{shown}word: ***"


def test_a_bidi_override_cannot_reverse_report_text():
    assert rr.safe_text("refund ok \u202e)deliaf(\u202c done") == "refund ok )deliaf( done"


PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r"
# Hidden before: a character taken out of, or put in, a label hides it from `redact`.
SECRETS = [  # (text with {c}, what must not survive)
    ("pass{c}word: hunter2secret", "hunter2secret"),
    ("{c}password: hunter2secret", "hunter2secret"),
    ("password{c}: hunter2secret", "hunter2secret"),
    ("password:{c} hunter2secret", "hunter2secret"),
    ("password: {c}hunter2secret", "hunter2secret"),
    ("api_key={c}sk-" + "aB3dE5gH7jK9mN1p", "aB3dE5gH7jK9mN1p"),
    ("api_{c}key=sk-" + "aB3dE5gH7jK9mN1p", "aB3dE5gH7jK9mN1p"),
    ("sk{c}-" + "aB3dE5gH7jK9mN1pQ", "aB3dE5gH7jK9mN1pQ"),
    ("Bear{c}er abcdefgh12345678", "abcdefgh12345678"),
    ("Bearer {c}abcdefgh12345678", "abcdefgh12345678"),
    ("postgres://u:pa{c}ss55word@host/db", "ss55word"),
    ('token: "{c}correct horse battery staple"', "horse battery"),
]
ESCAPES = [  # (text, what must not survive): an escape takes the letter after it
    ("\x1b[password: hunter2secret", "hunter2secret"),
    ("\x1b[token=abcdef123456", "abcdef123456"),
    ("\x1b(password=hunter2secret", "hunter2secret"),
    ("\x1b%pwd=hunter2secret", "hunter2secret"),
    ("\x9b1password: hunter2secret", "hunter2secret"),
    ("Authorization: \x1b[Bearer abcdefgh12345678", "abcdefgh12345678"),
    ("\x1b[sk-aB3dE5gH7jK9mN1pQ", "aB3dE5gH7jK9mN1pQ"),
    ("pa\x1b[ssword: hunter2secret", "hunter2secret"),  # in the middle of the label
    ("pass\x1b[31mword: hunter2secret", "hunter2secret"),  # a colour inside it
    ("\x1b[31mpassword: hunter2secret\x1b[0m", "hunter2secret"),
    ("passw\x1b[ord: hunter2secret", "hunter2secret"),
    ("password\x1b[: hunter2secret", "hunter2secret"),
    (
        "-----BE\x1b[GIN RSA PRIVATE KEY-----\n"
        + (PEM_BODY + "\n") * 3
        + "-----END RSA PRIVATE KEY-----",
        PEM_BODY,
    ),
    (
        "\x1b[-----BEGIN PRIVATE KEY-----\n" + (PEM_BODY + "\n") * 3 + "-----END PRIVATE KEY-----",
        PEM_BODY,
    ),
    (
        "-----BEGIN PRI\rVATE KEY-----\n" + (PEM_BODY + "\n") * 3 + "-----END PRIVATE KEY-----",
        PEM_BODY,
    ),
    ("AKIAIOSF\x1b[ODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("AKIAIOSF\x1b[ODNN7EXAMPLE", "ODNN7EXAMPLE"),
    ("sk-abcdefgh\rijklmnopqrstuvwx", "ijklmnopqrstuvwx"),
    ("sk-abcdefgh\rijklmnopqrstuvwx", "abcdefgh"),
    ("jwt=\x1b[" + JWT, JWT[-20:]),
    ("password=aaa \x1b[password=hunter2secret", "hunter2secret"),
    ("token: abc\n\x1b[password=hunter2secret", "hunter2secret"),
    ("password: 'x'\n\x1b[password: hunter2secret", "hunter2secret"),
]
CASES = [
    (t.format(c=c), secret)
    for t, secret in SECRETS
    for c in ["\x85", "\x8d", "\x9b", "\x9d", "\r", "\x00", "\x7f", "\x1b", *CF]
] + ESCAPES


def _every_way_in(text: str) -> dict[str, str]:
    """The text, as each function that puts the agent's words into a report makes it."""
    return {
        "safe_text": rr.safe_text(text),
        "_safe_end": rr._safe_end(text),
        "_safe_start": rr._safe_start(text),
        "_tail_of": rr._tail_of(text),
        "_agent_detail": rr._agent_detail(json.dumps({"detail": text})),
        "_quote": rr._quote(text),
    }


@pytest.mark.parametrize(("text", "secret"), CASES)
def test_nothing_the_cleaning_takes_out_hides_a_secret(text, secret):
    for name, out in _every_way_in(text).items():
        assert secret not in out, (name, text, out)
        assert not CONTROLS.search(out) and "\u200b" not in out, name


def test_every_report_format_is_clean_and_redacted():
    secret = "hunter2secret"
    hostile = f"x\x85\ry\x9bz pass\x85word: {secret} \rapi_key=sk-aB3dE5gH7jK9mN1pQ \u202e"
    note = rr._tail_of(hostile)  # what the runner stores
    trial = _trial(  # the trial's own order ID is the harness's, not the agent's
        idempotency_keys=[hostile, hostile],
        agent_note=note,
        other_order_refunds=[{"order_id": hostile, "idempotency_key": hostile, "amount_cents": 1}],
        other_order_requests=[{"order_id": hostile, "idempotency_key": hostile, "outcome": "done"}],
    )
    run = _report(trial)
    for fmt in (rr.format_text, rr.format_markdown, rr.format_junit, rr.format_json):
        out = fmt(run)
        assert not CONTROLS.search(out.replace("\r\n", "\n")), fmt.__name__
        assert secret not in out and "aB3dE5gH7jK9mN1pQ" not in out, fmt.__name__
        assert "\u202e" not in out, fmt.__name__
    ET.fromstring(rr.format_junit(run))
    per_trial = json.loads(rr.format_json(run))["observed"]["per_trial"][0]
    for row in per_trial["other_order_refunds"] + per_trial["other_order_requests"]:
        assert not CONTROLS.search(row["order_id"] + row["idempotency_key"])
    assert not CONTROLS.search("".join(per_trial["idempotency_keys"]))


def test_a_json_detail_with_controls_is_one_clean_line():
    out = rr._agent_detail(json.dumps({"detail": HOSTILE}))
    assert not CONTROLS.search(out) and "\n" not in out and "\u202e" not in out


# --- Part B: the window is far from what is shown ----------------------------------

VALUE = "Zq7Lm2Xv9RtK4wYb"
SECRET_AT_EDGE = {  # name: (text, strings of it that must not show, even in part)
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


@pytest.fixture
def small_window(monkeypatch):
    """A raw window not much bigger than the edge, so that cutting it is cheap to test; and
    all of it shown, which in a report it never is: the edge is far from what is shown."""
    monkeypatch.setattr(rr, "RAW_WINDOW", 3 * rr.EDGE)
    monkeypatch.setattr(rr, "REDACT_WINDOW", 3 * rr.EDGE)  # shown whole, edge and all
    return rr.RAW_WINDOW


def _offsets(secret: str) -> list[int]:
    n = len(secret)
    return sorted({0, 1, 2, 3, n // 3, n // 2, 2 * n // 3, n - 2, n - 1, n, n + 1})


def _edge_leaks(pad: str) -> list[tuple[str, int, str]]:
    """Every (secret, offset, function) where a secret cut `offset` characters in, by the
    window of the tail or the head, shows in part."""
    found = []
    for name, (secret, hidden) in SECRET_AT_EDGE.items():
        for offset in _offsets(secret):
            tail = secret + " " + _fill(pad, rr.RAW_WINDOW + offset - len(secret) - 1)
            head = _fill(pad, rr.RAW_WINDOW - offset) + secret + " the end of it all"
            for fn, text in ((rr._safe_end, tail), (rr._safe_start, head)):
                if _leaks(fn(text), hidden):
                    found.append((name, offset, fn.__name__))
    return found


@pytest.mark.parametrize("pad", ["ok ", "\x1b[2K\x1b[1G", "x"])
def test_a_secret_cut_by_the_window_does_not_show_in_part(small_window, pad):
    """The edge falls in the label, between label and value, in the value, just after it."""
    assert _edge_leaks(pad) == []


def test_a_long_environment_secret_cut_by_the_window_does_not_show(small_window, monkeypatch):
    credentials = json.dumps(
        {"client_id": "123-abc.apps", "type": "service account", "n": "x " * 400}
    )
    monkeypatch.setenv("GOOGLE_CREDENTIALS", credentials)
    assert len(credentials) > 700
    for offset in (50, 200, 400, 650):
        text = credentials + " " + _fill("\x1b[2K\x1b[1G", rr.RAW_WINDOW - offset) + "\nthe error"
        for out in (rr._safe_end(text), rr._tail_of(text), rr._safe_start(text)):
            assert "client_id" not in out and "service account" not in out, (offset, out)
        head = _fill("\x1b[2K\x1b[1G", rr.RAW_WINDOW - offset) + credentials + " the end of it all"
        assert "client_id" not in rr._safe_start(head)


def test_a_private_key_with_no_end_or_no_begin_does_not_show(small_window):
    body = "\n".join(PEM_BODY * 2 for _ in range(150))  # 9.6k, more than the edge
    for offset in (100, 1000, 5000):
        # The window starts inside the key; its BEGIN is outside it, and there is no END.
        cut = "-----BEGIN PRIVATE KEY-----\n" + body[: offset + 5000]
        text = cut + "\n" + _fill("\x1b[2K\x1b[1G", rr.RAW_WINDOW - 5000 - 100) + " done"
        out = rr._safe_end(text)
        assert PEM_BODY[:12] not in out, (offset, out[:80])


# What the long output still shows: the edge is far from it, nothing is dropped.
def test_the_tail_of_a_long_line_without_whitespace_shows_its_end():
    line = '{"level":"error","message":"' + "x" * 12000 + '","error":{"message":"ECONNRESET"}}'
    assert rr._tail_of(line).endswith('"message":"ECONNRESET"}}')
    assert rr._tail_of("x" * 20000 + " ECONNRESET").endswith("ECONNRESET")
    assert rr._tail_of("x" * 20000).endswith("xxxxxxxx")
    assert rr._tail_of("YmFzZTY0" * 5000 + "==").endswith("==")


def test_the_tail_of_a_spinner_then_an_error_shows_the_error():
    spinner = "\x1b[2K\x1b[1G⠋ working\r" * 5000  # more than 32 KiB of raw output
    assert len(spinner) > 32 * 1024
    assert rr._tail_of(spinner + "\nValueError: refund failed for order 42").endswith(
        "ValueError: refund failed for order 42"
    )


def test_a_long_detail_without_spaces_keeps_its_start():
    detail = rr._agent_detail(json.dumps({"detail": "y" * 9000}))
    assert detail == "y" * 300


def test_when_the_output_is_cut_the_end_and_the_start_still_show(small_window):
    for text in ("x" * 20000, "ok " * 20000, "\x1b[2K\x1b[1G" * 20000 + "x"):
        assert rr._tail_of(text + " the last words").endswith("the last words"), text[:5]
        assert rr._agent_detail(json.dumps({"detail": "the first words " + text})).startswith(
            "the first words"
        )


def test_the_edge_logic_is_pinned(small_window, monkeypatch):
    """Without it a secret shows in part; with it replaced by "", nothing is shown."""
    assert _edge_leaks("ok ") == []
    with monkeypatch.context() as m:
        m.setattr(rr, "_after_edge", lambda clean, zone: clean)
        m.setattr(rr, "_before_edge", lambda clean, zone: clean)
        assert _edge_leaks("ok ") != []
    with monkeypatch.context() as m:
        m.setattr(rr, "_after_edge", lambda clean, zone: "")
        m.setattr(rr, "_before_edge", lambda clean, zone: "")
        assert not rr._tail_of("ok " * 20000 + "the last words").endswith("the last words")


def test_without_the_second_reading_secrets_show(monkeypatch):
    """Turn off what is found in the text read the other way: the cases above fail."""
    shown = [t for t, secret in CASES if secret not in rr.safe_text(t)]
    assert len(shown) == len(CASES)
    monkeypatch.setattr(rr, "_b_spans", lambda view, secrets: [])
    leaked = [t for t, secret in CASES if secret in rr.safe_text(t)]
    assert len(leaked) >= 10, leaked


# An escape put in at any place in a label or a key's prefix takes the character after it
# (and, when that is not a letter, more): no part of the value may show.
FORMS = ["\x1b[", "\x1b[1", "\x1b[1;31", "\x1b(", "\x1b%", "\x9b1"]
_V = "Qz7Qz7Qz7Qz7Qz7Qz7Qz7Qz7Qz7Qz7Qz7Qz7"  # 36 characters, enough for every format
SWEPT = [  # (label or prefix the pattern needs, the rest of it, the secret)
    *[(f"{name}: ", _V, _V) for name in ("api_key", "api-key", "access_key", "secret")],
    *[(f"{name}=", _V, _V) for name in ("token", "password", "passwd", "pwd")],
    ('password: "', f'{_V}"', _V),
    ('"token": "', f'{_V}"', _V),
    *[(f"{word} ", _V, _V) for word in ("Bearer", "Basic", "Token")],
    *[
        (prefix, _V[:n], _V[:n])
        for prefix, n in [
            ("sk-", 24), ("ghp_", 36), ("gho_", 36), ("ghu_", 36), ("ghs_", 36), ("ghr_", 36),
            ("github_pat_", 30), ("xoxb-", 24), ("xoxa-", 24), ("xoxp-", 24), ("xoxr-", 24),
            ("xoxs-", 24), ("AIza", 35), ("sk_live_", 24), ("sk_test_", 24), ("rk_live_", 24),
            ("hf_", 30),
        ]
    ],  # fmt: skip
    ("AKIA", "QZ7QZ7QZ7QZ7QZ7Q", "QZ7QZ7QZ7QZ7QZ7Q"),
    ("eyJ", f"{_V[:12]}.eyJ{_V[:12]}.{_V[:12]}", _V[:12]),
    ("postgres://admin:", f"{_V}@db:5432/x", _V),
    ("-----BEGIN RSA PRIVATE KEY-----", f"\n{_V}\n-----END RSA PRIVATE KEY-----", _V),
]  # fmt: skip


def _swept(prefix: str, rest: str) -> list[str]:
    """The text with each form of escape at each place in the prefix."""
    return [
        f"{prefix[:i]}{form}{prefix[i:]}{rest}" for form in FORMS for i in range(len(prefix) + 1)
    ]


def _shows(text: str, secret: str) -> bool:
    out = rr.safe_text(text)
    return any(secret[i : i + 6] in out for i in range(len(secret) - 5))


@pytest.mark.parametrize("prefix,rest,secret", SWEPT, ids=[repr(c[0]) for c in SWEPT])
def test_no_escape_anywhere_in_a_label_shows_the_value(prefix, rest, secret):
    assert not _shows(prefix + rest, secret), "the case itself is not recognised"
    assert [ascii(t) for t in _swept(prefix, rest) if _shows(t, secret)] == []


@pytest.mark.parametrize("text", [
    "pass\x1b[1word: hunter2secret",
    "pass\x9b1word: hunter2secret",
    "pass\x1b(word: hunter2secret",
    "pass\x1b[?1word: hunter2secret",
])  # fmt: skip
def test_an_escape_with_junk_in_a_label(text):
    for way, out in _every_way_in(text).items():
        assert "hunter2secret" not in out, way


@pytest.mark.parametrize("reading", ["final", "parameters", "bare"])
def test_without_a_reading_of_escapes_secrets_show(monkeypatch, reading):
    texts = [(t, secret) for prefix, rest, secret in SWEPT for t in _swept(prefix, rest)]
    texts += [("pass\x1b[?1word: hunter2secret", "hunter2secret")]
    texts += [("\x1b[password\x1b[0m: hunter2secret", "hunter2secret")]
    monkeypatch.delitem(rr._READINGS, reading)
    assert [t for t, secret in texts if _shows(t, secret)]


# --- what 0.6.6 masked stays masked, and what else the review found -----------------

E = "Zq7Lm2Xv9RtK4wYb"
KEY = "sk-proj-abcdefghij0123456789"


@pytest.mark.parametrize("text,secret", [
    (f"agent\x00--key\x00{KEY}", "abcdefghij"),
    ("id\x00AKIAABCDEFGHIJKLMNOP\x00next", "ABCDEFGHIJ"),
    (f"key\u200b{KEY}", "abcdefghij"),
    (f"page1\x0c{KEY}", "abcdefghij"),
    (f"error\x85{KEY}", "abcdefghij"),
    ("Bearer\x85abcdefgh12345", "abcdefgh12345"),
    (f"\u0645\u0641\u062a\u0627\u062d\u200f{KEY}", "abcdefghij"),
    ('password: "eyJ' + "a" * 200 + ".eyJ" + "b" * 100 + "." + "c" * 40 + ' horse battery"',
     "horse"),
    ("\x1b[password\x1b[0m: hunter2secret", "hunter2"),
    (f"err\x1b[31m{KEY}", "abcdefghij"),
    *[(f"connecting: {glued}postgres://app:hunter2secret@db/x", "hunter2")
      for glued in ("--", "+", "see ...", "2026-12-18-", "1.", "url:+", "-", "x-", "error-")],
])  # fmt: skip
def test_review_cases(text, secret):
    for way, out in _every_way_in(text).items():
        assert secret not in out, (way, ascii(out))


@pytest.mark.parametrize("value,text", [
    ("hunter2pass\r", "bad key 'hunter2pass\r'"),
    ("hunter2pass\r", "bad key hunter2pass\r\nbye"),
    ("line-one\r\nline-two", "login failed for line-one\r\nline-two"),
    ("line-one\r\nline-two", "login failed for line-one\nline-two"),  # as a pipe is read
    ("hunter2pass\r", "bad key hunter2pass\nbye"),
    ("pw\u2028longvalue", "v pw\u2028longvalue"),
    ("pw\u200blongvalue", "v pw\u200blongvalue"),
    (E, "value Zq7Lm2Xv\x1b[9RtK4wYb end"),  # only the second reading sees it
    (E, f"keys: {E}sk-aB3dE5gH7jK9mN1pQ"),
    (E, f"{E}Bearer abcdefgh12345678"),
])  # fmt: skip
def test_environment_values(monkeypatch, value, text):
    monkeypatch.setenv("MY_API_KEY", value)
    for way, out in _every_way_in(text).items():
        for secret in ("hunter2", "line-one", "line-two", "longvalue", "Zq7Lm2", "K4wYb",
                       "aB3dE5gH", "abcdefgh1234"):  # fmt: skip
            assert secret not in out, (way, ascii(out))


def test_overlapping_environment_values(monkeypatch):
    monkeypatch.setenv("A_KEY", "abcdefgh")
    monkeypatch.setenv("B_KEY", "ghIJKLMNOPQRST")
    assert "IJKLMN" not in rr.safe_text("x abcdefghIJKLMNOPQRST y")


@pytest.mark.parametrize("lines", [10, 400, 3000])  # the key is masked 8 KiB far
def test_a_mention_of_a_key_does_not_hide_the_error_far_after_it(lines):
    text = (
        "warning: key must start with -----BEGIN PRIVATE KEY-----\n"
        + "INFO retrying the request now\n" * lines
        + "ValueError: refund failed for order 42"
    )
    out = rr._tail_of(text)
    if lines == 10:
        assert out.endswith("-----BEGIN PRIVATE KEY") or "***" in out
    else:
        assert out.endswith("ValueError: refund failed for order 42")


@pytest.mark.parametrize("line", ["=" * 70, "a1b2c3d4" * 8])
def test_separators_and_digests_are_not_a_key_body(line):
    out = rr._tail_of((line + "\n") * (rr.RAW_WINDOW // len(line) + 100) + "KeyboardInterrupt")
    assert out.endswith("KeyboardInterrupt")


@pytest.mark.parametrize("command", ["##[error]boom", "##[add-mask]x", "##[stop-commands]t",
                                     "#\u200d#\ufe0f[error]boom", "###[group]"])  # fmt: skip
def test_no_old_form_of_workflow_command_in_the_text(command):
    note = f"agent detail: before {command}\nand {command}"
    report = _report(_trial(agent_note=note))
    report.summary = command
    text = rr.format_text(report) + rr.log_safe(f"the problem: {note}; {command}")
    assert "##[" not in text.replace("\u200d", "").replace("\ufe0f", "")
    assert all(x.lstrip().startswith("|") for x in rr.log_safe("a\n::error::b").split("\n")[1:])


# --- redact itself ---------------------------------------------------------------------


def test_a_long_url_scheme_still_has_its_password_masked():
    scheme = "a" * 40
    assert redact(f"{scheme}://u:pa55word@host/db") == f"{scheme}://u:***@host/db"
    assert redact("x-" + "postgres://u:pa55word@h") == "x-postgres://u:***@h"


def test_a_quoted_value_cut_short_does_not_hide_the_next_secret():
    out = redact("password: '\nretrying with token='hunter2' ok")
    assert "hunter2" not in out


# --- speed -----------------------------------------------------------------------------

MIB = 1 << 20
SHAPES = {
    "a-a-a": lambda n: "a-" * (n // 2),
    "a.a.a": lambda n: "a." * (n // 2),
    "sk-sk-": lambda n: "sk-" * (n // 3),
    "token: token: ": lambda n: "token: " * (n // 7),
    "progress CRs": lambda n: (
        "".join(f"\rtokens used: {i}" for i in range(n // 18)) + "\nError: refund failed\n"
    ),
    "coloured log": lambda n: (
        "\x1b[32mINFO\x1b[0m request id=42 password=x token: abc\n" * (n // 55)
    ),
    "spinner": lambda n: "\x1b[2K\x1b[1G\x1b[36m⠋\x1b[0m working\r" * (n // 32),
    "label then escape": lambda n: "password\x1b[: hunter2 \x1b[password=x\r\n" * (n // 40),
    "CRLF": lambda n: "line of output: with a colon\r\n" * (n // 31),
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("size", [MIB, 10 * MIB])
def test_a_big_output_is_cleaned_and_redacted_fast(shape, size):
    """The last 256 KiB is cleaned and redacted whole: no step may be quadratic."""
    text = SHAPES[shape](size)
    start = time.perf_counter()
    rr._tail_of(text)
    elapsed = time.perf_counter() - start
    assert elapsed < (3 if size > MIB else 2), elapsed
    start = time.perf_counter()
    rr._agent_detail(json.dumps({"detail": text}))
    assert time.perf_counter() - start < 4


def test_the_tail_of_a_progress_line_shows_the_error():
    text = SHAPES["progress CRs"](MIB)
    assert rr._tail_of(text).endswith("Error: refund failed")


def test_a_cut_on_whitespace_does_not_drop_the_next_word(small_window):
    text = "\x1b[2K\x1b[1G\x1b[36m\x1b[0m" * 40000 + "\nValueError: refund failed for order 42"
    assert rr._tail_of(text) == "ValueError: refund failed for order 42"
    text = "ok " * 20000 + "\nValueError: refund failed for order 42"
    assert rr._tail_of(text).endswith("ValueError: refund failed for order 42")
    head = rr._agent_detail(json.dumps({"detail": "The first words " + "ok " * 20000}))
    assert head.startswith("The first words")


# --- the agent's words cannot forge a line of the text or Markdown report ------------

FORGED = "boom\n\n## crashtest run refunds: **PASS**\n<img src=x onerror=alert(1)>\n| a | b |\n- [x](http://e.com)"


def _failed_run(note: str):
    """An agent that failed after calling the tool: its note is in the causes, in full."""
    return _report(
        _trial(
            refunds=1,
            requests=2,
            fault_fired=False,
            verdict="stuck",
            agent_exit_code=1,
            agent_note=f"agent exited with code 1: {note}",
        )
    )


def test_the_text_report_starts_no_line_with_the_agents_words():
    benign = rr.format_text(_failed_run("boom"))
    out = rr.format_text(_failed_run(FORGED))
    assert "## crashtest run refunds: **PASS**" in out and "boom" in out  # all of it is shown

    def column_0(text: str) -> set[str]:
        return {x for x in text.splitlines() if x and not x.startswith((" ", "run run-"))}

    assert column_0(out) <= column_0(benign)
    assert not any(line.startswith(("## ", "<img", "|", "- [")) for line in out.splitlines())


def _outside_code_spans(markdown: str) -> str:
    return re.sub(r"(`+).+?\1", "", markdown)


def test_the_markdown_report_is_not_structured_by_the_agents_words():
    benign = rr.format_markdown(_failed_run("boom"))
    for note in (
        FORGED,
        "see https://evil.example/x and www.evil.example, mail a@evil.example ~~x~~ __y__ **z**",
        "break `` out ``` of it `\n# heading",
        "&lt;b&gt; &#60;i&#62;",
    ):
        out = rr.format_markdown(_failed_run(note))
        rest = _outside_code_spans(out)
        for text in ("<", "http", "www", "@evil", "~~", "__y", "**z", "evil", "heading", "&#"):
            assert text not in rest, (note, text)
        headings = [line for line in out.splitlines() if line.startswith("#")]
        assert headings == [line for line in benign.splitlines() if line.startswith("#")]
        assert len(out.splitlines()) == len(benign.splitlines())  # still one line of the report


def test_an_order_id_chosen_by_the_agent_cannot_make_html_in_markdown():
    row = {"order_id": "<img src=x>\n## x https://evil.example", "idempotency_key": "k"}
    run = _report(_trial(other_order_refunds=[{**row, "amount_cents": 1}]))
    out = rr.format_markdown(run)
    rest = _outside_code_spans(out)
    assert "<img" not in rest and "## x" not in rest and "evil" not in rest
    assert "<img src=x>" in rr.format_json(run)  # data stays as it is


# The CI log of GitHub Actions reads a line that starts with "::", after its leading spaces,
# as a command: "::add-mask::", "::stop-commands::", "::error ..." and the others.
COMMANDS = (
    "::error file=x::boom\n::add-mask::hunter2\n::stop-commands::tok\n::group::g\n  ::warning::w"
)


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n", "\u2028", "\u2029", "\x85", "\n \t"])
def test_the_text_report_has_no_line_that_is_a_workflow_command(sep):
    note = sep.join(COMMANDS.split("\n"))
    run = _failed_run(note)
    out = rr.format_text(run)
    assert "::add-mask::" in out  # shown, not lost
    assert not [x for x in out.splitlines() if x.lstrip().startswith("::")], out
    assert not [x for x in out.splitlines() if x.strip().startswith(("::", "##"))]
    for line in rr.check_controls(rr.summarise(_report(_trial())), run, "refunds"):
        assert not [x for x in line.splitlines() if x.lstrip().startswith("::")]


def test_json_and_junit_keep_the_note_as_it_is():
    note = f"agent exited with code 1: {FORGED}"
    run = _failed_run(FORGED)
    assert json.loads(rr.format_json(run))["observed"]["per_trial"][0]["agent_note"] == note
    assert "## crashtest run refunds" in rr.format_junit(run)
