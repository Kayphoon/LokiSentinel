import asyncio
import inspect
from collections.abc import Mapping
from typing import Any

from loki_sentinel.gateway.base import BasePlatformAdapter
from loki_sentinel.gateway.delivery import MAX_PLATFORM_REPLY_CHARS, DeliveryRouter
from loki_sentinel.gateway.models import MessageEvent, MessageReply, SendResult
from loki_sentinel.gateway.session import SessionSource


class FakeAdapter(BasePlatformAdapter):
    def __init__(self) -> None:
        super().__init__("feishu")
        self.calls: list[dict[str, Any]] = []

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        self.calls.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_to": reply_to,
                "metadata": dict(metadata or {}),
            }
        )
        return SendResult(success=True, message_id="sent-1", metadata={"adapter": "fake"})


def _event(text: str = "question") -> MessageEvent:
    return MessageEvent(
        text=text,
        message_id="incoming-1",
        source=SessionSource(
            platform="feishu",
            chat_type="group",
            chat_id="chat-1",
            thread_id="thread-1",
        ),
    )


def test_delivery_origin_calls_source_adapter_send(tmp_path) -> None:
    adapter = FakeAdapter()
    router = DeliveryRouter({"feishu": adapter}, home=tmp_path)

    result = asyncio.run(router.deliver(MessageReply(text="answer"), event=_event()))

    assert result.success is True
    assert result.destination == "origin"
    assert result.channel == "chat-1"
    assert result.message_id == "sent-1"
    assert adapter.calls == [
        {
            "chat_id": "chat-1",
            "text": "answer",
            "reply_to": "incoming-1",
            "metadata": {"thread_id": "thread-1"},
        }
    ]


def test_delivery_truncates_platform_output_and_preserves_full_text(tmp_path) -> None:
    adapter = FakeAdapter()
    router = DeliveryRouter({"feishu": adapter}, home=tmp_path)
    full_text = "x" * (MAX_PLATFORM_REPLY_CHARS + 25)

    result = asyncio.run(router.deliver(MessageReply(text=full_text), event=_event()))

    sent_text = adapter.calls[0]["text"]
    assert len(sent_text) == MAX_PLATFORM_REPLY_CHARS
    assert sent_text == full_text[:MAX_PLATFORM_REPLY_CHARS]
    assert result.truncated is True
    assert result.metadata["full_text"] == full_text
    assert result.metadata["sent_text"] == sent_text
    assert result.metadata["full_length"] == MAX_PLATFORM_REPLY_CHARS + 25
    assert result.metadata["sent_length"] == MAX_PLATFORM_REPLY_CHARS


def test_delivery_local_writes_full_text_to_outbox(tmp_path) -> None:
    router = DeliveryRouter(home=tmp_path)
    full_text = "local output"

    result = asyncio.run(
        router.deliver(MessageReply(text=full_text, destination="local"), event=_event())
    )

    path = tmp_path / "outbox" / "loki_feishu_group_chat-1_thread-1.txt"
    assert result.success is True
    assert result.destination == "local"
    assert result.path == str(path)
    assert path.read_text(encoding="utf-8") == full_text
    assert result.metadata["full_text"] == full_text


def test_base_adapter_contract_methods_are_async() -> None:
    for method_name in (
        "connect",
        "disconnect",
        "send",
        "send_typing",
        "get_chat_info",
        "handle_message",
    ):
        assert inspect.iscoroutinefunction(getattr(BasePlatformAdapter, method_name))
