"""Secret redaction helpers for config display and logging."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from typing import Any

MASK = "***REDACTED***"

SECRET_KEY_RE = re.compile(
    r"(secret|token|api[_-]?key|access[_-]?key|authorization)",
    re.IGNORECASE,
)
BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
ASSIGNMENT_RE = re.compile(
    r"\b([A-Z0-9_]*(?:SECRET|TOKEN|API_KEY|ACCESS_KEY)[A-Z0-9_]*)\s*([=:])\s*([^\s,;]+)",
    re.IGNORECASE,
)
HEADER_RE = re.compile(r"(authorization\s*[:=]\s*)Bearer\s+[^\s,;]+", re.IGNORECASE)


def is_secret_key(key: str) -> bool:
    """Return True when a config/env key should be masked."""
    return bool(SECRET_KEY_RE.search(key))


def redact_text(value: object) -> str:
    """Mask known secret shapes in a string representation."""
    text = str(value)
    text = HEADER_RE.sub(r"\1Bearer " + MASK, text)
    text = BEARER_RE.sub("Bearer " + MASK, text)
    return ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)


def redact_value(value: Any, key: str | None = None) -> Any:
    """Recursively redact config-like values."""
    if key and is_secret_key(key):
        return MASK if value not in (None, "") else value
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, Mapping):
        return {str(k): redact_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_value(item) for item in value]
    return value
