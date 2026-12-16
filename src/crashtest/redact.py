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

import functools
import os
import re
from collections.abc import Mapping

MASK = "***"

# Environment variable names whose values are treated as secrets.
_SECRET_ENV_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|DSN)", re.IGNORECASE
)
_MIN_ENV_SECRET_LEN = 8

# How much of a match is the secret: all of it; all but a first group (the label); between
# the groups of a URL; or the inside of a quoted value.
_WHOLE, _AFTER_LABEL, _URL, _QUOTED = "whole", "after_label", "url", "quoted"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A private key block (PEM), whole.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        _WHOLE,
    ),
    # scheme://user:password@host -> scheme://user:***@host. The password may hold
    # "/" or "@" (generated passwords often do), so it runs to the last "@" within
    # 128 characters, stopping at a space, "?", "#", a quote or a comma. The length cap
    # keeps this linear on long lines, and so does starting a scheme only where no scheme
    # character comes before it (a long run of "a-a-a-" would otherwise be scanned again
    # from every "-"). "host:8080/path@x" is a port, not a password, and is left alone.
    (
        re.compile(
            r"((?<![A-Za-z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]*:)"
            r"(?!\d{1,5}(?:[/\s\"',]|$))[^\s?#\"',]{1,128}(@)"
        ),
        _URL,
    ),
    # Authorization: Bearer <token>, or a bare "Bearer <token>"
    (
        re.compile(r"(\b(?:Bearer|Basic|Token)\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        _AFTER_LABEL,
    ),
    # Well-known key formats
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), _WHOLE),  # OpenAI, Anthropic (sk-ant-...)
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), _WHOLE),  # GitHub
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), _WHOLE),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), _WHOLE),  # Slack
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _WHOLE),  # AWS access key id
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), _WHOLE),  # Google API key
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), _WHOLE),  # Stripe
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), _WHOLE),  # Hugging Face
    # A JSON Web Token without "Bearer" in front: header.payload.signature
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), _WHOLE),
    # A quoted value after a secret-looking name, spaces included: password: "a b c"
    (
        re.compile(
            r"""((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"""
            r"""["']?\s*[:=]\s*)(["'])(?:(?!\2).){1,256}\2""",
            re.IGNORECASE,
        ),
        _QUOTED,
    ),
    # name=value / name: value / "name": "value" where the name looks secret
    (
        re.compile(
            r"""((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd)"""
            r"""["']?\s*[:=]\s*["']?)[^\s"',;&]+""",
            re.IGNORECASE,
        ),
        _AFTER_LABEL,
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


def env_secrets(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The values of the environment variables whose names look secret, longest first."""
    return tuple(_env_secrets(os.environ if environ is None else environ))


@functools.lru_cache(maxsize=8)
def _env_pattern(secrets: tuple[str, ...]) -> re.Pattern[str] | None:
    return re.compile("|".join(re.escape(v) for v in secrets)) if secrets else None


def secret_spans(text: str, secrets: tuple[str, ...] | None = None) -> list[tuple[int, int]]:
    """Where in `text` likely secrets are: sorted spans, none touching another.

    Each pattern is looked for in `text` itself, so this is linear in its length. `secrets`
    are the values of the environment's secret-looking variables (`env_secrets()` if None).
    """
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    if pattern := _env_pattern(env_secrets() if secrets is None else secrets):
        spans += [m.span() for m in pattern.finditer(text)]
    for regex, kind in _PATTERNS:
        for m in regex.finditer(text):
            if kind == _WHOLE:
                spans.append(m.span())
            elif kind == _AFTER_LABEL:
                spans.append((m.end(1), m.end()))
            elif kind == _URL:
                spans.append((m.end(1), m.start(2)))
            else:
                spans.append((m.end(2), m.end() - 1))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def redact(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`text` with likely secrets replaced by ***."""
    spans = secret_spans(text, env_secrets(environ)) if text else []
    if not spans:
        return text
    out, last = [], 0
    for start, end in spans:
        out += [text[last:start], MASK]
        last = end
    out.append(text[last:])
    return "".join(out)
