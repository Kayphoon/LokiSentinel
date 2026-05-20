"""Async platform adapter contract for gateway integrations."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from loki_sentinel.gateway.models import MessageEvent, MessageReply, SendResult
from loki_sentinel.gateway.session import SessionSource

MessageHandler = Callable[
    [MessageEvent],
    Awaitable[MessageReply | str | None] | MessageReply | str | None,
]


class BasePlatformAdapter:
    """Base class for concrete messaging platform adapters."""

    def __init__(self, platform: str) -> None:
        self.platform = platform
        self._message_handler: MessageHandler | None = None

    def set_message_handler(self, handler: MessageHandler | None) -> None:
        """Install the gateway runner hook for inbound message events."""
        self._message_handler = handler

    async def connect(self) -> bool:
        """Connect to the platform and start receiving messages."""
        raise NotImplementedError

    async def disconnect(self) -> None:
        """Disconnect from the platform and release resources."""
        raise NotImplementedError

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        """Send a text message to a platform chat/channel."""
        raise NotImplementedError

    async def send_typing(self, chat_id: str) -> None:
        """Send a typing indicator when supported by the platform."""
        raise NotImplementedError

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        """Return platform chat metadata for *chat_id*."""
        raise NotImplementedError

    async def handle_message(self, event: MessageEvent) -> MessageReply | str | None:
        """Dispatch an inbound event to the installed gateway message handler."""
        if self._message_handler is None:
            return None
        result = self._message_handler(event)
        if inspect.isawaitable(result):
            return await result
        return result

    def build_source(
        self,
        chat_id: str,
        *,
        chat_type: str = "dm",
        thread_id: str | None = None,
    ) -> SessionSource:
        """Build the canonical source shape used by session key helpers."""
        return SessionSource(
            platform=self.platform,
            chat_type=chat_type,
            chat_id=str(chat_id),
            thread_id=str(thread_id) if thread_id else None,
        )
