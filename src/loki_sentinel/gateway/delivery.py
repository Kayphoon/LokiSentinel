"""Delivery routing for platform-neutral gateway replies."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from loki_sentinel.constants import get_loki_sentinel_home
from loki_sentinel.gateway.base import BasePlatformAdapter
from loki_sentinel.gateway.models import MessageEvent, MessageReply, SendResult
from loki_sentinel.gateway.session import SessionSource, build_session_key

MAX_PLATFORM_REPLY_CHARS = 4000


class DeliveryRouter:
    """Route replies either to their origin adapter or the local outbox."""

    def __init__(
        self,
        adapters: Mapping[str, BasePlatformAdapter] | None = None,
        *,
        home: Path | None = None,
    ) -> None:
        self.adapters = dict(adapters or {})
        self.home = home

    async def deliver(
        self,
        reply: MessageReply,
        *,
        event: MessageEvent | None = None,
        source: SessionSource | None = None,
    ) -> SendResult:
        """Deliver *reply* to ``origin`` or ``local``."""
        origin = source or (event.source if event else None)
        destination = reply.destination.strip().lower()
        if destination == "origin":
            if origin is None:
                return SendResult(
                    success=False,
                    destination="origin",
                    error="origin delivery requires a message event or source",
                    metadata=_result_metadata(reply.text, reply.text, None, truncated=False),
                )
            return await self._deliver_origin(reply, origin, event)
        if destination == "local":
            return self._deliver_local(reply, origin)
        return SendResult(
            success=False,
            destination=reply.destination,
            error=f"unsupported delivery destination: {reply.destination}",
            metadata=_result_metadata(reply.text, reply.text, None, truncated=False),
        )

    async def _deliver_origin(
        self,
        reply: MessageReply,
        source: SessionSource,
        event: MessageEvent | None,
    ) -> SendResult:
        adapter = self.adapters.get(source.platform)
        if adapter is None:
            return SendResult(
                success=False,
                destination="origin",
                channel=source.chat_id,
                error=f"no adapter configured for platform: {source.platform}",
                metadata=_result_metadata(reply.text, reply.text, source, truncated=False),
            )

        platform_text, truncated = _platform_text(reply.text)
        send_metadata = dict(reply.metadata)
        if source.thread_id and "thread_id" not in send_metadata:
            send_metadata["thread_id"] = source.thread_id

        adapter_result = await adapter.send(
            source.chat_id,
            platform_text,
            reply_to=event.message_id if event else None,
            metadata=send_metadata or None,
        )
        metadata = _result_metadata(reply.text, platform_text, source, truncated=truncated)
        if adapter_result.metadata:
            metadata["adapter"] = dict(adapter_result.metadata)

        return SendResult(
            success=adapter_result.success,
            destination="origin",
            channel=source.chat_id,
            message_id=adapter_result.message_id,
            truncated=truncated,
            error=adapter_result.error,
            metadata=metadata,
        )

    def _deliver_local(self, reply: MessageReply, source: SessionSource | None) -> SendResult:
        outbox = (self.home or get_loki_sentinel_home()) / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{_outbox_stem(source)}.txt"
        path.write_text(reply.text, encoding="utf-8")
        metadata = _result_metadata(reply.text, reply.text, source, truncated=False)
        metadata["path"] = str(path)
        return SendResult(
            success=True,
            destination="local",
            channel="local",
            path=str(path),
            truncated=False,
            metadata=metadata,
        )


def _platform_text(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_PLATFORM_REPLY_CHARS:
        return text, False
    return text[:MAX_PLATFORM_REPLY_CHARS], True


def _result_metadata(
    full_text: str,
    sent_text: str,
    source: SessionSource | None,
    *,
    truncated: bool,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "full_text": full_text,
        "sent_text": sent_text,
        "full_length": len(full_text),
        "sent_length": len(sent_text),
        "truncated": truncated,
    }
    if source is not None:
        metadata["session_key"] = build_session_key(
            source.platform,
            source.chat_type,
            source.chat_id,
            thread_id=source.thread_id,
        )
        metadata["source"] = {
            "platform": source.platform,
            "chat_type": source.chat_type,
            "chat_id": source.chat_id,
            "thread_id": source.thread_id,
        }
    return metadata


def _outbox_stem(source: SessionSource | None) -> str:
    if source is None:
        return "local"
    session_key = build_session_key(
        source.platform,
        source.chat_type,
        source.chat_id,
        thread_id=source.thread_id,
    )
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", session_key).strip("_") or "local"
