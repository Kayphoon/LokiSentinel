"""Admin CLI for LokiSentinel."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

import yaml

from loki_sentinel import config as config_module
from loki_sentinel.constants import HOME_ENV_VAR, get_config_path, get_loki_sentinel_home
from loki_sentinel.gateway import runner as gateway_runner
from loki_sentinel.gateway import service as gateway_service

_load_config = config_module.load_config
_config_to_dict = config_module.config_to_dict
_missing_required_keys = config_module.missing_required_keys
_check_config_presence = config_module.check_config_presence
_check_dependency_importable = config_module.check_dependency_importable
_check_codebase_allowlist = config_module.check_codebase_allowlist
_check_path_writable = config_module.check_path_writable
_run_foreground = gateway_runner.run_foreground
_healthcheck = gateway_runner.healthcheck
_service = gateway_service
_get_home = get_loki_sentinel_home
_get_config_path = get_config_path


@dataclass(frozen=True, slots=True)
class CliCheck:
    """Small rendering adapter for doctor checks."""

    name: str
    ok: bool
    message: str
    detail: str = ""


def build_parser() -> argparse.ArgumentParser:
    """Build the admin-only command parser."""

    parser = argparse.ArgumentParser(prog="loki-sentinel")
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup = subparsers.add_parser("setup", help="Run the interactive first-time setup wizard")
    setup.add_argument(
        "--manager",
        choices=("auto", "launchd", "systemd"),
        default="auto",
        help="Service manager to install when the wizard enables the gateway service",
    )
    setup.set_defaults(func=_handle_setup)

    config_parser = subparsers.add_parser("config", help="Manage LokiSentinel configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    config_init = config_subparsers.add_parser("init", help="Create a placeholder config file")
    config_init.add_argument(
        "--force", action="store_true", help="Overwrite an existing config file"
    )
    config_init.set_defaults(func=_handle_config_init)

    config_show = config_subparsers.add_parser("show", help="Show effective configuration")
    config_show.add_argument("--raw", action="store_true", help="Print unredacted secret values")
    config_show.set_defaults(func=_handle_config_show)

    config_set = config_subparsers.add_parser("set", help="Set a dotted config key")
    config_set.add_argument("key", metavar="KEY", help="Dotted config key, e.g. grafana.url")
    config_set.add_argument("value", metavar="VALUE", help="Value to write")
    config_set.set_defaults(func=_handle_config_set)

    doctor = subparsers.add_parser("doctor", help="Validate local configuration")
    doctor.set_defaults(func=_handle_doctor)

    healthcheck = subparsers.add_parser("healthcheck", help="Check gateway readiness")
    healthcheck.add_argument("--network", action="store_true", help="Include opt-in network checks")
    healthcheck.set_defaults(func=_handle_healthcheck)

    gateway = subparsers.add_parser("gateway", help="Manage the gateway service")
    gateway_subparsers = gateway.add_subparsers(dest="gateway_command", required=True)

    gateway_run = gateway_subparsers.add_parser("run", help="Run the gateway in the foreground")
    gateway_run.add_argument(
        "--replace", action="store_true", help="Replace an owned running gateway"
    )
    gateway_run.set_defaults(func=_handle_gateway_run)

    for command in ("start", "stop", "restart", "status", "install", "uninstall", "setup"):
        gateway_command = gateway_subparsers.add_parser(
            command,
            help=f"{command.capitalize()} the gateway service",
        )
        gateway_command.add_argument(
            "--manager",
            choices=("auto", "launchd", "systemd"),
            default="auto",
            help="Service manager to use",
        )
        gateway_command.set_defaults(func=_handle_gateway_service)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the admin CLI and return an integer exit code."""

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return _system_exit_code(exc)

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # pragma: no cover - defensive boundary for operator CLI
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _handle_config_init(args: argparse.Namespace) -> int:
    path = _get_config_path(_get_home())
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _dump_yaml(_placeholder_config())
    if args.force:
        path.write_text(content, encoding="utf-8")
    else:
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(content)
        except FileExistsError:
            print(f"config already exists: {path}", file=sys.stderr)
            return 1
    print(f"created config: {path}")
    return 0


def _handle_config_show(args: argparse.Namespace) -> int:
    config = _load_config()
    if args.raw:
        print("WARNING: printing raw secrets because --raw was specified", file=sys.stderr)
    print(_dump_yaml(_config_to_dict(config, redact=not args.raw)), end="")
    return 0


