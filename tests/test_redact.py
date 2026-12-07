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
