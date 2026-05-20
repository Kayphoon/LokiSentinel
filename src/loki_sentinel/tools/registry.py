"""Small registry exposing the v1 model-callable Loki tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loki_sentinel.config import LokiSentinelConfig
from loki_sentinel.tools.loki import (
    LOKI_TOOL_NAMES,
    dispatch_loki_tool,
    get_loki_tool_definitions,
)


@dataclass(frozen=True, slots=True)
class ToolEntry:
    """Registered tool metadata."""

    name: str
    schema: dict[str, Any]


class ToolRegistry:
    """Registry facade for OpenAI/LiteLLM tool definitions and dispatch."""

    def __init__(self) -> None:
        definitions = get_loki_tool_definitions()
        self._entries = {
            definition["function"]["name"]: ToolEntry(
                name=definition["function"]["name"],
                schema=definition,
            )
            for definition in definitions
        }

    def get_definitions(self) -> list[dict[str, Any]]:
        """Return exactly the v1 Loki tool schemas."""

        return get_loki_tool_definitions()

    def get_all_tool_names(self) -> list[str]:
        """Return the registered Loki tool names in deterministic order."""

        return list(LOKI_TOOL_NAMES)

    def get_entry(self, name: str) -> ToolEntry | None:
        """Return a registry entry by name, or None."""

        return self._entries.get(name)

    def dispatch(
        self,
        name: str,
        args: dict[str, Any] | str | None,
        *,
        config: LokiSentinelConfig | None = None,
        client: Any | None = None,
    ) -> str:
        """Dispatch a model tool call and return a JSON string."""

        return dispatch_loki_tool(name, args, config=config, client=client)


registry = ToolRegistry()


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return exactly four OpenAI/LiteLLM-compatible Loki function schemas."""

    return registry.get_definitions()


def get_all_tool_names() -> list[str]:
    """Return exactly four Loki tool names."""

    return registry.get_all_tool_names()


def dispatch_tool(
    name: str,
    args: dict[str, Any] | str | None,
    *,
    config: LokiSentinelConfig | None = None,
    client: Any | None = None,
) -> str:
    """Dispatch a Loki tool call and return a JSON string."""

    return registry.dispatch(name, args, config=config, client=client)


def handle_function_call(
    function_name: str,
    function_args: dict[str, Any] | str | None,
    *,
    config: LokiSentinelConfig | None = None,
    client: Any | None = None,
) -> str:
    """Compatibility wrapper for model-tool dispatch."""

    return dispatch_tool(function_name, function_args, config=config, client=client)
