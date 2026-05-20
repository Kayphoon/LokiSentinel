from loki_sentinel.redaction import redact_text, redact_value


def test_redacts_named_secrets_and_bearer_tokens() -> None:
    text = "FEISHU_APP_SECRET=s1 GRAFANA_API_KEY=g1 Authorization: Bearer abc.def OPENAI_API_KEY=o1"

    redacted = redact_text(text)

    assert "s1" not in redacted
    assert "g1" not in redacted
    assert "abc.def" not in redacted
    assert "o1" not in redacted
    assert "Authorization: Bearer ***REDACTED***" in redacted
    assert redacted.count("***REDACTED***") >= 4


def test_redact_value_recurses_through_config_shapes() -> None:
    redacted = redact_value({"model": {"provider_keys": {"ANTHROPIC_API_KEY": "secret"}}})

    assert redacted["model"]["provider_keys"]["ANTHROPIC_API_KEY"] == "***REDACTED***"
