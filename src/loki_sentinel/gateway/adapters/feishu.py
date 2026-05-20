"""Feishu App Bot WebSocket adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from loki_sentinel.config import FeishuConfig
from loki_sentinel.constants import get_loki_sentinel_home
from loki_sentinel.gateway.base import BasePlatformAdapter
from loki_sentinel.gateway.models import MessageEvent, MessageReply, MessageType, SendResult
from loki_sentinel.gateway.session import SessionSource

FEISHU_MESSAGE_RECEIVE_EVENT = "im.message.receive_v1"
UNSUPPORTED_MESSAGE_REPLY = "暂不支持该消息类型，请发送文本日志查询请求。"
TEXT_MESSAGE_TYPES = {"text", "post"}
FILE_LIKE_MESSAGE_TYPES = {"file", "media", "audio", "merge_forward", "share_chat"}

_MENTION_TAG_RE = re.compile(r"<at\b[^>]*>.*?</at>", flags=re.IGNORECASE | re.DOTALL)
_MISSING = object()

logger = logging.getLogger(__name__)


class FeishuClient(Protocol):
    """Small fakeable seam around the official ``lark-oapi`` SDK."""

    def register_message_handler(self, handler: Callable[[Any], None]) -> None:
        """Register the synchronous SDK event callback."""

    async def start(self) -> None:
        """Start the App Bot WebSocket long connection without blocking callers."""

    async def stop(self) -> None:
        """Stop or detach the underlying WebSocket client when the SDK supports it."""

    async def reply_text(
        self,
        message_id: str,
        text: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        """Reply to an incoming Feishu message using ``msg_type=text``."""


class LarkOapiFeishuClient:
    """Lazy ``lark-oapi`` wrapper used by production code.

    The SDK import stays inside this class so unit tests can inject a fake
    ``FeishuClient`` without importing the real SDK or starting external I/O.
    """

    def __init__(self, app_id: str, app_secret: str, *, domain: str = "feishu") -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.domain = domain or "feishu"
        self._message_handler: Callable[[Any], None] | None = None
        self._rest_client: Any = None
        self._ws_client: Any = None
        self._start_future: asyncio.Future[Any] | None = None

    def register_message_handler(self, handler: Callable[[Any], None]) -> None:
        self._message_handler = handler

    async def start(self) -> None:
        self._ensure_clients()
        if self._start_future is not None and not self._start_future.done():
            return

        loop = asyncio.get_running_loop()
        self._start_future = loop.run_in_executor(None, self._ws_client.start)
        await asyncio.sleep(0)

    async def stop(self) -> None:
        if self._ws_client is not None:
            stop = getattr(self._ws_client, "stop", None) or getattr(self._ws_client, "close", None)
            if callable(stop):
                await asyncio.to_thread(stop)
        if self._start_future is not None:
            self._start_future.cancel()
            self._start_future = None

    async def reply_text(
        self,
        message_id: str,
        text: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        self._ensure_clients()
        _import_lark_oapi()
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        content = build_text_content(text)
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder().content(content).msg_type("text").build()
            )
            .build()
        )
        response = await asyncio.to_thread(self._rest_client.im.v1.message.reply, request)
        response_metadata = {
            "sdk": "lark-oapi",
            "reply_to": message_id,
            "msg_type": "text",
            "content": content,
        }
        if metadata:
            response_metadata["request_metadata"] = dict(metadata)

        success = _sdk_response_success(response)
        if not success:
            return SendResult(
                success=False,
                destination="origin",
                message_id=message_id,
                error=_sdk_response_error(response),
                metadata=response_metadata,
            )

        return SendResult(
            success=True,
            destination="origin",
            message_id=_sdk_response_message_id(response) or message_id,
            metadata=response_metadata,
        )

    def _ensure_clients(self) -> None:
        if self._rest_client is not None and self._ws_client is not None:
            return
        if self._message_handler is None:
            raise RuntimeError("Feishu message handler must be registered before starting")

        lark = _import_lark_oapi()
        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._message_handler)
            .build()
        )
        self._rest_client = self._build_rest_client(lark)
        self._ws_client = lark.ws.Client(
            app_id=self.app_id,
            app_secret=self.app_secret,
            event_handler=event_handler,
        )

    def _build_rest_client(self, lark: Any) -> Any:
        builder = lark.Client.builder().app_id(self.app_id).app_secret(self.app_secret)
        domain_value = _sdk_domain_value(lark, self.domain)
        if domain_value is not None and hasattr(builder, "domain"):
            domain_result = builder.domain(domain_value)
            if domain_result is not None:
                builder = domain_result
        return builder.build()


@dataclass(frozen=True, slots=True)
class _NormalizedFeishuMessage:
    message_id: str | None
    chat_id: str
    chat_type: str
    thread_id: str | None
    message_type: str
    text: str
    sender_id: str | None
    sender_name: str | None
    sender_ids: frozenset[str]
    metadata: dict[str, Any]
    raw: Any
    unsupported: bool = False


class FeishuAdapter(BasePlatformAdapter):
    """Concrete adapter for Feishu App Bot WebSocket message events."""

    def __init__(
        self,
        config: FeishuConfig,
        *,
        client: FeishuClient | None = None,
        home: Path | None = None,
        dedup_path: Path | None = None,
        bot_open_id: str | None = None,
        bot_user_id: str | None = None,
        bot_name: str | None = None,
    ) -> None:
        super().__init__("feishu")
        self.config = config
        self._client = client or LarkOapiFeishuClient(
            config.app_id,
            config.app_secret,
            domain=config.domain,
        )
        self._allowed_users = {part for part in config.allowed_users if part}
        self._allowed_chats = {part for part in config.allowed_chats if part}
        self._bot_open_id = bot_open_id
        self._bot_user_id = bot_user_id
        self._bot_name = bot_name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected = False
        base_home = home or get_loki_sentinel_home()
        self._dedup_path = dedup_path or base_home / "feishu_seen_message_ids.json"
        self._seen_message_ids = self._load_seen_message_ids()
        self._dedup_lock = asyncio.Lock()

    async def connect(self) -> bool:
        """Register the SDK callback and start the WebSocket long connection."""

        self._validate_required_config()
        self._loop = asyncio.get_running_loop()
        self._client.register_message_handler(self._on_sdk_message)
        await self._client.start()
        self._connected = True
        return True

    async def disconnect(self) -> None:
        await self._client.stop()
        self._connected = False

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        """Reply to the incoming Feishu ``message_id`` using the SDK reply API."""

        if not reply_to:
            return SendResult(
                success=False,
                destination="origin",
                channel=chat_id,
                error="feishu replies require reply_to message_id",
                metadata={"platform": "feishu", "chat_id": chat_id},
            )

        result = await self._client.reply_text(reply_to, text, metadata=metadata)
        result_metadata = dict(result.metadata)
        result_metadata.setdefault("reply_to", reply_to)
        result_metadata.setdefault("chat_id", chat_id)
        return SendResult(
            success=result.success,
            destination="origin",
            channel=chat_id,
            message_id=result.message_id,
            error=result.error,
            metadata=result_metadata,
        )

    async def send_typing(self, chat_id: str) -> None:
        """Feishu has no typing API in this adapter version."""

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"platform": "feishu", "chat_id": chat_id}

    async def dispatch_event(self, raw_event: Any) -> MessageEvent | None:
        """Normalize and process a Feishu SDK event.

        Tests call this directly for deterministic assertions; SDK callbacks use
        ``_on_sdk_message`` so they can return immediately and schedule this
        coroutine on the gateway event loop.
        """

        normalized = self._normalize_event(raw_event)
        if normalized is None:
            return None
        if await self._is_duplicate(normalized.message_id):
            return None
        if normalized.unsupported:
            await self._send_unsupported_reply(normalized)
            return None

        event = MessageEvent(
            text=normalized.text,
            source=SessionSource(
                platform="feishu",
                chat_type=normalized.chat_type,
                chat_id=normalized.chat_id,
                thread_id=normalized.thread_id,
            ),
            message_type=MessageType.TEXT,
            message_id=normalized.message_id,
            sender_id=normalized.sender_id,
            sender_name=normalized.sender_name,
            metadata=normalized.metadata,
            raw=normalized.raw,
        )
        reply = await self.handle_message(event)
        await self._send_handler_reply(event, reply)
        return event

    def _on_sdk_message(self, raw_event: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.warning("dropping Feishu event because adapter is not connected")
            return

        def _schedule() -> None:
            task = loop.create_task(self.dispatch_event(raw_event))
            task.add_done_callback(_log_background_task_failure)

        loop.call_soon_threadsafe(_schedule)

    def _normalize_event(self, raw_event: Any) -> _NormalizedFeishuMessage | None:
        event_type = _to_optional_str(_value(raw_event, "header.event_type"))
        if event_type and event_type != FEISHU_MESSAGE_RECEIVE_EVENT:
            return None

        message = _value(raw_event, "event.message")
        sender = _value(raw_event, "event.sender")
        if message is None:
            return None

        message_id = _to_optional_str(_value(message, "message_id"))
        chat_id = _to_str(_value(message, "chat_id"))
        if not chat_id:
            return None

        raw_chat_type = _to_optional_str(_value(message, "chat_type")) or "p2p"
        chat_type = _normalize_chat_type(raw_chat_type)
        raw_message_type = (_to_optional_str(_value(message, "message_type")) or "text").lower()
        thread_id = _to_optional_str(_value(message, "thread_id"))
        content = _value(message, "content")
        mentions = _as_list(_value(message, "mentions"))
        sender_ids = _sender_ids(sender)
        sender_id = _first_sorted(sender_ids)
        sender_name = _to_optional_str(_value(sender, "sender_name")) or _to_optional_str(
            _value(sender, "name")
        )

        if self._allowed_chats and chat_id not in self._allowed_chats:
            return None
        if self._allowed_users and not (sender_ids & self._allowed_users):
            return None
        if chat_type == "group" and not self._mentions_bot(mentions, content):
            return None

        metadata = {
            "platform": "feishu",
            "event_type": FEISHU_MESSAGE_RECEIVE_EVENT,
            "message_id": message_id,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "raw_chat_type": raw_chat_type,
            "message_type": raw_message_type,
            "thread_id": thread_id,
            "mentions": _json_safe(mentions),
            "sender_ids": sorted(sender_ids),
        }

        if raw_message_type in TEXT_MESSAGE_TYPES:
            text = _extract_text(raw_message_type, content)
            return _NormalizedFeishuMessage(
                message_id=message_id,
                chat_id=chat_id,
                chat_type=chat_type,
                thread_id=thread_id,
                message_type=raw_message_type,
                text=text,
                sender_id=sender_id,
                sender_name=sender_name,
                sender_ids=frozenset(sender_ids),
                metadata=metadata,
                raw=raw_event,
            )

        metadata["unsupported"] = True
        metadata["content"] = _json_safe(_parse_content(content))
        return _NormalizedFeishuMessage(
            message_id=message_id,
            chat_id=chat_id,
            chat_type=chat_type,
            thread_id=thread_id,
            message_type=raw_message_type,
            text="",
            sender_id=sender_id,
            sender_name=sender_name,
            sender_ids=frozenset(sender_ids),
            metadata=metadata,
            raw=raw_event,
            unsupported=True,
        )

    def _mentions_bot(self, mentions: list[Any], content: Any) -> bool:
        if _content_mentions_all(content):
            return True

        configured_ids = {
            value for value in (self._bot_open_id, self._bot_user_id, self._bot_name) if value
        }
        if not configured_ids:
            return False

        for mention in mentions:
            mention_values = _mention_values(mention)
            if mention_values & configured_ids:
                return True
        return False

    async def _send_handler_reply(
        self,
        event: MessageEvent,
        reply: MessageReply | str | None,
    ) -> None:
        if reply is None:
            return
        if isinstance(reply, MessageReply):
            if reply.destination.lower() != "origin":
                return
            text = reply.text
            metadata = dict(reply.metadata)
        else:
            text = str(reply)
            metadata = {}
        metadata.setdefault("source_message_id", event.message_id)
        await self.send(event.source.chat_id, text, reply_to=event.message_id, metadata=metadata)

    async def _send_unsupported_reply(self, message: _NormalizedFeishuMessage) -> None:
        metadata = dict(message.metadata)
        metadata["unsupported"] = True
        metadata["unsupported_message_type"] = message.message_type
        await self.send(
            message.chat_id,
            UNSUPPORTED_MESSAGE_REPLY,
            reply_to=message.message_id,
            metadata=metadata,
        )

    async def _is_duplicate(self, message_id: str | None) -> bool:
        if not message_id:
            return False
        async with self._dedup_lock:
            if message_id in self._seen_message_ids:
                return True
            self._seen_message_ids.add(message_id)
            self._persist_seen_message_ids()
            return False

    def _load_seen_message_ids(self) -> set[str]:
        if not self._dedup_path.exists():
            return set()
        try:
            payload = json.loads(self._dedup_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("failed to load Feishu dedup state from %s", self._dedup_path)
            return set()

        if isinstance(payload, Mapping):
            message_ids = payload.get("message_ids", [])
            if isinstance(message_ids, Mapping):
                return {str(key) for key in message_ids}
            if isinstance(message_ids, list):
                return {str(item) for item in message_ids if item}
        if isinstance(payload, list):
            return {str(item) for item in payload if item}
        return set()

    def _persist_seen_message_ids(self) -> None:
        payload = {"message_ids": sorted(self._seen_message_ids)}
        self._dedup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._dedup_path.with_name(f".{self._dedup_path.name}.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._dedup_path)

    def _validate_required_config(self) -> None:
        if not self.config.app_id or not self.config.app_secret:
            raise ValueError("FEISHU_APP_ID and FEISHU_APP_SECRET are required")


def build_text_content(text: str) -> str:
    """Build the JSON content string required by Feishu text replies."""

    return json.dumps({"text": text}, ensure_ascii=False)


def _extract_text(message_type: str, content: Any) -> str:
    parsed = _parse_content(content)
    if message_type == "text":
        if isinstance(parsed, Mapping):
            text = _to_str(parsed.get("text"))
        else:
            text = _to_str(parsed)
        return _normalize_whitespace(_MENTION_TAG_RE.sub("", text))
    return _extract_post_text(parsed)


def _parse_content(content: Any) -> Any:
    if isinstance(content, str):
        stripped = content.strip()
        if not stripped:
            return {}
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return content
    return content


def _extract_post_text(content: Any) -> str:
    candidates: list[Any] = []
    if isinstance(content, Mapping):
        for locale in ("zh_cn", "en_us"):
            localized = content.get(locale)
            if isinstance(localized, Mapping):
                candidates.append(localized.get("content", localized))
        candidates.append(content.get("content", content))
    else:
        candidates.append(content)

    for candidate in candidates:
        parts: list[str] = []
        _collect_post_text(candidate, parts)
        text = _normalize_whitespace(" ".join(part for part in parts if part))
        if text:
            return text
    return ""


def _collect_post_text(value: Any, parts: list[str]) -> None:
    if value is None:
        return
    if isinstance(value, str):
        parts.append(value)
        return
    if isinstance(value, list):
        for item in value:
            _collect_post_text(item, parts)
        return
    if not isinstance(value, Mapping):
        return

    tag = value.get("tag")
    if tag == "text":
        parts.append(_to_str(value.get("text")))
        return
    if tag == "a":
        parts.append(_to_str(value.get("text") or value.get("href")))
        return
    if tag == "at":
        return
    for key in ("content", "elements", "text"):
        if key in value:
            _collect_post_text(value[key], parts)


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def _normalize_chat_type(chat_type: str) -> str:
    normalized = chat_type.strip().lower()
    if normalized in {"group", "chat"}:
        return "group"
    return "p2p"


def _content_mentions_all(content: Any) -> bool:
    parsed = _parse_content(content)
    if isinstance(parsed, Mapping):
        text = _to_str(parsed.get("text"))
        return "@_all" in text
    return "@_all" in _to_str(parsed)


def _mention_values(mention: Any) -> set[str]:
    values: set[str] = set()

    def add(value: Any) -> None:
        text = _to_optional_str(value)
        if text:
            values.add(text)

    for path in (
        "name",
        "tenant_key",
        "key",
        "id.open_id",
        "id.user_id",
        "id.union_id",
        "open_id",
        "user_id",
        "union_id",
    ):
        add(_value(mention, path))
    return values


def _sender_ids(sender: Any) -> set[str]:
    raw_sender_id = _value(sender, "sender_id")
    values = {
        _to_optional_str(_value(sender, "sender_id.open_id")),
        _to_optional_str(_value(sender, "sender_id.user_id")),
        _to_optional_str(_value(sender, "sender_id.union_id")),
    }
    if not isinstance(raw_sender_id, Mapping):
        values.add(_to_optional_str(raw_sender_id))
    return {value for value in values if value}


def _first_sorted(values: set[str]) -> str | None:
    return sorted(values)[0] if values else None


def _value(obj: Any, path: str, default: Any = None) -> Any:
    current = obj
    for part in path.split("."):
        if current is None:
            return default
        if isinstance(current, Mapping):
            current = current.get(part, _MISSING)
        else:
            current = getattr(current, part, _MISSING)
        if current is _MISSING:
            return default
    return current


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _to_optional_str(value: Any) -> str | None:
    text = _to_str(value).strip()
    return text or None


def _to_str(value: Any) -> str:
    if value is None or value is _MISSING:
        return ""
    return str(value)


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
    except TypeError:
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [_json_safe(item) for item in value]
        if hasattr(value, "__dict__"):
            return _json_safe(vars(value))
        return str(value)
    return value


def _import_lark_oapi() -> Any:
    try:
        import lark_oapi as lark
    except ImportError as exc:
        raise RuntimeError("lark-oapi is required for the Feishu adapter") from exc
    return lark


def _sdk_domain_value(lark: Any, domain: str) -> Any:
    normalized = domain.strip().lower()
    if normalized == "feishu":
        return getattr(lark, "FEISHU_DOMAIN", None)
    if normalized == "lark":
        return getattr(lark, "LARK_DOMAIN", None)
    return domain or None


def _sdk_response_success(response: Any) -> bool:
    success = getattr(response, "success", None)
    if callable(success):
        return bool(success())
    return bool(success)


def _sdk_response_error(response: Any) -> str:
    code = getattr(response, "code", None)
    msg = getattr(response, "msg", None) or getattr(response, "message", None)
    if code is not None and msg:
        return f"Feishu reply failed: code={code}, msg={msg}"
    if msg:
        return f"Feishu reply failed: {msg}"
    return "Feishu reply failed"


def _sdk_response_message_id(response: Any) -> str | None:
    data = getattr(response, "data", None)
    return _to_optional_str(_value(data, "message_id"))


def _log_background_task_failure(task: asyncio.Task[Any]) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        return
    except Exception:
        logger.exception("Feishu message event handling failed")


__all__ = [
    "FEISHU_MESSAGE_RECEIVE_EVENT",
    "UNSUPPORTED_MESSAGE_REPLY",
    "FeishuAdapter",
    "FeishuClient",
    "LarkOapiFeishuClient",
    "build_text_content",
]
