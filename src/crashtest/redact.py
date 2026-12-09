"""Redact likely secrets from text that crashtest copies into its reports.

The agent under test runs with the caller's environment (minus crashtest's own
tokens), so its stderr can contain a provider key, a bearer token or a database URL
with a password, for example in an authentication error. Reports go to the
terminal, to files, to JUnit and to the GitHub Actions job summary, so that text is
redacted before it is stored.

This is best effort: it catches common forms, and the values of environment
variables whose names look secret. It is not a guarantee; agents should not print
secrets.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

MASK = "***"

# Environment variable names whose values are treated as secrets.
_SECRET_ENV_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|DSN)", re.IGNORECASE
)
_MIN_ENV_SECRET_LEN = 8

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A private key block (PEM), whole.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        MASK,
    ),
    # scheme://user:password@host -> scheme://user:***@host. The password may hold
    # "/" or "@" (generated passwords often do), so it runs to the last "@" within
    # 128 characters, stopping at a space, "?", "#", a quote or a comma. The length
    # cap keeps this linear on long lines. "host:8080/path@x" is a port, not a
    # password, and is left alone.
    (
        re.compile(
            r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]*:)(?!\d{1,5}(?:[/\s\"',]|$))"
            r"[^\s?#\"',]{1,128}(@)"
        ),
        rf"\1{MASK}\2",
    ),
    # Authorization: Bearer <token>, or a bare "Bearer <token>"
    (
        re.compile(r"(\b(?:Bearer|Basic|Token)\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        rf"\1{MASK}",
    ),
    # Well-known key formats
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), MASK),  # OpenAI, Anthropic (sk-ant-...)
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), MASK),  # GitHub
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), MASK),  # Slack
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), MASK),  # Google API key
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), MASK),  # Stripe
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), MASK),  # Hugging Face
    # A JSON Web Token without "Bearer" in front: header.payload.signature
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), MASK),
    # A quoted value after a secret-looking name, spaces included: password: "a b c"
    (
        re.compile(
            r"""((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"""
            r"""["']?\s*[:=]\s*)(["'])(?:(?!\2).){1,256}\2""",
            re.IGNORECASE,
        ),
        rf"\1\2{MASK}\2",
    ),
    # name=value / name: value / "name": "value" where the name looks secret
    (
        re.compile(
            r"""((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"""
            r"""["']?\s*[:=]\s*["']?)[^\s"',;&]+""",
            re.IGNORECASE,
        ),
        rf"\1{MASK}",
    ),
)


def _env_secrets(environ: Mapping[str, str]) -> list[str]:
    values = {
        v
        for k, v in environ.items()
        if _SECRET_ENV_NAME.search(k) and len(v) >= _MIN_ENV_SECRET_LEN
    }
    # Longest first, so a secret that contains another is replaced whole.
    return sorted(values, key=len, reverse=True)


# Callers keep only a short tail or head of an agent's output; they redact at most
# this much of it, so a huge stderr cannot make redaction slow.
WINDOW = 8192


def redact(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`text` with likely secrets replaced by ***."""
    if not text:
        return text
    for value in _env_secrets(os.environ if environ is None else environ):
        text = text.replace(value, MASK)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
