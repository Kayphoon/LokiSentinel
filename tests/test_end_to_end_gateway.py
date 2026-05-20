import asyncio
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loki_sentinel.agent import AgentResult, LokiSentinelAgent
from loki_sentinel.config import (
    CodebaseConfig,
    CodeInvestigationConfig,
    FeishuConfig,
    LimitsConfig,
    LokiSentinelConfig,
    SignalExtractionConfig,
    SignalRuleConfig,
)
from loki_sentinel.gateway.adapters.feishu import FeishuAdapter, build_text_content
from loki_sentinel.gateway.models import SendResult
from loki_sentinel.gateway.runner import GatewayRunner
from loki_sentinel.model import ModelReply, ModelToolCall

FINAL_REPLY = "\n".join(
    [
        "结论：最近 1 小时 error 日志显示 PaymentTimeoutError。",
        "范围：Feishu 请求 查最近 1 小时 error 日志，对应 payment 服务 Loki 查询。",
        "日志证据：Loki 返回 PaymentTimeoutError: checkout timeout，level=error。",
        "代码证据：repo:src/handler.py 中 PaymentTimeoutError 由 checkout 超时路径抛出。",
        "可能根因：checkout 下游依赖超时未被兜底处理。",
        "修复方案：为 checkout 调用增加超时兜底、重试退避和错误日志字段。",
        "验证建议：复查同一 LogQL 时间窗并补充 PaymentTimeoutError 单元测试。",
    ]
)


class FakeFeishuClient:
    def __init__(self) -> None:
        self.handler: Callable[[Any], None] | None = None
        self.replies: list[dict[str, Any]] = []

    def register_message_handler(self, handler: Callable[[Any], None]) -> None:
        self.handler = handler

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def reply_text(
        self,
        message_id: str,
        text: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        self.replies.append(
            {
                "message_id": message_id,
                "text": text,
                "content": build_text_content(text),
                "metadata": dict(metadata or {}),
            }
        )
        return SendResult(
            success=True,
            destination="origin",
            message_id=f"reply-{len(self.replies)}",
            metadata={"content": build_text_content(text)},
        )


class FakeModel:
    def __init__(self, replies: list[ModelReply]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> ModelReply:
        self.calls.append(kwargs)
        if not self.replies:
            raise AssertionError("No fake model replies remain")
        return self.replies.pop(0)


class RecordingLokiDispatcher:
    def __init__(self, result: str) -> None:
        self.result = result
        self.calls: list[tuple[str, Any]] = []

    def __call__(self, name: str, arguments: Any) -> str:
        self.calls.append((name, arguments))
        return self.result


class RecordingAgent(LokiSentinelAgent):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.results: list[AgentResult] = []

    def handle_message(
        self,
        session_id: str,
        user_message: str,
        *,
        source: Mapping[str, Any] | str | None = None,
    ) -> AgentResult:
        result = super().handle_message(session_id, user_message, source=source)
        self.results.append(result)
        return result


def _tool_names(call: dict[str, Any]) -> set[str]:
    return {tool["function"]["name"] for tool in call["tools"]}


def _text_event() -> dict[str, Any]:
    return {
        "schema": "p2",
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_id": {
                    "open_id": "ou_test_001",
                    "user_id": "u_test_001",
                    "union_id": "on_test_001",
                },
                "sender_type": "user",
            },
            "message": {
                "message_id": "om_test_001",
                "chat_id": "oc_test_001",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "查最近 1 小时 error 日志"}, ensure_ascii=False),
                "mentions": [],
            },
        },
    }


def _loki_result() -> str:
    return json.dumps(
        {
            "ok": True,
            "data": {
                "status": "success",
                "data": {
                    "result": [
                        {
                            "stream": {"service": "payment", "level": "error"},
                            "values": [
                                [
                                    "1",
                                    json.dumps(
                                        {
                                            "level": "error",
                                            "message": "PaymentTimeoutError: checkout timeout",
                                            "trace_id": "trace-test-001",
                                        }
                                    ),
                                ]
                            ],
                        }
                    ]
                },
            },
        },
        ensure_ascii=False,
    )


