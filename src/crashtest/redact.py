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
    # scheme://user:password@host -> scheme://user:***@host
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(@)"), rf"\1{MASK}\2"),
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


def redact(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`text` with likely secrets replaced by ***."""
    if not text:
        return text
    for value in _env_secrets(os.environ if environ is None else environ):
        text = text.replace(value, MASK)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
