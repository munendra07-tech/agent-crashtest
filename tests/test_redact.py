from crashtest.redact import redact


def test_common_secret_forms_are_masked() -> None:
    text = (
        "auth failed: Bearer abcdefghijklmnop12 key sk-ant-ABCDEFGHIJKLMNOPQRST "
        "url postgresql://u:hunter2pass@db:5432/x api_key=XYZ12345 ghp_ABCDEFGHIJKLMNOPQRSTUV"
    )
    out = redact(text, environ={})
    for secret in (
        "abcdefghijklmnop12",
        "sk-ant-ABCDEFGHIJKLMNOPQRST",
        "hunter2pass",
        "XYZ12345",
        "ghp_ABCDEFGHIJKLMNOPQRSTUV",
    ):
        assert secret not in out
    assert "postgresql://u:***@db:5432/x" in out


def test_secret_env_values_are_masked() -> None:
    out = redact(
        "error: my-provider-key-value rejected", environ={"MY_API_KEY": "my-provider-key-value"}
    )
    assert "my-provider-key-value" not in out


def test_plain_text_is_unchanged() -> None:
    text = "agent exited with code 1: Traceback ... ValueError: order not found"
    assert redact(text, environ={"PATH": "/usr/bin:/bin"}) == text


def test_a_url_password_with_slash_or_at_is_masked() -> None:
    """Audit, 9 Dec 2026: "u:pa/ss@h" and "u:p@ss@h" used to leak part or all of it."""
    for url, secret in (
        ("postgresql://u:pa/ss@h/db", "pa/ss"),
        ("postgresql://u:p@ss@h:5432/db", "p@ss"),
        ("redis://:s3cr/et+x@cache:6379", "s3cr/et+x"),
    ):
        out = redact(f"connect failed: {url} refused", environ={})
        assert secret not in out, out
        assert ":***@" in out


def test_a_url_without_a_password_is_unchanged() -> None:
    for text in (
        "GET http://127.0.0.1:8765/mcp?x=1 failed; see https://example.com/a@b",
        # A port is not a password, even with an "@" later in the path (review, 9 Dec).
        "GET http://localhost:8000/users/bob@example.com/profile 404",
        "see http://127.0.0.1:8765/mcp/a@b failed",
        '{"url":"http://h:8080/a","email":"a@b.com"}',
    ):
        assert redact(text, environ={}) == text, text


def test_redaction_stays_fast_on_long_lines() -> None:
    """Review, 9 Dec 2026: an unbounded URL pattern took minutes on 200 KB."""
    import time

    for text in ("a://:" * 40_000, 'password: "' * 20_000, "-----BEGIN PRIVATE KEY-----" * 8_000):
        start = time.perf_counter()
        redact(text, environ={})
        assert time.perf_counter() - start < 2.0


def test_more_secret_forms_are_masked() -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    text = (
        f"token {jwt} hf_ABCDEFGHIJKLMNOPQRSTUVWX "
        'password: "my secret pass" '
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY----- done"
    )
    out = redact(text, environ={})
    for secret in (jwt, "hf_ABCDEFGHIJKLMNOPQRSTUVWX", "secret pass", "MIIEvQIBADANBg"):
        assert secret not in out, out
    assert out.endswith(" done")
