"""Centralized redacting logging setup."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from loki_sentinel.constants import get_loki_sentinel_home
from loki_sentinel.redaction import redact_text


class RedactingFormatter(logging.Formatter):
    """Formatter that masks secrets in messages and exception text."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return redact_text(rendered)


def setup_logging(*, level: str = "INFO", log_dir: Path | None = None) -> Path:
    """Configure redacting console and file logging, creating files only now."""
    directory = log_dir or get_loki_sentinel_home() / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "loki-sentinel.log"

    logger = logging.getLogger("loki_sentinel")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    formatter = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return log_path