def _config(repo: Path) -> LokiSentinelConfig:
    return LokiSentinelConfig(
        feishu=FeishuConfig(app_id="cli_test", app_secret="secret_test"),
        limits=LimitsConfig(max_tool_iterations=4),
        signal_extraction=SignalExtractionConfig(
            thresholds={"min_occurrences": 1, "min_confidence": "high"},
            error_types={
                "application_exception": SignalRuleConfig(
                    severity_fields=["level"],
                    severity_values=["error"],
                    regex=["(?P<exception>PaymentTimeoutError)"],
                    trigger_code_search=True,
                    min_occurrences=1,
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


def test_feishu_text_to_loki_code_investigation_to_feishu_reply(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "handler.py").write_text(
        "class PaymentTimeoutError(Exception):\n"
        "    pass\n\n"
        "def checkout():\n"
        "    raise PaymentTimeoutError('checkout timeout')\n",
        encoding="utf-8",
    )
    home = tmp_path / "home"
    config = _config(repo)
    client = FakeFeishuClient()
    adapter = FeishuAdapter(config.feishu, client=client, home=home)
    model = FakeModel(
        [
            ModelReply(
                tool_calls=(
                    ModelToolCall(
                        "loki_query_range",
                        {
                            "query": '{service="payment"} |= "error"',
                            "start": "now-1h",
                            "end": "now",
                            "limit": 20,
                        },
                        id="call-loki",
                    ),
                )
            ),
            ModelReply(
                tool_calls=(
                    ModelToolCall(
                        "code_read",
                        {"path": "src/handler.py", "codebase": "repo", "limit": 20},
                        id="call-code-read",
                    ),
                )
            ),
            ModelReply(final_text=FINAL_REPLY),
        ]
    )
    loki_dispatcher = RecordingLokiDispatcher(_loki_result())

    def agent_factory(app_config: LokiSentinelConfig, *, home: Path) -> RecordingAgent:
        return RecordingAgent(
            app_config,
            model_client=model,
            tool_dispatcher=loki_dispatcher,
            home=home,
        )

    runner = GatewayRunner(
        config=config,
        home=home,
        setup_logging_fn=lambda **_kwargs: home / "logs" / "loki-sentinel.log",
        agent_factory=agent_factory,
        adapter_factory=lambda *_args, **_kwargs: adapter,
        signal_installer=lambda *_args, **_kwargs: lambda: None,
    )
    runner.config = config
    runner._build_components()

    event = asyncio.run(adapter.dispatch_event(_text_event()))

    assert event is not None
    assert event.text == "查最近 1 小时 error 日志"
    assert event.message_id == "om_test_001"
    assert event.session_key == "loki:feishu:p2p:oc_test_001"
    assert loki_dispatcher.calls == [
        (
            "loki_query_range",
            {
                "query": '{service="payment"} |= "error"',
                "start": "now-1h",
                "end": "now",
                "limit": 20,
            },
        )
    ]
    assert len(client.replies) == 1
    reply = client.replies[0]
    assert reply["message_id"] == "om_test_001"
    assert "日志证据" in reply["text"]
    assert "代码证据" in reply["text"]
    assert "修复方案" in reply["text"]
    assert json.loads(reply["content"])["text"] == reply["text"]

    assert isinstance(runner.agent, RecordingAgent)
    result = runner.agent.results[0]
    assert result.signal_findings[0]["trigger_code_search"] is True
    assert [item["name"] for item in result.tool_results] == [
        "loki_query_range",
        "code_search",
        "code_read",
    ]
    code_search = json.loads(result.tool_results[1]["content"])
    code_read = json.loads(result.tool_results[2]["content"])
    assert code_search["data"]["results"][0]["path"] == "repo:src/handler.py"
    assert code_read["data"]["path"] == "repo:src/handler.py"
    assert _tool_names(model.calls[0]) == {
        "loki_query",
        "loki_query_range",
        "loki_labels",
        "loki_label_values",
    }
    assert {"code_search", "code_read"} <= _tool_names(model.calls[1])
