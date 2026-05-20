"""Layered v1 configuration and local doctor primitives."""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

import yaml

from loki_sentinel.constants import get_config_path, get_loki_sentinel_home
from loki_sentinel.redaction import redact_value

REQUIRED_ENV_KEYS = (
    "LOKI_SENTINEL_MODEL",
    "GRAFANA_URL",
    "GRAFANA_API_KEY",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
)

DEFAULT_EXCLUDES = (".git/**", "node_modules/**", ".venv/**", "dist/**", "build/**")


@dataclass(slots=True)
class ModelConfig:
    provider: str = "litellm"
    model: str = ""
    api_base: str | None = None
    litellm_api_key: str = ""
    provider_keys: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class GrafanaConfig:
    url: str = ""
    api_key: str = ""
    loki_datasource_uid: str = ""
    loki_datasource_name: str | None = None


@dataclass(slots=True)
class FeishuConfig:
    app_id: str = ""
    app_secret: str = ""
    domain: str = "feishu"
    bot_open_id: str = ""
    bot_user_id: str = ""
    bot_name: str = ""
    allowed_users: list[str] = field(default_factory=list)
    allowed_chats: list[str] = field(default_factory=list)


@dataclass(slots=True)
class GatewayConfig:
    service_name: str = "loki-sentinel-gateway"
    pid_file: str = "gateway.pid"
    status_file: str = "gateway-status.json"


@dataclass(slots=True)
class LimitsConfig:
    max_tool_iterations: int = 5
    http_timeout_seconds: int = 15
    max_response_chars: int = 20_000
    max_log_lines: int = 100


@dataclass(slots=True)
class ServiceConfig:
    log_level: str = "INFO"
    log_file: str = ""


@dataclass(slots=True)
class SignalRuleConfig:
    severity_fields: list[str] = field(default_factory=list)
    severity_values: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    regex: list[str] = field(default_factory=list)
    field_aliases: dict[str, list[str]] = field(default_factory=dict)
    field_rules: dict[str, str] = field(default_factory=dict)
    trigger_code_search: bool = False
    min_occurrences: int | None = None
    window: str | None = None
    max_log_samples: int | None = None


@dataclass(slots=True)
class SignalExtractionConfig:
    default_window: str = "10m"
    max_log_samples: int = 20
    thresholds: dict[str, str | int | float | bool] = field(
        default_factory=lambda: {"min_occurrences": 1, "min_confidence": "high"}
    )
    error_types: dict[str, SignalRuleConfig] = field(default_factory=dict)


@dataclass(slots=True)
class CodebaseConfig:
    name: str = ""
    path: str = ""
    services: list[str] = field(default_factory=list)
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))


@dataclass(slots=True)
class CodeInvestigationConfig:
    enabled: bool = True
    max_search_results: int = 20
    max_file_bytes: int = 200_000
    max_read_lines: int = 240
    show_absolute_paths: bool = False


