"""Gateway session key helpers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SessionSource:
    """Generic message origin used to derive a deterministic session key."""

    platform: str
    chat_type: str
    chat_id: str
    thread_id: str | None = None


def build_session_key(
    platform: str,
    chat_type: str,
    chat_id: str,
    thread_id: str | None = None,
) -> str:
    """Build ``loki:{platform}:{chat_type}:{chat_id}``, adding thread id when present."""
    source = SessionSource(
        platform=_normalize_part("platform", platform),
        chat_type=_normalize_part("chat_type", chat_type),
        chat_id=_normalize_part("chat_id", chat_id),
        thread_id=_normalize_optional_part(thread_id),
    )
    return session_key_for_source(source)


def session_key_for_source(source: SessionSource) -> str:
    """Build a deterministic session key from a generic source object."""
    parts = ["loki", source.platform, source.chat_type, source.chat_id]
    if source.thread_id:
        parts.append(source.thread_id)
    return ":".join(parts)


def _normalize_part(name: str, value: str) -> str:
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{name} must be a non-empty string")
    return normalized


def _normalize_optional_part(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None
