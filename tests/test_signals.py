import json

import yaml

from loki_sentinel.config import SignalExtractionConfig, SignalRuleConfig, load_config
from loki_sentinel.signals import build_code_search_query, extract_signals, triggered_findings


def _loki_tool_result(*lines: str, labels: dict[str, str] | None = None) -> dict[str, str]:
    values = [[str(index), line] for index, line in enumerate(lines, start=1)]
    return {
        "name": "loki_query_range",
        "content": json.dumps(
            {
                "ok": True,
                "data": {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "stream": labels or {"app": "payment", "level": "error"},
                                "values": values,
                            }
                        ]
                    },
                },
            },
            ensure_ascii=False,
        ),
    }


def test_signal_rules_are_loaded_from_config(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "signal_extraction": {
                    "max_log_samples": 1,
                    "error_types": {
                        "custom_payment_failure": {
                            "keywords": ["CustomExploded"],
                            "field_aliases": {"trace": ["trace_id", "traceId"]},
                            "field_rules": {"trace": "/trace-/"},
                            "trigger_code_search": True,
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(home=home, env={})

    findings = extract_signals(
        _loki_tool_result(
            json.dumps(
                {"message": "CustomExploded in payment", "traceId": "trace-123"},
                ensure_ascii=False,
            )
        ),
        cfg.signal_extraction,
    )

    assert [finding.rule_name for finding in findings] == ["custom_payment_failure"]
    finding = findings[0]
    assert finding.matched_keywords == ["CustomExploded"]
    assert finding.field_rule_matches == {"trace": ["trace-123"]}
    assert finding.trigger_code_search is True
    assert len(finding.samples) == 1


def test_error_signal_triggers_code_search() -> None:
    cfg = SignalExtractionConfig(
        thresholds={"min_occurrences": 1, "min_confidence": "high"},
        error_types={
            "application_exception": SignalRuleConfig(
                severity_fields=["level"],
                severity_values=["error"],
                regex=["(?P<exception>PaymentTimeoutError)"],
                trigger_code_search=True,
            )
        },
    )

    findings = extract_signals(
        _loki_tool_result('{"level":"error","message":"PaymentTimeoutError: down"}'),
        cfg,
    )

    assert len(findings) == 1
    assert findings[0].confidence == "high"
    assert triggered_findings(findings) == findings
    assert build_code_search_query(findings[0]) == "PaymentTimeoutError"


def test_non_error_signal_does_not_trigger_code_search() -> None:
    cfg = SignalExtractionConfig(
        error_types={
            "slow_warning": SignalRuleConfig(
                severity_fields=["level"],
                severity_values=["warning"],
                keywords=["slow query"],
                trigger_code_search=False,
            )
        },
    )

    findings = extract_signals(
        _loki_tool_result(
            '{"level":"warning","message":"slow query finished"}',
            labels={"app": "payment", "level": "warning"},
        ),
        cfg,
    )

    assert len(findings) == 1
    assert findings[0].trigger_code_search is False
    assert triggered_findings(findings) == []
