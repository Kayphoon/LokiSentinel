import json

from loki_sentinel.agent import AgentState, LokiSentinelAgent
from loki_sentinel.config import (
    CodebaseConfig,
    CodeInvestigationConfig,
    LimitsConfig,
    LokiSentinelConfig,
    SignalExtractionConfig,
    SignalRuleConfig,
)
from loki_sentinel.model import ModelReply, ModelToolCall

CONTRACT_WITH_CODE = "\n".join(
    [
        "结论：payment 出现 PaymentTimeoutError。",
        "范围：payment 最近 5 分钟。",
        "日志证据：PaymentTimeoutError 出现在 error 日志。",
        "代码证据：repo:src/handler.py 定义了 PaymentTimeoutError。",
        "可能根因：下游支付依赖超时未被降级。",
        "修复方案：在 handler 中增加超时兜底和重试退避计划。",
        "验证建议：复查同一时间窗日志并补充单元测试。",
    ]
)


CONTRACT_LOG_ONLY = "\n".join(
    [
        "结论：payment 有一条 warning。",
        "范围：payment 最近 5 分钟。",
        "日志证据：发现 slow query warning。",
        "代码证据：未执行。",
        "可能根因：查询变慢。",
        "修复方案：先观察。",
        "验证建议：继续查询日志。",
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
    def __init__(self, result: str) -> None:
        self.result = result
        self.calls = []

    def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


def _loki_result(line: str, *, level: str = "error") -> str:
    return json.dumps(
        {
            "ok": True,
            "data": {
                "status": "success",
                "data": {
                    "result": [
                        {
                            "stream": {"app": "payment", "level": level},
                            "values": [["1", line]],
                        }
                    ]
                },
            },
        },
        ensure_ascii=False,
    )


def _config(repo, *, trigger: bool = True, min_occurrences: int = 1) -> LokiSentinelConfig:
    return LokiSentinelConfig(
        limits=LimitsConfig(max_tool_iterations=4),
        signal_extraction=SignalExtractionConfig(
            thresholds={"min_occurrences": 1, "min_confidence": "high"},
            error_types={
                "application_exception": SignalRuleConfig(
                    severity_fields=["level"],
                    severity_values=["error"],
                    regex=["(?P<exception>PaymentTimeoutError)"],
                    trigger_code_search=trigger,
                    min_occurrences=min_occurrences,
                )
            },
        ),
        codebases=[
            CodebaseConfig(name="repo", path=str(repo), services=["payment"], include=["src/**"])
        ],
        code_investigation=CodeInvestigationConfig(
            enabled=True,
            max_search_results=5,
            max_file_bytes=10_000,
            max_read_lines=50,
            show_absolute_paths=False,
        ),
    )


def _tool_names(call: dict) -> set[str]:
    return {tool["function"]["name"] for tool in call["tools"]}


def test_agent_generates_fix_plan_without_file_writes(tmp_path) -> None:
    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "handler.py").write_text(
        "class PaymentTimeoutError(Exception):\n    pass\n",
        encoding="utf-8",
    )
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(ModelToolCall("loki_query", {"query": '{app="payment"}'}, id="call-1"),)
            ),
            ModelReply(final_text=CONTRACT_WITH_CODE),
        ]
    )
    dispatcher = RecordingDispatcher(
        _loki_result('{"level":"error","message":"PaymentTimeoutError: down"}')
    )
    agent = LokiSentinelAgent(
        _config(repo),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path / "home",
    )

    result = agent.run("session-code", "查询 payment 最近 5 分钟 error 日志")

    assert dispatcher.calls == [("loki_query", {"query": '{app="payment"}'})]
    assert "repo:src/handler.py" in result.reply
    assert "修复方案" in result.reply
    assert result.signal_findings[0]["trigger_code_search"] is True
    assert AgentState.SYNTHESIZE_DIAGNOSIS.value in result.state_transitions
    assert _tool_names(model.calls[0]) == {
        "loki_query",
        "loki_query_range",
        "loki_labels",
        "loki_label_values",
    }
    assert "code_search" in _tool_names(model.calls[1])
    assert "code_read" in _tool_names(model.calls[1])
    assert not ({"write_file", "patch", "shell", "git"} & _tool_names(model.calls[1]))
    code_results = [item for item in result.tool_results if item["name"] == "code_search"]
    assert code_results and code_results[0]["auto"] is True
    decoded = json.loads(code_results[0]["content"])
    assert decoded["ok"] is True
    assert decoded["data"]["results"][0]["path"] == "repo:src/handler.py"


def test_agent_does_not_expose_code_tools_without_signal_trigger(tmp_path) -> None:
    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "handler.py").write_text(
        "class PaymentTimeoutError(Exception):\n    pass\n",
        encoding="utf-8",
    )
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(ModelToolCall("loki_query", {"query": '{app="payment"}'}, id="call-1"),)
            ),
            ModelReply(final_text=CONTRACT_LOG_ONLY),
        ]
    )
    dispatcher = RecordingDispatcher(
        _loki_result(
            '{"level":"error","message":"PaymentTimeoutError: once"}',
            level="error",
        )
    )
    agent = LokiSentinelAgent(
        _config(repo, min_occurrences=2),
        model_client=model,
        tool_dispatcher=dispatcher,
        home=tmp_path / "home",
    )

    result = agent.run("session-no-code", "查询 payment 最近 5 分钟 warning 日志")

    assert result.signal_findings[0]["trigger_code_search"] is False
    assert all(item["name"] != "code_search" for item in result.tool_results)
    assert "code_search" not in _tool_names(model.calls[1])
    assert AgentState.SYNTHESIZE_LOG_ONLY_REPLY.value in result.state_transitions
