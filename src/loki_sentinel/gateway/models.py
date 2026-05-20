"""Platform-neutral gateway message models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loki_sentinel.gateway.session import SessionSource, build_session_key


class MessageType(StrEnum):
    """Normalized inbound message types understood by the gateway core."""

    TEXT = "text"
    COMMAND = "command"
    IMAGE = "image"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class MessageEvent:
    """Normalized incoming platform message."""

    text: str
    source: SessionSource
    message_type: MessageType = MessageType.TEXT
    message_id: str | None = None
    sender_id: str | None = None
    sender_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    raw: Any = field(default=None, compare=False, repr=False)

    @property
    def session_key(self) -> str:
        """Return the deterministic session key for this event source."""
        return build_session_key(
            self.source.platform,
            self.source.chat_type,
            self.source.chat_id,
            thread_id=self.source.thread_id,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation used by tests and state."""
        return {
            "text": self.text,
            "message_type": self.message_type.value,
            "message_id": self.message_id,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "session_key": self.session_key,
            "source": {
                "platform": self.source.platform,
                "chat_type": self.source.chat_type,
                "chat_id": self.source.chat_id,
                "thread_id": self.source.thread_id,
            },
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class MessageReply:
    """Normalized outbound reply requested by the agent/gateway runner."""

    text: str
    destination: str = "origin"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SendResult:
    """Structured result returned by adapters and delivery routing."""

    success: bool
    destination: str = ""
    channel: str | None = None
    message_id: str | None = None
    path: str | None = None
    truncated: bool = False
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation for tests and state metadata."""
        return {
            "success": self.success,
            "destination": self.destination,
            "channel": self.channel,
            "message_id": self.message_id,
            "path": self.path,
            "truncated": self.truncated,
            "error": self.error,
            "metadata": dict(self.metadata),
        }
