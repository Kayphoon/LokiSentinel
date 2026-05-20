from loki_sentinel.config import (
    CodebaseConfig,
    LokiSentinelConfig,
    SignalExtractionConfig,
    SignalRuleConfig,
)
from loki_sentinel.prompt import RESPONSE_CONTRACT_LABELS, PromptBuilder


def test_prompt_excludes_mcp_prometheus_and_grafana_crud() -> None:
    prompt = PromptBuilder(LokiSentinelConfig()).render().lower()

    assert "mcp" not in prompt
    assert "prometheus" not in prompt
    assert "grafana" not in prompt
    assert "crud" not in prompt
    assert "create dashboard" not in prompt


def test_prompt_builder_renders_signal_policy_from_config() -> None:
    cfg = LokiSentinelConfig(
        signal_extraction=SignalExtractionConfig(
            default_window="15m",
            max_log_samples=30,
            thresholds={"min_occurrences": 2, "min_confidence": "medium"},
            error_types={
                "http_5xx": SignalRuleConfig(
                    severity_fields=["level"],
                    severity_values=["error", "fatal"],
                    keywords=[" 500 ", " 502 "],
                    regex=["trace_id=(?P<trace_id>[A-Za-z0-9-]+)"],
                    field_rules={"status_code": ">=500"},
                    trigger_code_search=True,
                    window="5m",
                )
            },
        )
    )

    prompt = PromptBuilder(cfg).render()

    assert "## signal extraction policy" in prompt
    assert "default_window: 15m" in prompt
    assert '"min_occurrences": 2' in prompt
    assert "http_5xx" in prompt
    assert "status_code" in prompt
    assert "trigger_code_search" in prompt
    assert "trace_id" in prompt


def test_prompt_builder_lists_codebase_names_without_secret_paths(tmp_path) -> None:
    secret_root = tmp_path / "secret-payment-service"
    secret_root.mkdir()
    cfg = LokiSentinelConfig(
        codebases=[
            CodebaseConfig(
                name="payment-service",
                path=str(secret_root),
                services=["payment", "pay-api"],
            )
        ]
    )

    prompt = PromptBuilder(cfg).render()

    assert "payment-service" in prompt
    assert "payment" in prompt
    assert "pay-api" in prompt
    assert str(secret_root) not in prompt
    assert "secret-payment-service" not in prompt


def test_prompt_builder_is_deterministic() -> None:
    cfg = LokiSentinelConfig(
        signal_extraction=SignalExtractionConfig(
            thresholds={"z": 2, "a": 1},
            error_types={
                "z_error": SignalRuleConfig(keywords=["z"]),
                "a_error": SignalRuleConfig(keywords=["a"]),
            },
        ),
        codebases=[CodebaseConfig(name="api", path="/secret/api", services=["api"])],
    )
    messages = [{"role": "user", "content": "TOKEN=super-secret 查 api"}]

    first = PromptBuilder(
        cfg, session_source={"chat_id": "c1", "platform": "feishu"}, recent_messages=messages
    ).render()
    second = PromptBuilder(
        cfg, session_source={"chat_id": "c1", "platform": "feishu"}, recent_messages=messages
    ).render()

    assert first == second
    assert "TOKEN=***REDACTED***" in first
    assert (
        first.index("## identity")
        < first.index("## scope boundaries")
        < first.index("## runtime context")
    )
    for label in RESPONSE_CONTRACT_LABELS:
        assert label in first