@dataclass(slots=True)
class LokiSentinelConfig:
    model: ModelConfig = field(default_factory=ModelConfig)
    grafana: GrafanaConfig = field(default_factory=GrafanaConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    service: ServiceConfig = field(default_factory=ServiceConfig)
    signal_extraction: SignalExtractionConfig = field(default_factory=SignalExtractionConfig)
    codebases: list[CodebaseConfig] = field(default_factory=list)
    code_investigation: CodeInvestigationConfig = field(default_factory=CodeInvestigationConfig)


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    ok: bool
    message: str
    detail: str = ""


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _unwrap_optional(field_type: Any) -> Any:
    origin = get_origin(field_type)
    if origin in (UnionType, Union):
        args = [arg for arg in get_args(field_type) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return field_type


def _coerce_value(field_type: Any, value: Any) -> Any:
    field_type = _unwrap_optional(field_type)
    origin = get_origin(field_type)
    args = get_args(field_type)
    if is_dataclass(field_type) and isinstance(value, Mapping):
        return _dataclass_from_dict(field_type, value)
    if origin is list and args and is_dataclass(args[0]) and isinstance(value, list):
        return [
            _dataclass_from_dict(args[0], item) if isinstance(item, Mapping) else item
            for item in value
        ]
    if origin is dict and len(args) == 2 and is_dataclass(args[1]) and isinstance(value, Mapping):
        return {
            str(key): _dataclass_from_dict(args[1], item) if isinstance(item, Mapping) else item
            for key, item in value.items()
        }
    return value


def _dataclass_from_dict(cls: type, data: Mapping[str, Any]):
    kwargs = {}
    type_hints = get_type_hints(cls)
    defaults = cls()
    for item in fields(cls):
        value = data.get(item.name)
        raw_value = getattr(defaults, item.name) if value is None else value
        kwargs[item.name] = _coerce_value(type_hints.get(item.name, item.type), raw_value)
    return cls(**kwargs)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, Mapping):
        raise ValueError(f"Config file must contain a mapping: {path}")
    return dict(loaded)


def _comma_list(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _path_list(value: str) -> list[str]:
    separator = os.pathsep if os.pathsep in value else ","
    return [part.strip() for part in value.split(separator) if part.strip()]


def _env_overrides(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    out: dict[str, Any] = {}
    mapping = {
        "LOKI_SENTINEL_MODEL": ("model", "model", str),
        "LOKI_SENTINEL_LITELLM_API_BASE": ("model", "api_base", str),
        "LOKI_SENTINEL_LITELLM_API_KEY": ("model", "litellm_api_key", str),
        "GRAFANA_URL": ("grafana", "url", str),
        "GRAFANA_API_KEY": ("grafana", "api_key", str),
        "GRAFANA_LOKI_DATASOURCE_UID": ("grafana", "loki_datasource_uid", str),
        "GRAFANA_LOKI_DATASOURCE_NAME": ("grafana", "loki_datasource_name", str),
        "FEISHU_APP_ID": ("feishu", "app_id", str),
        "FEISHU_APP_SECRET": ("feishu", "app_secret", str),
        "FEISHU_DOMAIN": ("feishu", "domain", str),
        "FEISHU_BOT_OPEN_ID": ("feishu", "bot_open_id", str),
        "FEISHU_BOT_USER_ID": ("feishu", "bot_user_id", str),
        "FEISHU_BOT_NAME": ("feishu", "bot_name", str),
        "FEISHU_ALLOWED_USERS": ("feishu", "allowed_users", _comma_list),
        "FEISHU_ALLOWED_CHATS": ("feishu", "allowed_chats", _comma_list),
        "MAX_LOG_LINES": ("limits", "max_log_lines", int),
        "LOKI_SENTINEL_MAX_TOOL_ITERATIONS": ("limits", "max_tool_iterations", int),
        "LOKI_SENTINEL_HTTP_TIMEOUT_SECONDS": ("limits", "http_timeout_seconds", int),
        "LOKI_SENTINEL_MAX_RESPONSE_CHARS": ("limits", "max_response_chars", int),
    }
    for env_key, (section, key, converter) in mapping.items():
        if env_key in env:
            out.setdefault(section, {})[key] = converter(env[env_key])
    provider_keys = {
        key: value
        for key, value in env.items()
        if key.endswith("_API_KEY") and key not in {"GRAFANA_API_KEY"}
    }
    if provider_keys:
        out.setdefault("model", {})["provider_keys"] = provider_keys
    if "CODEBASE_ROOTS" in env:
        out["codebases"] = [
            {"name": f"codebase-{index}", "path": root}
            for index, root in enumerate(_path_list(env["CODEBASE_ROOTS"]), start=1)
        ]
    return out


def load_config(
    overrides: Mapping[str, Any] | None = None,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LokiSentinelConfig:
    """Load config with precedence defaults < file < env < explicit overrides."""
    data = asdict(LokiSentinelConfig())
    data = _deep_merge(data, _load_yaml(get_config_path(home or get_loki_sentinel_home())))
    data = _deep_merge(data, _env_overrides(env))
    if overrides:
        data = _deep_merge(data, overrides)
    return _dataclass_from_dict(LokiSentinelConfig, data)


def config_to_dict(config: LokiSentinelConfig, *, redact: bool = False) -> dict[str, Any]:
    data = asdict(config)
    return redact_value(data) if redact else data


def missing_required_keys(config: LokiSentinelConfig) -> list[str]:
    values = {
        "LOKI_SENTINEL_MODEL": config.model.model,
        "GRAFANA_URL": config.grafana.url,
        "GRAFANA_API_KEY": config.grafana.api_key,
        "FEISHU_APP_ID": config.feishu.app_id,
        "FEISHU_APP_SECRET": config.feishu.app_secret,
    }
    return [key for key in REQUIRED_ENV_KEYS if not values[key]]


def check_config_presence(home: Path | None = None) -> CheckResult:
    path = get_config_path(home or get_loki_sentinel_home())
    return CheckResult(
        "config_presence",
        path.exists(),
        "config.yaml exists" if path.exists() else "config.yaml missing",
        str(path),
    )


def check_dependency_importable(module: str) -> CheckResult:
    ok = importlib.util.find_spec(module) is not None
    return CheckResult(
        "dependency_importable",
        ok,
        f"{module} importable" if ok else f"{module} missing",
        module,
    )


def check_codebase_allowlist(codebases: list[CodebaseConfig]) -> CheckResult:
    problems: list[str] = []
    seen_names: set[str] = set()
    duplicate_names: set[str] = set()
    for codebase in codebases:
        if codebase.name in seen_names:
            duplicate_names.add(codebase.name)
        seen_names.add(codebase.name)
        root = Path(codebase.path).expanduser()
        if not root.exists():
            problems.append(f"missing root: {codebase.name}={root}")
        elif not root.is_dir():
            problems.append(f"not a directory: {codebase.name}={root}")
    for name in sorted(duplicate_names):
        problems.append(f"duplicate name: {name}")
    return CheckResult(
        "codebase_allowlist",
        not problems,
        "all codebase roots are valid" if not problems else "invalid codebase allowlist",
        "; ".join(problems),
    )


def check_path_writable(path: str | Path) -> CheckResult:
    target = Path(path).expanduser()
    parent = target if target.exists() and target.is_dir() else target.parent
    ok = parent.exists() and os.access(parent, os.W_OK)
    return CheckResult(
        "path_writable",
        ok,
        "path is writable" if ok else "path is not writable",
        str(target),
    )
