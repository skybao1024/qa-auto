from qa_auto.security.redaction import REDACTED, redact, redact_text


def test_redacts_headers_and_nested_tokens() -> None:
    value = {
        "Authorization": "Bearer super.secret-value",
        "nested": {"refresh_token": "refresh-value"},
        "safe": "keep",
    }

    redacted = redact(value)

    assert redacted["Authorization"] == REDACTED
    assert redacted["nested"]["refresh_token"] == REDACTED
    assert redacted["safe"] == "keep"


def test_redacts_bearer_and_query_secret_in_text() -> None:
    text = "Authorization: Bearer abc.def? client_secret=secret&code=temporary"

    result = redact_text(text)

    assert "abc.def" not in result
    assert "=secret" not in result
    assert "=temporary" not in result


def test_redacts_basic_api_key_session_and_prefixed_secret_forms() -> None:
    text = (
        "Proxy-Authorization: Basic dXNlcjpwYXNzd29yZA==\n"
        "X-Api-Key: example-api-key-value\n"
        "url?api_key=query-secret&id_token=id-secret "
        "session_token=browser-secret private_key=signing-secret"
    )

    result = redact_text(text)

    for secret in (
        "dXNlcjpwYXNzd29yZA==",
        "example-api-key-value",
        "query-secret",
        "id-secret",
        "browser-secret",
        "signing-secret",
    ):
        assert secret not in result
    redacted = redact({"X-Api-Key": "value", "session_token": "value"})
    assert redacted == {"X-Api-Key": REDACTED, "session_token": REDACTED}
