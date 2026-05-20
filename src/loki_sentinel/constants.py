"""Import-safe shared constants for LokiSentinel."""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "loki-sentinel"
ENV_PREFIX = "LOKI_SENTINEL_"
HOME_ENV_VAR = "LOKI_SENTINEL_HOME"
CONFIG_FILENAME = "config.yaml"


def get_loki_sentinel_home() -> Path:
    """Return LokiSentinel home without creating directories."""
    val = os.environ.get(HOME_ENV_VAR, "").strip()
    return Path(val).expanduser() if val else Path.home() / ".loki-sentinel"


def get_config_path(home: Path | None = None) -> Path:
    """Return the config path for *home* without touching the filesystem."""
    return (home or get_loki_sentinel_home()) / CONFIG_FILENAME
