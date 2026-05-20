"""LiteLLM wrapper and stable response normalization."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from loki_sentinel.config import LokiSentinelConfig, ModelConfig

ToolArguments = dict[str, Any] | str


@dataclass(frozen=True, slots=True)
class ModelToolCall:
    """Normalized model tool call data used by the agent loop."""

    name: str
    arguments: ToolArguments = field(default_factory=dict)
    id: str | None = None


@dataclass(frozen=True, slots=True)
class ModelReply:
    """Normalized non-streaming chat response."""

    final_text: str = ""
    tool_calls: tuple[ModelToolCall, ...] = ()
    raw: Any = field(default=None, compare=False, repr=False)

    @property
    def has_tool_calls(self) -> bool:
        """Return True when the response requests one or more tool calls."""

        return bool(self.tool_calls)


class CompletionClient(Protocol):
    """Callable seam for injecting fake completion clients in tests."""

    def __call__(self, **kwargs: Any) -> Any: ...


class CompletionSequence:
    """Deterministic fake completion client for tests."""

    def __init__(self, responses: Iterable[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        if not self._responses:
            raise AssertionError("No fake model responses remain")
        return self._responses.pop(0)


def complete_chat(
    config: LokiSentinelConfig,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    completion_client: CompletionClient | None = None,
    stream: bool = False,
) -> ModelReply:
    """Call LiteLLM in non-streaming mode and normalize the response."""

    if stream:
        raise ValueError("Streaming model calls are not supported in v1")

    client = completion_client or _litellm_completion
    response = client(**_completion_kwargs(config.model, messages, tools))
    return normalize_completion_response(response)


def normalize_completion_response(response: Any) -> ModelReply:
    """Normalize LiteLLM/OpenAI-shaped responses into a stable dataclass."""

    if isinstance(response, ModelReply):
        return response

    choice = _first_choice(response)
    message = _get(choice, "message", {}) if choice is not None else _get(response, "message", {})
    content = _normalize_content(_get(message, "content", ""))
    tool_calls = tuple(
        item
        for item in (
            _normalize_tool_call(raw_tool_call)
            for raw_tool_call in _as_sequence(_get(message, "tool_calls", ()))
        )
        if item is not None
    )
    return ModelReply(final_text=content, tool_calls=tool_calls, raw=response)


def _completion_kwargs(
    model_config: ModelConfig,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "model": model_config.model,
        "messages": [dict(message) for message in messages],
        "stream": False,
    }
    if tools is not None:
        kwargs["tools"] = [dict(tool) for tool in tools]
        kwargs["tool_choice"] = "auto"
    if model_config.api_base:
        kwargs["api_base"] = model_config.api_base
    if model_config.litellm_api_key:
        kwargs["api_key"] = model_config.litellm_api_key
    return kwargs


def _litellm_completion(**kwargs: Any) -> Any:
    import litellm

    return litellm.completion(**kwargs)


def _first_choice(response: Any) -> Any:
    choices = _get(response, "choices", None)
    if not choices:
        return None
    return choices[0]


def _normalize_tool_call(raw_tool_call: Any) -> ModelToolCall | None:
    function = _get(raw_tool_call, "function", {})
    name = str(_get(function, "name", "") or "").strip()
    if not name:
        return None
    return ModelToolCall(
        name=name,
        arguments=_normalize_arguments(_get(function, "arguments", {})),
        id=_optional_str(_get(raw_tool_call, "id", None)),
    )


def _normalize_arguments(arguments: Any) -> ToolArguments:
    if arguments in (None, ""):
        return {}
    if isinstance(arguments, Mapping):
        return dict(arguments)
    if isinstance(arguments, str):
        try:
            loaded = json.loads(arguments)
        except json.JSONDecodeError:
            return arguments
        return dict(loaded) if isinstance(loaded, Mapping) else arguments
    return str(arguments)


def _normalize_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            text = _get(item, "text", None)
            if text is not None:
                parts.append(str(text))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return str(content)


def _as_sequence(value: Any) -> Sequence[Any]:
    if value in (None, ""):
        return ()
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value
    return (value,)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _optional_str(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)