def _handle_config_set(args: argparse.Namespace) -> int:
    key = args.key.strip()
    if not key or key.startswith(".") or key.endswith(".") or ".." in key:
        print(f"invalid config key: {args.key}", file=sys.stderr)
        return 2

    parts = key.split(".")
    if not _schema_path_allowed(parts):
        print(f"unknown config key: {key}", file=sys.stderr)
        return 2

    path = _get_config_path(_get_home())
    data = _read_config_file(path)
    _set_dotted(data, parts, _parse_scalar(args.value))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump_yaml(data), encoding="utf-8")
    print(f"set {key} in {path}")
    return 0


def _handle_doctor(_args: argparse.Namespace) -> int:
    home = _get_home()
    checks: list[CliCheck] = [_coerce_check(_check_config_presence(home))]
    config: config_module.LokiSentinelConfig | None = None

    try:
        config = _load_config(home=home)
        checks.append(CliCheck("config_load", True, "config loaded"))
    except Exception as exc:
        checks.append(CliCheck("config_load", False, "config failed to load", str(exc)))

    if config is not None:
        missing = _missing_required_keys(config)
        checks.append(
            CliCheck(
                "required_config",
                not missing,
                "required config present" if not missing else "required config missing",
                ", ".join(missing),
            )
        )
        checks.append(_coerce_check(_check_codebase_allowlist(config.codebases)))

    checks.append(_coerce_check(_check_path_writable(home)))
    for module in ("yaml", "filelock", "requests", "litellm", "lark_oapi"):
        checks.append(_coerce_check(_check_dependency_importable(module)))

    _render_checks(checks)
    return 0 if all(check.ok for check in checks) else 1


def _handle_healthcheck(args: argparse.Namespace) -> int:
    result = _healthcheck(include_network=args.network)
    _render_mapping_summary(result, title="Gateway healthcheck")
    _render_checks([_check_from_mapping(check) for check in result.get("checks", [])])
    return 0 if result.get("ok") else 1


def _handle_gateway_run(args: argparse.Namespace) -> int:
    return 0 if _run_foreground(replace=args.replace) else 1


def _handle_gateway_service(args: argparse.Namespace) -> int:
    command = args.gateway_command
    manager = args.manager
    if command == "setup":
        results = [_service.install(manager), _service.start(manager)]
    else:
        service_func = getattr(_service, command)
        results = [service_func(manager)]
    for result in results:
        _render_service_result(result)
    return 0 if all(result.ok for result in results) else 1


def _handle_setup(args: argparse.Namespace) -> int:
    home = _get_home()
    config_path = _get_config_path(home)
    current = _load_config(home=home)
    print("LokiSentinel setup")
    print(f"home: {home}")

    data = _config_from_setup_answers(current)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(_dump_yaml(data), encoding="utf-8")
    config_path.chmod(0o600)

    env_path = home / "gateway.env"
    _write_gateway_env(env_path, data, home=home)

    print(f"configuration written: {config_path}")
    print(f"gateway env written: {env_path}")

    if not _prompt_yes_no("Install and start gateway service now?", default=False):
        print("gateway service skipped")
        print("Run `loki-sentinel gateway run` or `loki-sentinel gateway setup` when ready.")
        return 0

    results = [_service.install(args.manager), _service.start(args.manager)]
    for result in results:
        _render_service_result(result)
    return 0 if all(result.ok for result in results) else 1


def _config_from_setup_answers(config: config_module.LokiSentinelConfig) -> dict[str, Any]:
    data = asdict(config)
    data["model"]["model"] = _prompt_required("LiteLLM model", config.model.model)
    data["model"]["api_base"] = _prompt_optional("LiteLLM API base", config.model.api_base)
    data["model"]["litellm_api_key"] = _prompt_secret_value(
        "LiteLLM API key",
        config.model.litellm_api_key,
    )

    data["grafana"]["url"] = _prompt_required("Grafana URL", config.grafana.url)
    data["grafana"]["api_key"] = _prompt_secret_value("Grafana API key", config.grafana.api_key)
    data["grafana"]["loki_datasource_uid"] = (
        _prompt_optional(
            "Grafana Loki datasource UID",
            config.grafana.loki_datasource_uid,
        )
        or ""
    )
    data["grafana"]["loki_datasource_name"] = _prompt_optional(
        "Grafana Loki datasource name",
        config.grafana.loki_datasource_name,
    )

    data["feishu"]["app_id"] = _prompt_required("Feishu App ID", config.feishu.app_id)
    data["feishu"]["app_secret"] = _prompt_secret_value(
        "Feishu App Secret",
        config.feishu.app_secret,
    )
    data["feishu"]["domain"] = _prompt_required("Feishu domain", config.feishu.domain or "feishu")
    data["feishu"]["bot_open_id"] = (
        _prompt_optional(
            "Feishu bot open_id",
            config.feishu.bot_open_id,
        )
        or ""
    )
    data["feishu"]["bot_user_id"] = (
        _prompt_optional(
            "Feishu bot user_id",
            config.feishu.bot_user_id,
        )
        or ""
    )
    data["feishu"]["bot_name"] = _prompt_optional("Feishu bot name", config.feishu.bot_name) or ""
    data["feishu"]["allowed_users"] = _prompt_list(
        "Allowed Feishu users",
        config.feishu.allowed_users,
    )
    data["feishu"]["allowed_chats"] = _prompt_list(
        "Allowed Feishu chats",
        config.feishu.allowed_chats,
    )
    data["codebases"] = _prompt_codebases(config.codebases)
    return data


