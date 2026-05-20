from loki_sentinel.gateway.models import MessageEvent, MessageType
from loki_sentinel.gateway.session import SessionSource


def test_message_event_builds_session_key() -> None:
    event = MessageEvent(
        text="hello",
        message_type=MessageType.TEXT,
        source=SessionSource(
            platform="feishu",
            chat_type="group",
            chat_id="chat-1",
            thread_id="thread-1",
        ),
    )

    assert event.session_key == "loki:feishu:group:chat-1:thread-1"
    assert event.to_dict()["session_key"] == "loki:feishu:group:chat-1:thread-1"
    assert event.to_dict()["message_type"] == "text"
