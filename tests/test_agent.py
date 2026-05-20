import json

from loki_sentinel.agent import AgentState, LokiSentinelAgent
from loki_sentinel.config import LimitsConfig, LokiSentinelConfig
from loki_sentinel.model import ModelReply, ModelToolCall
from loki_sentinel.state import load_session

CONTRACT_REPLY = "\n".join(
    [
        "结论：api 出现错误。",
        "范围：api 最近 5 分钟。",
        "日志证据：发现 error 日志。",
        "代码证据：未执行。",
        "可能根因：下游超时。",
        "修复方案：检查依赖。",
        "验证建议：重新查询同一时间窗。",
    ]
)


class FakeModel:
    def __init__(self, replies: list[ModelReply]) -> None:
        self.replies = list(replies)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if not self.replies:
            raise AssertionError("No fake model replies remain")
        return self.replies.pop(0)


class RecordingDispatcher:
    def __init__(self, result: str = '{"ok": true, "data": ["error"]}') -> None:
        self.result = result
        self.calls = []

    def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


def _config(max_tool_iterations: int = 3) -> LokiSentinelConfig:
    return LokiSentinelConfig(limits=LimitsConfig(max_tool_iterations=max_tool_iterations))


def test_agent_executes_loki_tool_then_replies(tmp_path) -> None:
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(
                    ModelToolCall("loki_query", {"query": '{app="api"}', "limit": 2}, id="call-1"),
                )
            ),
            ModelReply(final_text=CONTRACT_REPLY),
        ]
    )
    dispatcher = RecordingDispatcher()
    agent = LokiSentinelAgent(
        _config(),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path,
    )

    result = agent.run(
        "session-1",
        "查询 api 最近 5 分钟 error 日志",
        source={"platform": "feishu", "chat_id": "chat-1"},
    )

    assert dispatcher.calls == [("loki_query", {"query": '{app="api"}', "limit": 2})]
    assert result.reply == CONTRACT_REPLY
    assert result.error is None
    assert json.loads(result.tool_results[0]["content"])["ok"] is True
    assert model.calls[0]["tools"][0]["function"]["name"] == "loki_query"
    persisted = load_session("session-1", home=tmp_path)
    assert [message["role"] for message in persisted["messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


def test_agent_stops_after_max_tool_iterations(tmp_path) -> None:
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(ModelToolCall("loki_query", {"query": '{app="api"}'}, id="call-1"),)
            ),
            ModelReply(
                tool_calls=(ModelToolCall("loki_query", {"query": '{app="api"}'}, id="call-2"),)
            ),
        ]
    )
    dispatcher = RecordingDispatcher()
    agent = LokiSentinelAgent(
        _config(max_tool_iterations=1),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path,
    )

    result = agent.run("session-max", "查询 api 最近 5 分钟 error 日志")

    assert dispatcher.calls == [("loki_query", {"query": '{app="api"}'})]
    assert result.error == {
        "code": "max_tool_iterations",
        "message": "已达到 Loki 工具调用上限，已停止继续查询。",
        "max_tool_iterations": 1,
    }
    assert AgentState.MAX_TOOL_ITERATIONS.value in result.state_transitions
    assert "max_tool_iterations" in json.dumps(result.error, ensure_ascii=False)
    for label in ("结论", "范围", "日志证据", "代码证据", "可能根因", "修复方案", "验证建议"):
        assert label in result.reply


def test_agent_asks_clarification_when_query_scope_is_missing(tmp_path) -> None:
    model = FakeModel([ModelReply(final_text=CONTRACT_REPLY)])
    dispatcher = RecordingDispatcher()
    agent = LokiSentinelAgent(
        _config(),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path,
    )

    result = agent.run("session-clarify", "查全部日志")

    assert "请补充" in result.reply
    assert "服务/应用" in result.reply
    assert model.calls == []
    assert dispatcher.calls == []
    assert result.state_transitions == [
        AgentState.RECEIVE_MESSAGE.value,
        AgentState.BUILD_CONTEXT.value,
        AgentState.ASK_CLARIFICATION.value,
        AgentState.REPLY_FEISHU.value,
        AgentState.PERSIST.value,
    ]


def test_agent_reply_uses_response_contract(tmp_path) -> None:
    model = FakeModel([ModelReply(final_text="api 有错误")])
    agent = LokiSentinelAgent(_config(), model_client=model, home=tmp_path)

    result = agent.run("session-contract", "查询 api 最近 5 分钟 error 日志")

    for label in ("结论", "范围", "日志证据", "代码证据", "可能根因", "修复方案", "验证建议"):
        assert label in result.reply
    assert "api 有错误" in result.reply
    assert "未执行" in result.reply


def test_agent_exposes_deterministic_state_transitions_for_log_only_answer(tmp_path) -> None:
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(ModelToolCall("loki_query", {"query": '{app="api"}'}, id="call-1"),)
            ),
            ModelReply(final_text=CONTRACT_REPLY),
        ]
    )
    dispatcher = RecordingDispatcher()
    agent = LokiSentinelAgent(
        _config(),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path,
    )

    result = agent.run("session-states", "查询 api 最近 5 分钟 error 日志")

    assert AgentState.SYNTHESIZE_DIAGNOSIS.value == "SYNTHESIZE_DIAGNOSIS"
    assert result.state_transitions == [
        AgentState.RECEIVE_MESSAGE.value,
        AgentState.BUILD_CONTEXT.value,
        AgentState.LOKI_QUERY.value,
        AgentState.EXTRACT_SIGNALS.value,
        AgentState.SYNTHESIZE_LOG_ONLY_REPLY.value,
        AgentState.REPLY_FEISHU.value,
        AgentState.PERSIST.value,
    ]
