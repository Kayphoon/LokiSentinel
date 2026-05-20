"""Model-callable Loki tool schemas and dispatch helpers."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from loki_sentinel.config import LokiSentinelConfig, load_config
from loki_sentinel.grafana_loki import GrafanaLokiClient, LokiClientError
from loki_sentinel.redaction import redact_text, redact_value

LOKI_TOOL_NAMES = ("loki_query", "loki_query_range", "loki_labels", "loki_label_values")

LOKI_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "loki_query": {
        "type": "function",
        "function": {
            "name": "loki_query",
            "description": "Run an instant Loki LogQL query through the configured Grafana proxy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "LogQL query string."},
                    "time": {
                        "type": "string",
                        "description": (
                            "Optional Grafana time such as now, now-15m, ISO time, or Unix time."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum log lines to request; capped by config limits.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["backward", "forward"],
                        "description": "Loki query direction.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    "loki_query_range": {
        "type": "function",
        "function": {
            "name": "loki_query_range",
            "description": "Run a Loki LogQL range query through the configured Grafana proxy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "LogQL query string."},
                    "start": {
                        "type": "string",
                        "description": (
                            "Optional start time; defaults to now-1h when no range is supplied."
                        ),
                    },
                    "end": {
                        "type": "string",
                        "description": "Optional end time; defaults to now when start is supplied.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum log lines to request; capped by config limits.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["backward", "forward"],
                        "description": "Loki query direction.",
                    },
                    "step": {
                        "type": "string",
                        "description": "Optional Loki query step, such as 30s or 1m.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    "loki_labels": {
        "type": "function",
        "function": {
            "name": "loki_labels",
            "description": "List Loki label names through the configured Grafana proxy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "Optional start time."},
                    "end": {"type": "string", "description": "Optional end time."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    "loki_label_values": {
        "type": "function",
        "function": {
            "name": "loki_label_values",
            "description": "List values for one Loki label through the configured Grafana proxy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Label name, for example app."},
                    "start": {"type": "string", "description": "Optional start time."},
                    "end": {"type": "string", "description": "Optional end time."},
                },
                "required": ["label"],
                "additionalProperties": False,
            },
        },
    },
}


def get_loki_tool_definitions() -> list[dict[str, Any]]:
    """Return OpenAI/LiteLLM-compatible Loki function schemas."""

    return [copy.deepcopy(LOKI_TOOL_DEFINITIONS[name]) for name in LOKI_TOOL_NAMES]


def dispatch_loki_tool(
    name: str,
    args: Mapping[str, Any] | str | None,
    *,
    config: LokiSentinelConfig | None = None,
    client: Any | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> str:
    """Validate/coerce args, execute a Loki tool, and return a JSON string."""

    if name not in LOKI_TOOL_NAMES:
        return tool_error("unknown_tool", f"Unknown tool: {name}")

    try:
        coerced_args = coerce_tool_args(name, args)
        loki_client = client or (
            client_factory() if client_factory else _client_from_config(config)
        )
        result = _call_client(loki_client, name, coerced_args)
        return tool_result(result)
    except LokiClientError as exc:
        return tool_error(exc.code, exc.message, **_client_error_extra(exc))
    except ValueError as exc:
        return tool_error("invalid_args", str(exc))
    except Exception as exc:  # pragma: no cover - defensive safety for model calls
        return tool_error(
            "tool_execution_failed",
            f"Tool execution failed: {type(exc).__name__}: {redact_text(exc)}",
        )


def coerce_tool_args(name: str, args: Mapping[str, Any] | str | None) -> dict[str, Any]:
    """Validate tool args against the registered schema and coerce safe scalar types."""

    normalized = _normalize_args(args)
    schema = LOKI_TOOL_DEFINITIONS[name]["function"]["parameters"]
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))

    missing = sorted(
        item for item in required if item not in normalized or normalized[item] is None
    )
    if missing:
        raise ValueError(f"Missing required argument(s): {', '.join(missing)}")

    unknown = sorted(set(normalized) - set(properties))
    if unknown:
        raise ValueError(f"Unknown argument(s): {', '.join(unknown)}")

    coerced: dict[str, Any] = {}
    for key, value in normalized.items():
        if value is None:
            continue
        property_schema = properties[key]
        coerced_value = _coerce_value(value, property_schema.get("type"))
        _validate_value(key, coerced_value, property_schema)
        coerced[key] = coerced_value

    return coerced


def tool_result(data: Any) -> str:
    """Serialize a successful tool result as a JSON string."""

    return json.dumps({"ok": True, "data": data}, ensure_ascii=False)


def tool_error(code: str, message: str, **extra: Any) -> str:
    """Serialize a structured, token-safe tool error as a JSON string."""

    error = {"code": code, "message": redact_text(message)}
    if extra:
        error.update(redact_value(extra))
    return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def _normalize_args(args: Mapping[str, Any] | str | None) -> dict[str, Any]:
    if args is None:
        return {}
    if isinstance(args, str):
        try:
            loaded = json.loads(args)
        except json.JSONDecodeError as exc:
            raise ValueError("Tool arguments must be a JSON object string") from exc
        if not isinstance(loaded, dict):
            raise ValueError("Tool arguments must be a JSON object")
        return dict(loaded)
    if not isinstance(args, Mapping):
        raise ValueError("Tool arguments must be an object")
    return dict(args)


def _coerce_value(value: Any, expected_type: Any) -> Any:
    if expected_type == "integer" and isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            return int(stripped)
    return value


def _validate_value(key: str, value: Any, schema: Mapping[str, Any]) -> None:
    expected_type = schema.get("type")
    if expected_type == "string" and not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    if expected_type == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
        raise ValueError(f"{key} must be an integer")
    if schema.get("minimum") is not None and value < schema["minimum"]:
        raise ValueError(f"{key} must be at least {schema['minimum']}")
    if schema.get("enum") and value not in schema["enum"]:
        allowed = ", ".join(schema["enum"])
        raise ValueError(f"{key} must be one of: {allowed}")
    if expected_type == "string" and key in {"query", "label"} and not value.strip():
        raise ValueError(f"{key} must be a non-empty string")


def _client_from_config(config: LokiSentinelConfig | None) -> GrafanaLokiClient:
    config = config or load_config()
    return GrafanaLokiClient.from_config(config)


def _call_client(client: Any, name: str, args: dict[str, Any]) -> Any:
    if name == "loki_query":
        return client.query(**args)
    if name == "loki_query_range":
        return client.query_range(**args)
    if name == "loki_labels":
        return client.labels(**args)
    if name == "loki_label_values":
        return client.label_values(**args)
    raise ValueError(f"Unknown Loki tool: {name}")


def _client_error_extra(exc: LokiClientError) -> dict[str, Any]:
    payload = exc.to_dict()
    return {key: value for key, value in payload.items() if key not in {"code", "message"}}