def _placeholder_config() -> dict[str, Any]:
    data = asdict(config_module.LokiSentinelConfig())
    data["model"]["model"] = "${LOKI_SENTINEL_MODEL}"
    data["model"]["litellm_api_key"] = "${LOKI_SENTINEL_LITELLM_API_KEY}"
    data["grafana"].update(
        {
            "url": "https://grafana.example.test",
            "api_key": "${GRAFANA_API_KEY}",
            "loki_datasource_uid": "loki-test",
        }
    )
    data["feishu"].update(
        {
            "app_id": "${FEISHU_APP_ID}",
            "app_secret": "${FEISHU_APP_SECRET}",
        }
    )
    return data


def _read_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, Mapping):
        raise ValueError(f"config file must contain a mapping: {path}")
    return dict(loaded)


def _dump_yaml(data: Mapping[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _parse_scalar(value: str) -> Any:
    parsed = yaml.safe_load(value)
    return value if parsed is None and value.strip() else parsed


def _prompt_input(prompt: str) -> str:
    return input(prompt)


def _prompt_secret(prompt: str) -> str:
    return getpass.getpass(prompt)


def _prompt_required(label: str, current: str | None = None) -> str:
    current_text = "" if current is None else str(current)
    while True:
        value = _prompt_input(_prompt_label(label, current_text)).strip()
        if value:
            return value
        if current_text:
            return current_text
        print(f"{label} is required.", file=sys.stderr)


def _prompt_optional(label: str, current: str | None = None) -> str | None:
    current_text = "" if current is None else str(current)
    value = _prompt_input(_prompt_label(label, current_text)).strip()
    if value:
        return value
    return current_text or None


def _prompt_secret_value(label: str, current: str | None = None) -> str:
    current_text = "" if current is None else str(current)
    while True:
        value = _prompt_secret(_prompt_label(label, "configured" if current_text else "")).strip()
        if value:
            return value
        if current_text:
            return current_text
        print(f"{label} is required.", file=sys.stderr)


def _prompt_list(label: str, current: Sequence[str]) -> list[str]:
    current_values = [str(item) for item in current if str(item).strip()]
    value = _prompt_input(_prompt_label(label, ", ".join(current_values))).strip()
    if not value:
        return current_values
    return _split_list(value)


def _prompt_codebases(codebases: Sequence[config_module.CodebaseConfig]) -> list[dict[str, Any]]:
    current_roots = [codebase.path for codebase in codebases if codebase.path]
    value = _prompt_input(_prompt_label("Codebase roots", os.pathsep.join(current_roots))).strip()
    if not value:
        return [asdict(codebase) for codebase in codebases]
    roots = _split_paths(value)
    return [
        {
            "name": f"codebase-{index}",
            "path": root,
            "services": [],
            "include": [],
            "exclude": list(config_module.DEFAULT_EXCLUDES),
        }
        for index, root in enumerate(roots, start=1)
    ]


def _prompt_yes_no(label: str, *, default: bool) -> bool:
    suffix = "Y/n" if default else "y/N"
    value = _prompt_input(f"{label} [{suffix}]: ").strip().casefold()
    if not value:
        return default
    return value in {"y", "yes", "是", "true", "1"}


def _prompt_label(label: str, current: str | None = None) -> str:
    if current:
        return f"{label} [{current}]: "
    return f"{label}: "


def _split_list(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _split_paths(value: str) -> list[str]:
    separator = os.pathsep if os.pathsep in value else ","
    return [part.strip() for part in value.split(separator) if part.strip()]


def _write_gateway_env(path: Path, data: Mapping[str, Any], *, home: Path) -> None:
    model = _mapping(data.get("model", {}))
    grafana = _mapping(data.get("grafana", {}))
    feishu = _mapping(data.get("feishu", {}))
    limits = _mapping(data.get("limits", {}))
    codebases = data.get("codebases", [])
    env_values = {
        HOME_ENV_VAR: str(home),
        "LOKI_SENTINEL_MODEL": model.get("model"),
        "LOKI_SENTINEL_LITELLM_API_BASE": model.get("api_base"),
        "LOKI_SENTINEL_LITELLM_API_KEY": model.get("litellm_api_key"),
        "GRAFANA_URL": grafana.get("url"),
        "GRAFANA_API_KEY": grafana.get("api_key"),
        "GRAFANA_LOKI_DATASOURCE_UID": grafana.get("loki_datasource_uid"),
        "GRAFANA_LOKI_DATASOURCE_NAME": grafana.get("loki_datasource_name"),
        "FEISHU_APP_ID": feishu.get("app_id"),
        "FEISHU_APP_SECRET": feishu.get("app_secret"),
        "FEISHU_DOMAIN": feishu.get("domain"),
        "FEISHU_BOT_OPEN_ID": feishu.get("bot_open_id"),
        "FEISHU_BOT_USER_ID": feishu.get("bot_user_id"),
        "FEISHU_BOT_NAME": feishu.get("bot_name"),
        "FEISHU_ALLOWED_USERS": ",".join(_sequence(feishu.get("allowed_users"))),
        "FEISHU_ALLOWED_CHATS": ",".join(_sequence(feishu.get("allowed_chats"))),
        "CODEBASE_ROOTS": os.pathsep.join(
            str(item.get("path"))
            for item in codebases
            if isinstance(item, Mapping) and item.get("path")
        ),
        "MAX_LOG_LINES": limits.get("max_log_lines"),
        "LOKI_SENTINEL_MAX_TOOL_ITERATIONS": limits.get("max_tool_iterations"),
        "LOKI_SENTINEL_HTTP_TIMEOUT_SECONDS": limits.get("http_timeout_seconds"),
        "LOKI_SENTINEL_MAX_RESPONSE_CHARS": limits.get("max_response_chars"),
    }
    lines = [
        "# Generated by `loki-sentinel setup`.",
        "# Keep this file local; it may contain secrets.",
    ]
    for key, value in env_values.items():
        if value in (None, "", []):
            continue
        lines.append(f"{key}={_quote_env(str(value))}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value if str(item).strip()]


def _quote_env(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _set_dotted(data: dict[str, Any], parts: Sequence[str], value: Any) -> None:
    cursor = data
    for part in parts[:-1]:
        next_value = cursor.setdefault(part, {})
        if not isinstance(next_value, dict):
            next_value = {}
            cursor[part] = next_value
        cursor = next_value
    cursor[parts[-1]] = value


def _schema_path_allowed(parts: Sequence[str]) -> bool:
    current_type: Any = config_module.LokiSentinelConfig
    for index, part in enumerate(parts):
        current_type = _unwrap_optional(current_type)
        origin = get_origin(current_type)
        if origin is dict:
            return True
        if not is_dataclass(current_type):
            return index == len(parts) - 1

        type_hints = get_type_hints(current_type)
        field_names = {item.name for item in fields(current_type)}
        if part not in field_names:
            return False
        current_type = type_hints.get(part)
    return True


def _unwrap_optional(field_type: Any) -> Any:
    origin = get_origin(field_type)
    if origin in (UnionType, Union):
        args = [arg for arg in get_args(field_type) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return field_type


def _render_mapping_summary(data: Mapping[str, Any], *, title: str) -> None:
    print(title)
    for key in ("status", "home", "network_checks_enabled"):
        if key in data:
            print(f"{key}: {data[key]}")


def _render_checks(checks: Sequence[CliCheck]) -> None:
    for check in checks:
        status = "OK" if check.ok else "FAIL"
        detail = f" ({check.detail})" if check.detail else ""
        print(f"[{status}] {check.name}: {check.message}{detail}")


def _render_service_result(result: gateway_service.ServiceResult) -> None:
    print(f"gateway {result.action}: {result.status}")
    print(f"message: {result.message}")
    print(f"manager: {result.manager}")
    if result.service_file:
        print(f"service_file: {result.service_file}")
    if result.env_file:
        print(f"env_file: {result.env_file}")
    for command in result.commands:
        rendered = " ".join(command.command)
        print(f"command: {rendered} -> {command.returncode}")
        if command.stdout.strip():
            print(f"stdout: {command.stdout.strip()}")
        if command.stderr.strip():
            print(f"stderr: {command.stderr.strip()}", file=sys.stderr)


def _coerce_check(check: config_module.CheckResult) -> CliCheck:
    return CliCheck(check.name, check.ok, check.message, check.detail)


def _check_from_mapping(check: Mapping[str, Any]) -> CliCheck:
    return CliCheck(
        str(check.get("name", "check")),
        bool(check.get("ok")),
        str(check.get("message", "")),
        str(check.get("detail", "")),
    )


def _system_exit_code(exc: SystemExit) -> int:
    if isinstance(exc.code, int):
        return exc.code
    return 2 if exc.code else 0


__all__ = ["build_parser", "main"]
