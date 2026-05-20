import yaml

from loki_sentinel.config import (
    CodebaseConfig,
    check_codebase_allowlist,
    config_to_dict,
    load_config,
    missing_required_keys,
)
from loki_sentinel.constants import get_loki_sentinel_home


def test_config_precedence_env_over_file(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump({"grafana": {"url": "file"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("LOKI_SENTINEL_HOME", str(home))
    monkeypatch.setenv("GRAFANA_URL", "env")
    monkeypatch.setenv("GRAFANA_LOKI_DATASOURCE_UID", "env-uid")

    cfg = load_config({"grafana": {"url": "cli"}})

    assert get_loki_sentinel_home() == home
    assert cfg.grafana.url == "cli"
    env_cfg = load_config(
        home=home,
        env={"GRAFANA_URL": "env", "GRAFANA_LOKI_DATASOURCE_UID": "uid"},
    )
    assert env_cfg.grafana.url == "env"
    assert env_cfg.grafana.loki_datasource_uid == "uid"


def test_config_show_masks_secrets() -> None:
    cfg = load_config(
        {
            "grafana": {"api_key": "grafana-secret"},
            "feishu": {"app_secret": "feishu-secret"},
            "model": {
                "litellm_api_key": "model-secret",
                "provider_keys": {"OPENAI_API_KEY": "openai-secret"},
            },
        },
        env={},
    )

    shown = config_to_dict(cfg, redact=True)

    assert shown["grafana"]["api_key"] == "***REDACTED***"
    assert shown["feishu"]["app_secret"] == "***REDACTED***"
    assert shown["model"]["litellm_api_key"] == "***REDACTED***"
    assert shown["model"]["provider_keys"]["OPENAI_API_KEY"] == "***REDACTED***"


def test_missing_required_keys_reported_together() -> None:
    missing = missing_required_keys(load_config(env={}))

    assert missing == [
        "LOKI_SENTINEL_MODEL",
        "GRAFANA_URL",
        "GRAFANA_API_KEY",
        "FEISHU_APP_ID",
        "FEISHU_APP_SECRET",
    ]


def test_codebase_allowlist_paths_are_validated(tmp_path) -> None:
    file_root = tmp_path / "file.py"
    file_root.write_text("x", encoding="utf-8")
    cfg = [
        CodebaseConfig(name="ok", path=str(tmp_path)),
        CodebaseConfig(name="missing", path=str(tmp_path / "missing")),
        CodebaseConfig(name="file", path=str(file_root)),
        CodebaseConfig(name="ok", path=str(tmp_path)),
    ]

    result = check_codebase_allowlist(cfg)

    assert result.ok is False
    assert "missing root: missing=" in result.detail
    assert "not a directory: file=" in result.detail
    assert "duplicate name: ok" in result.detail


def test_signal_extraction_config_schema_loads_error_types_thresholds_and_regex(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "signal_extraction": {
                    "default_window": "15m",
                    "max_log_samples": 30,
                    "thresholds": {"min_occurrences": 2, "min_confidence": "medium"},
                    "error_types": {
                        "application_exception": {
                            "severity_fields": ["level", "severity", "log.level"],
                            "severity_values": ["error", "fatal", "critical"],
                            "keywords": ["Exception", "Traceback", "panic", "stack trace"],
                            "regex": [
                                "(?P<exception>[A-Za-z0-9_.]+Exception)",
                                "trace[_-]?id[=: ](?P<trace_id>[A-Za-z0-9-]+)",
                            ],
                            "field_aliases": {"trace": ["trace_id", "traceId"]},
                            "field_rules": {"component": "api"},
                            "trigger_code_search": True,
                            "min_occurrences": 3,
                            "window": "5m",
                            "max_log_samples": 10,
                        },
                        "http_5xx": {
                            "field_rules": {"status_code": ">=500"},
                            "keywords": [" 500 ", " 502 ", " 503 ", " 504 "],
                            "trigger_code_search": True,
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(home=home, env={})

    assert cfg.signal_extraction.default_window == "15m"
    assert cfg.signal_extraction.max_log_samples == 30
    assert cfg.signal_extraction.thresholds == {"min_occurrences": 2, "min_confidence": "medium"}
    rule = cfg.signal_extraction.error_types["application_exception"]
    assert rule.severity_fields == ["level", "severity", "log.level"]
    assert rule.severity_values == ["error", "fatal", "critical"]
    assert rule.keywords == ["Exception", "Traceback", "panic", "stack trace"]
    assert rule.regex == [
        "(?P<exception>[A-Za-z0-9_.]+Exception)",
        "trace[_-]?id[=: ](?P<trace_id>[A-Za-z0-9-]+)",
    ]
    assert rule.field_aliases == {"trace": ["trace_id", "traceId"]}
    assert rule.field_rules == {"component": "api"}
    assert rule.trigger_code_search is True
    assert rule.min_occurrences == 3
    assert rule.window == "5m"
    assert rule.max_log_samples == 10
    assert cfg.signal_extraction.error_types["http_5xx"].field_rules == {"status_code": ">=500"}


def test_code_investigation_config_defaults_are_safe() -> None:
    cfg = load_config(env={})

    assert cfg.code_investigation.enabled is True
    assert cfg.code_investigation.show_absolute_paths is False
    assert cfg.code_investigation.max_search_results <= 100
    assert cfg.code_investigation.max_file_bytes <= 500_000
    assert cfg.code_investigation.max_read_lines <= 500


def test_v1_config_schema_loads_codebases_and_plan_keys(tmp_path) -> None:
    service_root = tmp_path / "payment-service"
    service_root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {"provider": "litellm", "model": "openai/gpt-4.1-mini", "api_base": None},
                "grafana": {
                    "url": "https://grafana.example.test",
                    "api_key": "${GRAFANA_API_KEY}",
                    "loki_datasource_uid": "loki-test",
                    "loki_datasource_name": None,
                },
                "feishu": {
                    "app_id": "${FEISHU_APP_ID}",
                    "app_secret": "${FEISHU_APP_SECRET}",
                    "domain": "feishu",
                    "bot_open_id": "ou_bot_001",
                    "bot_user_id": "u_bot_001",
                    "bot_name": "LokiSentinel",
                    "allowed_users": ["u1"],
                    "allowed_chats": ["c1"],
                },
                "gateway": {
                    "service_name": "loki-sentinel-gateway",
                    "pid_file": "gateway.pid",
                    "status_file": "gateway-status.json",
                },
                "limits": {
                    "max_tool_iterations": 5,
                    "http_timeout_seconds": 15,
                    "max_response_chars": 20000,
                    "max_log_lines": 100,
                },
                "codebases": [
                    {
                        "name": "payment-service",
                        "path": str(service_root),
                        "services": ["payment", "pay-api"],
                        "include": ["src/**", "app/**"],
                        "exclude": [".git/**", "node_modules/**"],
                    }
                ],
                "code_investigation": {
                    "enabled": True,
                    "max_search_results": 20,
                    "max_file_bytes": 200000,
                    "max_read_lines": 240,
                    "show_absolute_paths": False,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(home=home, env={})

    assert cfg.model.api_base is None
    assert cfg.grafana.loki_datasource_uid == "loki-test"
    assert cfg.feishu.bot_open_id == "ou_bot_001"
    assert cfg.feishu.bot_user_id == "u_bot_001"
    assert cfg.feishu.bot_name == "LokiSentinel"
    assert cfg.feishu.allowed_users == ["u1"]
    assert cfg.feishu.allowed_chats == ["c1"]
    assert cfg.gateway.service_name == "loki-sentinel-gateway"
    assert cfg.limits.max_tool_iterations == 5
    assert cfg.codebases[0].name == "payment-service"
    assert cfg.codebases[0].services == ["payment", "pay-api"]
    assert cfg.code_investigation.max_read_lines == 240


def test_env_maps_plan_names_and_codebase_roots(tmp_path) -> None:
    root_one = tmp_path / "one"
    root_two = tmp_path / "two"
    root_one.mkdir()
    root_two.mkdir()
    cfg = load_config(
        env={
            "LOKI_SENTINEL_MODEL": "openai/gpt-4.1-mini",
            "LOKI_SENTINEL_LITELLM_API_BASE": "https://litellm.test",
            "LOKI_SENTINEL_LITELLM_API_KEY": "litellm-secret",
            "OPENAI_API_KEY": "openai-secret",
            "ANTHROPIC_API_KEY": "anthropic-secret",
            "GRAFANA_URL": "https://grafana.test",
            "GRAFANA_API_KEY": "grafana-secret",
            "GRAFANA_LOKI_DATASOURCE_UID": "loki-uid",
            "GRAFANA_LOKI_DATASOURCE_NAME": "Loki",
            "FEISHU_APP_ID": "app-id",
            "FEISHU_APP_SECRET": "feishu-secret",
            "FEISHU_DOMAIN": "feishu",
            "FEISHU_BOT_OPEN_ID": "ou_bot_env",
            "FEISHU_BOT_USER_ID": "u_bot_env",
            "FEISHU_BOT_NAME": "Env Bot",
            "FEISHU_ALLOWED_USERS": "u1, u2",
            "FEISHU_ALLOWED_CHATS": "c1,c2",
            "CODEBASE_ROOTS": f"{root_one}{__import__('os').pathsep}{root_two}",
            "MAX_LOG_LINES": "321",
            "LOKI_SENTINEL_MAX_TOOL_ITERATIONS": "7",
            "LOKI_SENTINEL_HTTP_TIMEOUT_SECONDS": "22",
            "LOKI_SENTINEL_MAX_RESPONSE_CHARS": "12345",
        }
    )

    assert cfg.model.api_base == "https://litellm.test"
    assert cfg.model.provider_keys["OPENAI_API_KEY"] == "openai-secret"
    assert cfg.model.provider_keys["ANTHROPIC_API_KEY"] == "anthropic-secret"
    assert cfg.grafana.loki_datasource_uid == "loki-uid"
    assert cfg.grafana.loki_datasource_name == "Loki"
    assert cfg.feishu.bot_open_id == "ou_bot_env"
    assert cfg.feishu.bot_user_id == "u_bot_env"
    assert cfg.feishu.bot_name == "Env Bot"
    assert cfg.feishu.allowed_users == ["u1", "u2"]
    assert cfg.feishu.allowed_chats == ["c1", "c2"]
    assert [entry.name for entry in cfg.codebases] == ["codebase-1", "codebase-2"]
    assert [entry.path for entry in cfg.codebases] == [str(root_one), str(root_two)]
    assert cfg.limits.max_log_lines == 321
    assert cfg.limits.max_tool_iterations == 7
    assert cfg.limits.http_timeout_seconds == 22
    assert cfg.limits.max_response_chars == 12345
