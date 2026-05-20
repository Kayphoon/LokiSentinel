"""Read-only model-callable code investigation tools."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from loki_sentinel.codebase import (
    CodebaseAccessError,
    codebase_names,
    display_path,
    filter_codebases,
    is_binary_file,
    is_large_file,
    iter_allowlisted_files,
    path_is_included,
    resolve_code_path,
    resolve_codebases,
)
from loki_sentinel.config import LokiSentinelConfig, load_config
from loki_sentinel.redaction import redact_text, redact_value

CODE_TOOL_NAMES = ("code_search", "code_read")

CODE_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "code_search": {
        "type": "function",
        "function": {
            "name": "code_search",
            "description": (
                "Read-only text search inside configured codebase allowlist roots only. "
                "Does not execute shell commands, tests, package managers, or git."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Literal text to search for."},
                    "codebase": {
                        "type": "string",
                        "description": "Optional configured codebase name to restrict search.",
                    },
                    "service": {
                        "type": "string",
                        "description": "Optional configured service name to restrict search.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum matches, capped by code_investigation config.",
                    },
                    "case_sensitive": {
                        "type": "boolean",
                        "description": "Whether text matching is case-sensitive.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    "code_read": {
        "type": "function",
        "function": {
            "name": "code_read",
            "description": (
                "Read a bounded line range from one text file inside the configured "
                "codebase allowlist. Read-only; never writes or executes files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Relative path within an allowlisted codebase, "
                            "or allowed absolute path."
                        ),
                    },
                    "codebase": {
                        "type": "string",
                        "description": "Optional configured codebase name for relative paths.",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "1-indexed starting line number.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Maximum lines to read, capped by code_investigation config."
                        ),
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
}


def get_code_tool_definitions() -> list[dict[str, Any]]:
    """Return OpenAI/LiteLLM-compatible read-only code tool schemas."""

    return [copy.deepcopy(CODE_TOOL_DEFINITIONS[name]) for name in CODE_TOOL_NAMES]


def dispatch_code_tool(
    name: str,
    args: Mapping[str, Any] | str | None,
    *,
    config: LokiSentinelConfig | None = None,
) -> str:
    """Dispatch a read-only code tool call and return a JSON string."""

    if name not in CODE_TOOL_NAMES:
        return tool_error("unknown_tool", f"Unknown code tool: {name}")
    config = config or load_config()
    if not config.code_investigation.enabled:
        return tool_error("code_investigation_disabled", "Code investigation is disabled")
    try:
        normalized = _normalize_args(args)
        _reject_unknown_args(name, normalized)
        if name == "code_search":
            return tool_result(_code_search(normalized, config))
        if name == "code_read":
            return tool_result(_code_read(normalized, config))
    except CodebaseAccessError as exc:
        return tool_error(exc.code, exc.message)
    except ValueError as exc:
        return tool_error("invalid_args", str(exc))
    except Exception as exc:  # pragma: no cover - defensive model-call safety
        return tool_error(
            "tool_execution_failed",
            f"Code tool execution failed: {type(exc).__name__}: {redact_text(exc)}",
        )
    return tool_error("unknown_tool", f"Unknown code tool: {name}")


def tool_result(data: Any) -> str:
    """Serialize a successful read-only code tool result as JSON."""

    return json.dumps({"ok": True, "data": data}, ensure_ascii=False)


def tool_error(code: str, message: str, **extra: Any) -> str:
    """Serialize a structured, redacted code tool error as JSON."""

    error = {"code": code, "message": redact_text(message)}
    if extra:
        error.update(redact_value(extra))
    return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def _code_search(args: Mapping[str, Any], config: LokiSentinelConfig) -> dict[str, Any]:
    query = _required_string(args, "query")
    max_results = _bounded_int(
        args.get("max_results"),
        default=config.code_investigation.max_search_results,
        upper=config.code_investigation.max_search_results,
    )
    case_sensitive = bool(args.get("case_sensitive", False))
    codebases = resolve_codebases(config.codebases)
    selected = filter_codebases(
        codebases,
        name=_optional_string(args.get("codebase")),
        service=_optional_string(args.get("service")),
    )

    needle = query if case_sensitive else query.casefold()
    results: list[dict[str, Any]] = []
    scanned_files = 0
    for code_path in iter_allowlisted_files(
        selected,
        max_file_bytes=config.code_investigation.max_file_bytes,
    ):
        scanned_files += 1
        try:
            text = code_path.absolute_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        haystack = text if case_sensitive else text.casefold()
        if needle not in haystack:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            target = line if case_sensitive else line.casefold()
            if needle not in target:
                continue
            results.append(
                {
                    "codebase": code_path.codebase.name,
                    "path": display_path(
                        code_path,
                        show_absolute_paths=config.code_investigation.show_absolute_paths,
                    ),
                    "line_number": line_number,
                    "snippet": redact_text(line.strip())[:500],
                }
            )
            if len(results) >= max_results:
                return {
                    "query": query,
                    "results": results,
                    "truncated": True,
                    "searched_codebases": codebase_names(selected),
                    "scanned_files": scanned_files,
                    "read_only": True,
                }

    return {
        "query": query,
        "results": results,
        "truncated": False,
        "searched_codebases": codebase_names(selected),
        "scanned_files": scanned_files,
        "read_only": True,
    }


def _code_read(args: Mapping[str, Any], config: LokiSentinelConfig) -> dict[str, Any]:
    requested_path = _required_string(args, "path")
    offset = _bounded_int(args.get("offset"), default=1, upper=10**9)
    limit = _bounded_int(
        args.get("limit"),
        default=config.code_investigation.max_read_lines,
        upper=config.code_investigation.max_read_lines,
    )
    codebases = resolve_codebases(config.codebases)
    code_path = resolve_code_path(
        requested_path,
        codebases,
        codebase_name=_optional_string(args.get("codebase")),
    )
    path = code_path.absolute_path
    if not path_is_included(code_path.relative_path, code_path.codebase):
        raise CodebaseAccessError("path_excluded", "Requested code path is excluded")
    if not path.exists():
        raise CodebaseAccessError("file_not_found", "Requested code file does not exist")
    if not path.is_file():
        raise CodebaseAccessError("not_a_file", "Requested code path is not a file")
    if is_large_file(path, max_file_bytes=config.code_investigation.max_file_bytes):
        raise CodebaseAccessError("file_too_large", "Requested code file exceeds max_file_bytes")
    if is_binary_file(path):
        raise CodebaseAccessError("binary_file", "Requested code file appears to be binary")

    lines = path.read_text(encoding="utf-8").splitlines()
    start = max(1, offset)
    end = min(len(lines), start + limit - 1)
    selected = [
        {"line_number": number, "text": redact_text(lines[number - 1])}
        for number in range(start, end + 1)
    ]
    return {
        "codebase": code_path.codebase.name,
        "path": display_path(
            code_path,
            show_absolute_paths=config.code_investigation.show_absolute_paths,
        ),
        "offset": start,
        "limit": limit,
        "lines": selected,
        "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in selected),
        "total_lines": len(lines),
        "truncated": end < len(lines),
        "read_only": True,
    }


def _normalize_args(args: Mapping[str, Any] | str | None) -> dict[str, Any]:
    if args is None:
        return {}
    if isinstance(args, str):
        try:
            loaded = json.loads(args)
        except json.JSONDecodeError as exc:
            raise ValueError("Tool arguments must be a JSON object string") from exc
        if not isinstance(loaded, Mapping):
            raise ValueError("Tool arguments must be a JSON object")
        return dict(loaded)
    if not isinstance(args, Mapping):
        raise ValueError("Tool arguments must be an object")
    return dict(args)


def _reject_unknown_args(name: str, args: Mapping[str, Any]) -> None:
    properties = CODE_TOOL_DEFINITIONS[name]["function"]["parameters"]["properties"]
    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise ValueError(f"Unknown argument(s): {', '.join(unknown)}")


def _required_string(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _optional_string(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError("Optional filters must be strings")
    return value.strip() or None


def _bounded_int(value: Any, *, default: int, upper: int) -> int:
    if value in (None, ""):
        number = default
    elif isinstance(value, int) and not isinstance(value, bool):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise ValueError("Integer arguments must be positive integers")
    if number < 1:
        raise ValueError("Integer arguments must be positive integers")
    return min(number, max(1, upper))


def code_tool_error_payload(result: str) -> dict[str, Any]:
    """Decode a code-tool JSON string for tests and internal context."""

    return redact_value(json.loads(result))
