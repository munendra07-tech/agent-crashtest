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

import bisect
import os
import re
from collections.abc import Mapping

MASK = "***"

# Environment variable names whose values are treated as secrets.
_SECRET_ENV_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DATABASE_URL|DSN)", re.IGNORECASE
)
_MIN_ENV_SECRET_LEN = 8

# A private key block with no END line is masked this far, not to the end of the text:
# a mere mention of a BEGIN line would otherwise hide every line after it. (An 8192-bit
# RSA key is under 7 KiB.)
_MAX_OPEN_KEY = 8192

# How much of a match is the secret: all of it; all but a first group (the label); between
# the groups of a URL; or the inside of a quoted value.
_WHOLE, _AFTER_LABEL, _URL, _QUOTED = "whole", "after_label", "url", "quoted"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A private key block (PEM), whole.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
            rf"(?:.*?-----END [A-Z ]*PRIVATE KEY-----|.{{0,{_MAX_OPEN_KEY}}})",
            re.DOTALL,
        ),
        _WHOLE,
    ),
    # scheme://user:password@host -> scheme://user:***@host. The password may hold
    # "/" or "@" (generated passwords often do), so it runs to the last "@" within
    # 128 characters, stopping at a space, "?", "#", a quote or a comma. The length cap
    # keeps this linear on long lines. Only the last character of the scheme is matched,
    # as the scheme is kept anyway: whatever is glued before it cannot hide the URL, and
    # no long run of scheme characters is scanned again and again. "host:8080/path@x" is
    # a port, not a password, and is left alone.
    (
        re.compile(
            r"([A-Za-z0-9+.-]://[^\s:/@]*:)"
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
    """The values of the environment variables whose names look secret, longest first;
    then, for those with a CR, the forms they can be printed in: the agent's pipes are read
    with every CR as a newline, and a CR left at the end of a value (from a file with
    Windows line ends) is not part of the secret."""
    values = _env_secrets(os.environ if environ is None else environ)
    forms = {
        form
        for v in values
        if "\r" in v
        for form in (v.replace("\r\n", "\n").replace("\r", "\n").strip("\n"), v.strip("\r\n"))
        if len(form) >= _MIN_ENV_SECRET_LEN
    }
    return (*values, *sorted(forms.difference(values), key=len, reverse=True))


def _inner(match: re.Match[str], kind: str) -> tuple[int, int]:
    """The part of a match that is the secret."""
    if kind == _AFTER_LABEL:
        return match.end(1), match.end()
    if kind == _URL:
        return match.end(1), match.start(2)
    if kind == _QUOTED:
        return match.end(2), match.end() - 1
    return match.span()


class _Masking:
    """A text whose secrets are masked step by step, and where each was in the original."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.found: list[tuple[int, int]] = []  # in the original text
        # The masked text in pieces: (start in it, start and end in the original).
        self._pieces = [(0, 0, len(text))]

    def mask(self, spans: list[tuple[int, int]]) -> None:
        """Replace each of these spans of `text` (sorted, not overlapping) with ***."""
        if not spans:
            return
        pieces = self._pieces
        starts = [p[0] for p in pieces]
        ends = [*starts[1:], len(self.text)]

        def original(i: int, pos: int, after: bool) -> int:
            at, begin, stop = pieces[i]
            if ends[i] - at == stop - begin and self.text[at : ends[i]] != MASK:
                return begin + pos - at
            return stop if after else begin  # inside a mask: all of what it hides

        out: list[str] = []
        new: list[tuple[int, int, int]] = []
        length, done, i = 0, 0, 0

        def keep(upto: int) -> None:
            """Copy `text[done:upto]` and the pieces it is made of."""
            nonlocal length, done, i
            while done < upto:
                while ends[i] <= done:
                    i += 1
                stop = min(upto, ends[i])
                new.append((length, original(i, done, False), original(i, stop, True)))
                out.append(self.text[done:stop])
                length += stop - done
                done = stop

        for start, end in spans:
            keep(start)
            first = bisect.bisect_right(starts, start) - 1
            last = bisect.bisect_right(starts, end - 1) - 1
            hidden = (original(first, start, False), original(last, end, True))
            self.found.append(hidden)
            new.append((length, *hidden))
            out.append(MASK)
            length += len(MASK)
            done = end
        keep(len(self.text))
        self.text, self._pieces = "".join(out), new


def _mask(text: str, secrets: tuple[str, ...], patterns: bool) -> _Masking:
    """The environment's values first, longest first, and then each pattern, every step on
    what the steps before have left: a mask can be what lets the next one see a secret
    ("value***sk-..." once the value glued to the key is gone)."""
    masking = _Masking(text)
    for value in secrets:
        spans, at = [], masking.text.find(value)
        while at >= 0:
            spans.append((at, at + len(value)))
            at = masking.text.find(value, at + len(value))
        masking.mask(spans)
    for regex, kind in _PATTERNS if patterns else ():
        masking.mask([_inner(m, kind) for m in regex.finditer(masking.text)])
    return masking


def secret_spans(
    text: str, secrets: tuple[str, ...] | None = None, patterns: bool = True
) -> list[tuple[int, int]]:
    """Where in `text` likely secrets are: sorted spans, none touching another.

    What `redact` would mask, as places in `text`; linear in its length. `secrets` are the
    values of the environment's secret-looking variables (`env_secrets()` if None), and
    only they are looked for when `patterns` is False.
    """
    if not text:
        return []
    found = _mask(text, env_secrets() if secrets is None else secrets, patterns).found
    merged: list[tuple[int, int]] = []
    for start, end in sorted(found):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def redact(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`text` with likely secrets replaced by ***."""
    if not text:
        return text
    return _mask(text, env_secrets(environ), True).text
