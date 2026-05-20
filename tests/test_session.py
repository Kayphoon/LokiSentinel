import pytest

from loki_sentinel.gateway.session import SessionSource, build_session_key, session_key_for_source


def test_session_key_separates_platform_chat_and_thread() -> None:
    base = build_session_key("feishu", "group", "chat-1")
    same_chat_thread = build_session_key("feishu", "group", "chat-1", thread_id="thread-1")
    other_platform = build_session_key("slack", "group", "chat-1", thread_id="thread-1")
    other_chat = build_session_key("feishu", "group", "chat-2", thread_id="thread-1")

    assert base == "loki:feishu:group:chat-1"
    assert same_chat_thread == "loki:feishu:group:chat-1:thread-1"
    assert len({base, same_chat_thread, other_platform, other_chat}) == 4


def test_session_key_for_source_uses_same_format() -> None:
    source = SessionSource(
        platform="feishu",
        chat_type="dm",
        chat_id="open-id",
        thread_id="reply-1",
    )

    assert session_key_for_source(source) == "loki:feishu:dm:open-id:reply-1"


def test_session_key_requires_non_empty_required_parts() -> None:
    with pytest.raises(ValueError):
        build_session_key("feishu", "", "chat-1")
