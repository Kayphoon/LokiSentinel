import asyncio
import json
from collections.abc import Callable, Mapping
from typing import Any

from loki_sentinel.config import FeishuConfig
from loki_sentinel.gateway.adapters.feishu import (
    UNSUPPORTED_MESSAGE_REPLY,
    FeishuAdapter,
    build_text_content,
)
from loki_sentinel.gateway.models import MessageReply, MessageType, SendResult


class FakeFeishuClient:
    def __init__(self) -> None:
        self.handler: Callable[[Any], None] | None = None
        self.started = False
        self.stopped = False
        self.replies: list[dict[str, Any]] = []

    def register_message_handler(self, handler: Callable[[Any], None]) -> None:
        self.handler = handler

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def reply_text(
        self,
        message_id: str,
        text: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        content = build_text_content(text)
        self.replies.append(
            {
                "message_id": message_id,
                "text": text,
                "msg_type": "text",
                "content": content,
                "metadata": dict(metadata or {}),
            }
        )
        return SendResult(
            success=True,
            destination="origin",
            message_id=f"reply-{len(self.replies)}",
            metadata={"msg_type": "text", "content": content},
        )

    def emit(self, event: dict[str, Any]) -> None:
        if self.handler is None:
            raise AssertionError("handler not registered")
        self.handler(event)


def _config(**overrides: Any) -> FeishuConfig:
    data = {
        "app_id": "cli_test",
        "app_secret": "secret_test",
        "domain": "feishu",
        "allowed_users": [],
        "allowed_chats": [],
    }
    data.update(overrides)
    return FeishuConfig(**data)


def _text_event(
    *,
    message_id: str = "om_test_001",
    chat_id: str = "oc_test_001",
    text: str = "查最近 1 小时 error",
    chat_type: str = "p2p",
    sender_open_id: str = "ou_test_001",
    sender_user_id: str = "u_test_001",
    mentions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return _event(
        message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        message_type="text",
        content={"text": text},
        sender_open_id=sender_open_id,
        sender_user_id=sender_user_id,
        mentions=mentions,
    )


def _event(
    *,
    message_id: str,
    chat_id: str,
    chat_type: str = "p2p",
    message_type: str = "text",
    content: dict[str, Any] | str | None = None,
    sender_open_id: str = "ou_test_001",
    sender_user_id: str = "u_test_001",
    mentions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload_content = (
        content if isinstance(content, str) else json.dumps(content or {}, ensure_ascii=False)
    )
    return {
        "schema": "p2",
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_id": {
                    "open_id": sender_open_id,
                    "user_id": sender_user_id,
                    "union_id": "on_test_001",
                },
                "sender_type": "user",
            },
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": message_type,
                "content": payload_content,
                "mentions": mentions or [],
            },
        },
    }


async def _wait_until(predicate: Callable[[], bool]) -> None:
    for _ in range(50):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting for adapter callback")


def test_feishu_text_event_normalizes_to_message_event(tmp_path) -> None:
    async def scenario() -> tuple[list[Any], FakeFeishuClient]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=client, home=tmp_path)
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event))

        await adapter.connect()
        client.emit(
            _text_event(
                message_id="om_test_001",
                chat_id="oc_test_001",
                text="查最近 1 小时 error",
            )
        )
        await _wait_until(lambda: len(events) == 1)
        await adapter.disconnect()
        return events, client

    events, client = asyncio.run(scenario())

    assert client.started is True
    assert client.stopped is True
    event = events[0]
    assert event.text == "查最近 1 小时 error"
    assert event.message_id == "om_test_001"
    assert event.message_type is MessageType.TEXT
    assert event.source.platform == "feishu"
    assert event.source.chat_type == "p2p"
    assert event.source.chat_id == "oc_test_001"
    assert event.metadata["message_type"] == "text"
    assert event.metadata["sender_ids"] == ["on_test_001", "ou_test_001", "u_test_001"]


def test_group_message_without_bot_mention_is_ignored(tmp_path) -> None:
    async def scenario() -> tuple[list[Any], FakeFeishuClient]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(
            _config(),
            client=client,
            home=tmp_path,
            bot_open_id="ou_bot_001",
        )
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event) or "should not reply")

        await adapter.dispatch_event(
            _text_event(message_id="om_group_001", chat_type="group", mentions=[])
        )
        return events, client

    events, client = asyncio.run(scenario())

    assert events == []
    assert client.replies == []


def test_group_message_with_mention_but_no_configured_bot_identity_is_ignored(tmp_path) -> None:
    async def scenario() -> list[Any]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=client, home=tmp_path)
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event) or "should not reply")

        await adapter.dispatch_event(
            _text_event(
                message_id="om_group_unconfigured_001",
                chat_type="group",
                text='<at user_id="ou_bot_001">Loki</at> 查最近 1 小时 error',
                mentions=[{"id": {"open_id": "ou_bot_001"}, "name": "Loki"}],
            )
        )
        return events

    events = asyncio.run(scenario())

    assert events == []


