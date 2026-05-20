"""Bounded LokiSentinel agent loop."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from loki_sentinel import state as session_state
from loki_sentinel.config import LokiSentinelConfig, load_config
from loki_sentinel.model import (
    ModelReply,
    ModelToolCall,
    complete_chat,
    normalize_completion_response,
)
from loki_sentinel.prompt import RESPONSE_CONTRACT_LABELS, PromptBuilder
from loki_sentinel.signals import (
    build_code_search_query,
    extract_signals,
    findings_to_dicts,
    triggered_findings,
)
from loki_sentinel.tools.code import CODE_TOOL_NAMES, dispatch_code_tool, get_code_tool_definitions
from loki_sentinel.tools.loki import tool_error
from loki_sentinel.tools.registry import dispatch_tool, get_tool_definitions

ModelClient = Callable[..., ModelReply | Any]
ToolDispatcher = Callable[[str, Any], str]


class AgentState(StrEnum):
    """Explicit state labels recorded for tests and evidence."""

    RECEIVE_MESSAGE = "RECEIVE_MESSAGE"
    BUILD_CONTEXT = "BUILD_CONTEXT"
    LOKI_QUERY = "LOKI_QUERY"
    EXTRACT_SIGNALS = "EXTRACT_SIGNALS"
    SYNTHESIZE_LOG_ONLY_REPLY = "SYNTHESIZE_LOG_ONLY_REPLY"
    SYNTHESIZE_DIAGNOSIS = "SYNTHESIZE_DIAGNOSIS"
    REPLY_FEISHU = "REPLY_FEISHU"
    PERSIST = "PERSIST"
    ASK_CLARIFICATION = "ASK_CLARIFICATION"
    MAX_TOOL_ITERATIONS = "MAX_TOOL_ITERATIONS"
    ERROR = "ERROR"


@dataclass(slots=True)
class AgentResult:
    """Final agent output plus deterministic execution metadata."""

    reply: str
    session_id: str
    state_transitions: list[str]
    error: dict[str, Any] | None = None
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    signal_findings: list[dict[str, Any]] = field(default_factory=list)


class LokiSentinelAgent:
    """Small v1 agent loop for Feishu-triggered Loki investigations."""

    def __init__(
        self,
        config: LokiSentinelConfig | None = None,
        *,
        model_client: ModelClient | None = None,
        completion_client: Any | None = None,
        tool_dispatcher: ToolDispatcher | None = None,
        tool_client: Any | None = None,
        home: Path | None = None,
        clock: session_state.Clock | None = None,
        max_history_messages: int = 8,
    ) -> None:
        self.config = config or load_config()
        self.model_client = model_client
        self.completion_client = completion_client
        self.tool_dispatcher = tool_dispatcher
        self.tool_client = tool_client
        self.home = home
        self.clock = clock
        self.max_history_messages = max_history_messages

    def run(
        self,
        session_id: str,
        user_message: str,
        *,
        source: Mapping[str, Any] | str | None = None,
    ) -> AgentResult:
        """Handle one user message and return the final Feishu-ready reply."""

        state_source = {} if source is None else source
        transitions: list[str] = []
        tool_results: list[dict[str, Any]] = []
        signal_findings: list[dict[str, Any]] = []

        def enter(state: AgentState) -> None:
            transitions.append(state.value)

        enter(AgentState.RECEIVE_MESSAGE)
        self._load_existing_messages(session_id)
        persisted = session_state.append_message(
            session_id,
            {"role": "user", "content": user_message},
            home=self.home,
            source=state_source,
            clock=self.clock,
        )

        enter(AgentState.BUILD_CONTEXT)
        if _needs_scope_clarification(user_message):
            enter(AgentState.ASK_CLARIFICATION)
            reply = "请补充要查询的服务/应用、时间范围，以及关键词或错误现象。"
            enter(AgentState.REPLY_FEISHU)
            self._persist_assistant(session_id, reply)
            enter(AgentState.PERSIST)
            return AgentResult(reply=reply, session_id=session_id, state_transitions=transitions)

        prompt = PromptBuilder(
            self.config,
            session_source=source,
            recent_messages=persisted["messages"],
            max_history_messages=self.max_history_messages,
        ).render()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompt},
            *[dict(message) for message in persisted["messages"]],
        ]
        tools = get_tool_definitions()
        max_iterations = max(0, self.config.limits.max_tool_iterations)
        tool_iterations = 0
        signals_extracted = False
        code_tools_enabled = False
        code_investigation_started = False

        while True:
            model_reply = self._call_model(messages, tools)
            if model_reply.tool_calls:
                if tool_iterations >= max_iterations:
                    enter(AgentState.MAX_TOOL_ITERATIONS)
                    error = {
                        "code": "max_tool_iterations",
                        "message": "已达到 Loki 工具调用上限，已停止继续查询。",
                        "max_tool_iterations": max_iterations,
                    }
                    reply = _ensure_response_contract(error["message"])
                    enter(AgentState.REPLY_FEISHU)
                    self._persist_assistant(session_id, reply, error=error)
                    enter(AgentState.PERSIST)
                    return AgentResult(
                        reply=reply,
                        session_id=session_id,
                        state_transitions=transitions,
                        error=error,
                        tool_results=tool_results,
                        signal_findings=signal_findings,
                    )

                has_code_tool_call = any(
                    tool_call.name in CODE_TOOL_NAMES for tool_call in model_reply.tool_calls
                )
                next_state = (
                    AgentState.SYNTHESIZE_DIAGNOSIS if has_code_tool_call else AgentState.LOKI_QUERY
                )
                enter(next_state)
                assistant_message = _assistant_tool_message(model_reply.tool_calls)
                messages.append(assistant_message)
                session_state.append_message(
                    session_id,
                    assistant_message,
                    home=self.home,
                    source=state_source,
                    clock=self.clock,
                )
                for tool_call in model_reply.tool_calls:
                    result_content = self._dispatch_tool(
                        tool_call,
                        code_tools_enabled=code_tools_enabled,
                    )
                    tool_results.append(
                        {
                            "name": tool_call.name,
                            "arguments": tool_call.arguments,
                            "content": result_content,
                        }
                    )
                    tool_message = _tool_message(tool_call, result_content)
                    messages.append(tool_message)
                    session_state.append_message(
                        session_id,
                        tool_message,
                        home=self.home,
                        source=state_source,
                        clock=self.clock,
                    )
                tool_iterations += 1
                if not signals_extracted and _contains_loki_tool_call(model_reply.tool_calls):
                    enter(AgentState.EXTRACT_SIGNALS)
                    findings = extract_signals(tool_results, self.config.signal_extraction)
                    signal_findings = findings_to_dicts(findings)
                    triggers = triggered_findings(findings)
                    signals_extracted = True
                    if _can_start_code_investigation(self.config, triggers):
                        code_tools_enabled = True
                        tools = [*get_tool_definitions(), *get_code_tool_definitions()]
                        messages.append(_signal_context_message(signal_findings))
                        if not code_investigation_started:
                            code_investigation_started = True
                            search_args = {"query": build_code_search_query(triggers[0])}
                            search_result = dispatch_code_tool(
                                "code_search",
                                search_args,
                                config=self.config,
                            )
                            tool_results.append(
                                {
                                    "name": "code_search",
                                    "arguments": search_args,
                                    "content": search_result,
                                    "auto": True,
                                }
                            )
                            messages.append(
                                _code_search_context_message(search_args, search_result)
                            )
                continue

            if not signals_extracted:
                enter(AgentState.EXTRACT_SIGNALS)
                findings = extract_signals(tool_results, self.config.signal_extraction)
                signal_findings = findings_to_dicts(findings)
                signals_extracted = True
            if any(result["name"] in CODE_TOOL_NAMES for result in tool_results):
                enter(AgentState.SYNTHESIZE_DIAGNOSIS)
            else:
                enter(AgentState.SYNTHESIZE_LOG_ONLY_REPLY)
            reply = _ensure_response_contract(model_reply.final_text)
            enter(AgentState.REPLY_FEISHU)
            self._persist_assistant(session_id, reply)
            enter(AgentState.PERSIST)
            return AgentResult(
                reply=reply,
                session_id=session_id,
                state_transitions=transitions,
                tool_results=tool_results,
                signal_findings=signal_findings,
            )

    def handle_message(
        self,
        session_id: str,
        user_message: str,
        *,
        source: Mapping[str, Any] | str | None = None,
    ) -> AgentResult:
        """Alias for callers that prefer gateway wording."""

        return self.run(session_id, user_message, source=source)

    def _load_existing_messages(self, session_id: str) -> list[dict[str, Any]]:
        try:
            loaded = session_state.load_session(session_id, home=self.home)
        except FileNotFoundError:
            return []
        return [dict(message) for message in loaded.get("messages", [])]

    def _call_model(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelReply:
        if self.model_client is not None:
            response = self.model_client(messages=messages, tools=tools, config=self.config)
            return (
                response
                if isinstance(response, ModelReply)
                else normalize_completion_response(response)
            )
        return complete_chat(
            self.config,
            messages,
            tools,
            completion_client=self.completion_client,
            stream=False,
        )

    def _dispatch_tool(self, tool_call: ModelToolCall, *, code_tools_enabled: bool = False) -> str:
        if tool_call.name in CODE_TOOL_NAMES:
            if not code_tools_enabled:
                return tool_error(
                    "code_tool_not_available",
                    "Code tools are only available after a configured signal trigger",
                )
            return dispatch_code_tool(tool_call.name, tool_call.arguments, config=self.config)
        if self.tool_dispatcher is not None:
            return self.tool_dispatcher(tool_call.name, tool_call.arguments)
        return dispatch_tool(
            tool_call.name,
            tool_call.arguments,
            config=self.config,
            client=self.tool_client,
        )

    def _persist_assistant(
        self,
        session_id: str,
        reply: str,
        *,
        error: Mapping[str, Any] | None = None,
    ) -> None:
        message: dict[str, Any] = {"role": "assistant", "content": reply}
        if error:
            message["error"] = dict(error)
        session_state.append_message(
            session_id,
            message,
            home=self.home,
            clock=self.clock,
        )


def _needs_scope_clarification(message: str) -> bool:
    normalized = "".join(str(message).strip().lower().split())
    exact_broad_requests = {
        "查全部日志",
        "查看全部日志",
        "全部日志",
        "查所有日志",
        "查看所有日志",
        "所有日志",
        "alllogs",
        "queryalllogs",
    }
    if normalized in exact_broad_requests:
        return True
    broad_markers = ("全部日志", "所有日志", "全量日志", "alllogs")
    scope_markers = (
        "最近",
        "分钟",
        "小时",
        "服务",
        "应用",
        "app",
        "namespace",
        "pod",
        "trace",
        "错误",
        "报错",
        "{",
        "}",
    )
    return any(marker in normalized for marker in broad_markers) and not any(
        marker in normalized for marker in scope_markers
    )


def _assistant_tool_message(tool_calls: tuple[ModelToolCall, ...]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": tool_call.id or f"call_{index}",
                "type": "function",
                "function": {
                    "name": tool_call.name,
                    "arguments": _serialize_arguments(tool_call.arguments),
                },
            }
            for index, tool_call in enumerate(tool_calls, start=1)
        ],
    }


def _tool_message(tool_call: ModelToolCall, content: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tool_call.id or tool_call.name,
        "name": tool_call.name,
        "content": content,
    }


def _serialize_arguments(arguments: Any) -> str:
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments or {}, ensure_ascii=False, sort_keys=True)


def _contains_loki_tool_call(tool_calls: tuple[ModelToolCall, ...]) -> bool:
    return any(tool_call.name not in CODE_TOOL_NAMES for tool_call in tool_calls)


def _can_start_code_investigation(config: LokiSentinelConfig, triggers: list[Any]) -> bool:
    return bool(config.code_investigation.enabled and config.codebases and triggers)


def _signal_context_message(signal_findings: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "role": "system",
        "content": (
            "Configured Loki signal extraction found a high-confidence code-search trigger. "
            "Read-only code_search and code_read are now available only for configured "
            "allowlisted codebases. Use code evidence only from supplied tool results and "
            "produce a repair proposal without writing files.\n"
            f"signal_findings={json.dumps(signal_findings, ensure_ascii=False, sort_keys=True)}"
        ),
    }


def _code_search_context_message(args: Mapping[str, Any], result: str) -> dict[str, Any]:
    return {
        "role": "system",
        "content": (
            "Automatic read-only code_search was run because a configured signal triggered "
            "investigation. Cite returned paths/snippets when useful; do not claim code was "
            "modified and do not request write/shell/git/package-manager actions.\n"
            f"code_search_args={json.dumps(dict(args), ensure_ascii=False, sort_keys=True)}\n"
            f"code_search_result={result}"
        ),
    }


def _ensure_response_contract(text: str) -> str:
    stripped = str(text or "").strip()
    if stripped and all(label in stripped for label in RESPONSE_CONTRACT_LABELS):
        return stripped

    conclusion = stripped or "未提供。"
    values = {
        "结论": conclusion,
        "范围": "未提供。",
        "日志证据": "未提供。",
        "代码证据": "未执行。",
        "可能根因": "未提供。",
        "修复方案": "未提供。",
        "验证建议": "未提供。",
    }
    return "\n".join(f"{label}：{values[label]}" for label in RESPONSE_CONTRACT_LABELS)
