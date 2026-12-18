"""Whatever crashtest 0.6.6 masked in an agent's output stays masked.

`_printable_066` and `_redact_066` are copies of 0.6.6's `printable` and `redact`, kept
here as the reference: they are not to be changed with the code.
"""

import json
import os
import random
import re

import pytest

from crashtest import refund_run as rr

_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)"
    r"|\x1b[ -/]+[0-~]"
    r"|\x1b[0-Z\\^-~]"
)
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_SECRET_ENV_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|DSN)", re.IGNORECASE
)
_LABEL = r"""(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"""
_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
                r"(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL), "***"),
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]*:)(?!\d{1,5}(?:[/\s\"',]|$))"
                r"[^\s?#\"',]{1,128}(@)"), r"\1***\2"),
    (re.compile(r"(\b(?:Bearer|Basic|Token)\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "***"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "***"),
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "***"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(rf"""({_LABEL}["']?\s*[:=]\s*)(["'])(?:(?!\2).){{1,256}}\2""", re.IGNORECASE),
     r"\1\2***\2"),
    (re.compile(rf"""({_LABEL}["']?\s*[:=]\s*["']?)[^\s"',;&]+""", re.IGNORECASE), r"\1***"),
]  # fmt: skip


def _printable_066(text: str) -> str:
    return _NOT_XML.sub("\ufffd", _ANSI.sub("", text))


def _redact_066(text: str) -> str:
    values = {v for k, v in os.environ.items() if _SECRET_ENV_NAME.search(k) and len(v) >= 8}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "***")
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


ENV = {
    "MY_API_KEY": "Zq7Lm2Xv9RtK4wYb",
    "OTHER_KEY": "K4wYbNp6Hs3Jd8Fg",  # overlaps the first
    "CRLF_TOKEN": "Vb5nQw8rTy2u\r",
    "TWO_LINE_SECRET": "Gh4jKl9mNb3v\r\nXc7zAs1dFg6h",
    "WIDE_SECRET": "Pm2oIu7yTr4e\u200bWq9aSd5f",
    "SEP_PASSWORD": "Lk8jHg3fDs6a\u2028Po1iUy5t",
}
BODY = "R9tYu3IoP6aSdF2gHj7KlZxC4vBnM8qWe1Rt"  # the secret part of the made-up keys
# (what is written, the part that must not show)
SECRETS = [
    *[(v, v.split("\r")[0].split("\u200b")[0].split("\u2028")[0]) for v in ENV.values()],
    *[(p + BODY[:n], BODY[:n]) for p, n in [
        ("sk-", 30), ("sk-proj-", 24), ("ghp_", 36), ("github_pat_", 30), ("xoxb-", 24),
        ("AIza", 35), ("sk_live_", 24), ("hf_", 30), ("password=", 20), ("api_key: ", 20),
        ("Bearer ", 24), ("Token ", 24),
    ]],
    ("AKIAQZ7WX5EC3RV9TB1N", "QZ7WX5EC3RV9TB1N"),
    (f'password: "horse {BODY[:12]} staple"', BODY[:12]),
    (f'"token": "{BODY[:20]}"', BODY[:20]),
    (f"eyJ{BODY[:12]}.eyJ{BODY[12:24]}.{BODY[24:36]}", BODY[12:24]),
    (f"postgres://app:{BODY[:16]}@db:5432/x", BODY[:16]),
    (f"-----BEGIN PRIVATE KEY-----\n{BODY}\n-----END PRIVATE KEY-----", BODY),
]  # fmt: skip
SEPARATORS = [
    *map(chr, [*range(32), 127, *range(128, 160)]),
    "\u200b", "\u200c", "\u200d", "\u200f", "\u202e", "\u2028", "\u2029", "\ufeff", "\ufe0f",
    "\ufffe", "\r\n", "\x1b[31m", "\x1b[0m", "\x1b[", "\x1b[1", "\x1b(B", "\x1b(", "\x9b1m",
    "\x1b]0;t\x07", "\x1b7", " ", "  ", "", "", "", "-", "--", "+", ".", "_", "x-", "1.", ":",
    '"', "'", "=", ",", ";",
]  # fmt: skip
WORDS = [
    "the", "agent", "failed", "with", "key", "id", "error", "see", "url", "password",
    "token:", "Bearer", "secret=", '"', "'", "://", "-----BEGIN PRIVATE KEY-----",
    "\u0645\u0641\u062a\u0627\u062d",
]  # fmt: skip


def _line(rng: random.Random) -> tuple[str, list[str]]:
    parts, secrets = [], []
    for _ in range(rng.randint(1, 3)):
        written, secret = rng.choice(SECRETS)
        if rng.random() < 0.2:  # something in the middle of it
            i = rng.randrange(1, len(written))
            written = written[:i] + rng.choice(SEPARATORS) + written[i:]
        for _ in range(rng.randint(0, 2)):
            parts += [rng.choice(WORDS), rng.choice(SEPARATORS)]
        parts += [rng.choice(SEPARATORS), written, rng.choice(SEPARATORS)]
        secrets.append(secret)
    parts.append(rng.choice(WORDS))
    return "".join(parts), secrets


def _shows(out: str, secret: str) -> bool:
    return any(secret[i : i + 6] in out for i in range(len(secret) - 5))


@pytest.fixture
def secret_environment(monkeypatch):
    for name in list(os.environ):
        if _SECRET_ENV_NAME.search(name):
            monkeypatch.delenv(name)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)


def _leaks(lines: int) -> tuple[int, list[tuple[int, str, str, str]]]:
    """How many secrets 0.6.6 masked in the first `lines` lines, and where one shows now."""
    rng = random.Random(20261218)
    checked, leaks = 0, []
    for number in range(lines):
        line, secrets = _line(rng)
        reference = _redact_066(_printable_066(line))
        hidden = [s for s in secrets if not _shows(reference, s)]
        if not hidden:
            continue
        outputs = {
            "safe_text": rr.safe_text(line),
            "_tail_of": rr._tail_of(line),
            "_safe_start": rr._safe_start(line),
            "_agent_detail": rr._agent_detail(json.dumps({"detail": line})),
        }
        checked += len(hidden)
        leaks += [
            (number, way, secret, ascii(line))
            for way, out in outputs.items()
            for secret in hidden
            if _shows(out, secret)
        ]
    return checked, leaks


def test_what_066_masked_stays_masked(secret_environment):
    checked, leaks = _leaks(2500)
    assert checked > 2500, checked  # the reference does mask what is generated
    assert not leaks, (len(leaks), leaks[:5])


def test_without_the_066_reading_some_of_it_shows(secret_environment, monkeypatch):
    monkeypatch.setattr(rr, "_view_066", lambda text, gap="": rr._View([], []))
    assert _leaks(200)[1]