def test_duplicate_message_id_is_suppressed(tmp_path) -> None:
    async def scenario() -> tuple[list[Any], FakeFeishuClient, FakeFeishuClient]:
        first_client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=first_client, home=tmp_path)
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event) or "answer")
        event = _text_event(message_id="om_duplicate_001")

        await adapter.dispatch_event(event)
        await adapter.dispatch_event(event)

        second_client = FakeFeishuClient()
        restarted = FeishuAdapter(_config(), client=second_client, home=tmp_path)
        restarted.set_message_handler(lambda event: events.append(event) or "answer")
        await restarted.dispatch_event(event)
        return events, first_client, second_client

    events, first_client, second_client = asyncio.run(scenario())

    dedup_payload = json.loads((tmp_path / "feishu_seen_message_ids.json").read_text())
    assert [event.message_id for event in events] == ["om_duplicate_001"]
    assert len(first_client.replies) == 1
    assert second_client.replies == []
    assert dedup_payload == {"message_ids": ["om_duplicate_001"]}


def test_reply_uses_original_message_id(tmp_path) -> None:
    async def scenario() -> FakeFeishuClient:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=client, home=tmp_path)
        adapter.set_message_handler(lambda _event: MessageReply(text="定位到 3 条 error"))

        await adapter.dispatch_event(_text_event(message_id="om_reply_001"))
        return client

    client = asyncio.run(scenario())

    assert client.replies == [
        {
            "message_id": "om_reply_001",
            "text": "定位到 3 条 error",
            "msg_type": "text",
            "content": '{"text": "定位到 3 条 error"}',
            "metadata": {"source_message_id": "om_reply_001"},
        }
    ]
    assert json.loads(client.replies[0]["content"]) == {"text": "定位到 3 条 error"}


def test_image_message_gets_unsupported_reply(tmp_path) -> None:
    async def scenario() -> tuple[list[Any], FakeFeishuClient]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=client, home=tmp_path)
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event) or "should not run")

        await adapter.dispatch_event(
            _event(
                message_id="om_image_001",
                chat_id="oc_image_001",
                message_type="image",
                content={"image_key": "img_v2_test"},
            )
        )
        return events, client

    events, client = asyncio.run(scenario())

    assert events == []
    assert len(client.replies) == 1
    reply = client.replies[0]
    assert reply["message_id"] == "om_image_001"
    assert reply["text"] == UNSUPPORTED_MESSAGE_REPLY
    assert reply["msg_type"] == "text"
    assert json.loads(reply["content"]) == {"text": UNSUPPORTED_MESSAGE_REPLY}
    assert reply["metadata"]["unsupported"] is True
    assert reply["metadata"]["message_type"] == "image"
    assert reply["metadata"]["message_id"] == "om_image_001"
    assert reply["metadata"]["content"] == {"image_key": "img_v2_test"}


def test_group_message_with_bot_mention_is_handled(tmp_path) -> None:
    async def scenario() -> list[Any]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(
            _config(),
            client=client,
            home=tmp_path,
            bot_open_id="ou_bot_001",
        )
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event))

        await adapter.dispatch_event(
            _text_event(
                message_id="om_group_mentioned_001",
                chat_type="group",
                text='<at user_id="ou_bot_001">Loki</at> 查最近 1 小时 error',
                mentions=[{"id": {"open_id": "ou_bot_001"}, "name": "Loki"}],
            )
        )
        return events

    events = asyncio.run(scenario())

    assert len(events) == 1
    assert events[0].text == "查最近 1 小时 error"
    assert events[0].source.chat_type == "group"


def test_allowed_users_and_chats_are_enforced(tmp_path) -> None:
    async def scenario() -> list[str]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(
            _config(allowed_users=["ou_allowed"], allowed_chats=["oc_allowed"]),
            client=client,
            home=tmp_path,
        )
        handled: list[str] = []
        adapter.set_message_handler(lambda event: handled.append(event.message_id or ""))

        await adapter.dispatch_event(
            _text_event(message_id="om_wrong_user", chat_id="oc_allowed", sender_open_id="ou_other")
        )
        await adapter.dispatch_event(
            _text_event(message_id="om_wrong_chat", chat_id="oc_other", sender_open_id="ou_allowed")
        )
        await adapter.dispatch_event(
            _text_event(message_id="om_allowed", chat_id="oc_allowed", sender_open_id="ou_allowed")
        )
        return handled

    handled = asyncio.run(scenario())

    assert handled == ["om_allowed"]


def test_post_message_normalizes_to_text(tmp_path) -> None:
    async def scenario() -> list[Any]:
        client = FakeFeishuClient()
        adapter = FeishuAdapter(_config(), client=client, home=tmp_path)
        events: list[Any] = []
        adapter.set_message_handler(lambda event: events.append(event))

        await adapter.dispatch_event(
            _event(
                message_id="om_post_001",
                chat_id="oc_post_001",
                message_type="post",
                content={
                    "zh_cn": {
                        "content": [
                            [
                                {"tag": "text", "text": "查最近"},
                                {"tag": "text", "text": "1 小时 error"},
                            ]
                        ]
                    }
                },
            )
        )
        return events

    events = asyncio.run(scenario())

    assert len(events) == 1
    assert events[0].text == "查最近 1 小时 error"
    assert events[0].metadata["message_type"] == "post"
