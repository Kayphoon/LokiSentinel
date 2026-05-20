"""JSON-backed session state persistence."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from loki_sentinel.constants import get_loki_sentinel_home

SCHEMA_VERSION = 1

Clock = Callable[[], str | datetime]
JsonObject = dict[str, Any]


class CorruptStateError(ValueError):
    """Raised when a session state file cannot be decoded safely."""


def sessions_dir(home: Path | None = None) -> Path:
    """Return the session state directory without creating it."""
    return (home or get_loki_sentinel_home()) / "sessions"


def session_path(session_id: str, home: Path | None = None) -> Path:
    """Return the JSON state path for *session_id* without touching the filesystem."""
    safe_session_id = _validate_session_id(session_id)
    return sessions_dir(home) / f"{safe_session_id}.json"


def new_session(
    session_id: str,
    source: Mapping[str, Any] | str,
    *,
    home: Path | None = None,
    clock: Clock | None = None,
    recover_corrupt: bool = False,
) -> JsonObject:
    """Create and persist a fresh session state.

    If a corrupt state file already exists for *session_id*, it is left intact unless
    *recover_corrupt* is explicitly true.
    """
    path = session_path(session_id, home)
    if path.exists():
        _read_state(path, recover_corrupt=recover_corrupt, recovery_source=source, clock=clock)

    state = _empty_state(session_id, source, clock=clock)
    _write_state(path, state)
    return state


def load_session(
    session_id: str,
    *,
    home: Path | None = None,
    recover_corrupt: bool = False,
    recovery_source: Mapping[str, Any] | str | None = None,
    clock: Clock | None = None,
) -> JsonObject:
    """Load a session state, optionally replacing corrupt JSON with an empty state."""
    path = session_path(session_id, home)
    return _read_state(
        path,
        recover_corrupt=recover_corrupt,
        recovery_source={} if recovery_source is None else recovery_source,
        clock=clock,
    )


def append_message(
    session_id: str,
    message: Mapping[str, Any],
    *,
    home: Path | None = None,
    source: Mapping[str, Any] | str | None = None,
    clock: Clock | None = None,
    recover_corrupt: bool = False,
) -> JsonObject:
    """Append *message* to a session and persist the ordered history."""
    path = session_path(session_id, home)
    lock = FileLock(str(_lock_path(path)))
    with lock:
        if path.exists():
            state = _read_state_unlocked(
                path,
                recover_corrupt=recover_corrupt,
                recovery_source={} if source is None else source,
                clock=clock,
            )
        else:
            state = _empty_state(session_id, {} if source is None else source, clock=clock)

        state["messages"].append(dict(message))
        state["updated_at"] = _timestamp(clock)
        _write_state_unlocked(path, state)
        return state


def list_sessions(*, home: Path | None = None, recover_corrupt: bool = False) -> list[JsonObject]:
    """Return persisted sessions ordered by creation time then session id."""
    directory = sessions_dir(home)
    if not directory.exists():
        return []

    states = [
        _read_state(path, recover_corrupt=recover_corrupt, recovery_source={}, clock=None)
        for path in sorted(directory.glob("*.json"))
    ]
    return sorted(states, key=lambda item: (str(item["created_at"]), str(item["session_id"])))


def _validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")
    if Path(session_id).name != session_id:
        raise ValueError("session_id must not contain path separators")
    return session_id


def _empty_state(
    session_id: str,
    source: Mapping[str, Any] | str,
    *,
    clock: Clock | None,
) -> JsonObject:
    timestamp = _timestamp(clock)
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "source": dict(source) if isinstance(source, Mapping) else source,
        "created_at": timestamp,
        "updated_at": timestamp,
        "messages": [],
    }


def _timestamp(clock: Clock | None) -> str:
    value = clock() if clock else datetime.now(UTC)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _read_state(
    path: Path,
    *,
    recover_corrupt: bool,
    recovery_source: Mapping[str, Any] | str,
    clock: Clock | None,
) -> JsonObject:
    lock = FileLock(str(_lock_path(path)))
    with lock:
        return _read_state_unlocked(
            path,
            recover_corrupt=recover_corrupt,
            recovery_source=recovery_source,
            clock=clock,
        )


def _read_state_unlocked(
    path: Path,
    *,
    recover_corrupt: bool,
    recovery_source: Mapping[str, Any] | str,
    clock: Clock | None,
) -> JsonObject:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except json.JSONDecodeError as exc:
        if not recover_corrupt:
            raise CorruptStateError(f"Corrupt session state: {path}") from exc
        state = _empty_state(path.stem, recovery_source, clock=clock)
        _write_state_unlocked(path, state)
        return state

    try:
        return _validate_state(data, path)
    except CorruptStateError:
        if not recover_corrupt:
            raise
        state = _empty_state(path.stem, recovery_source, clock=clock)
        _write_state_unlocked(path, state)
        return state


def _validate_state(data: Any, path: Path) -> JsonObject:
    if not isinstance(data, dict):
        raise CorruptStateError(f"Session state must be a JSON object: {path}")
    required = {"schema_version", "session_id", "source", "created_at", "updated_at", "messages"}
    missing = required.difference(data)
    if missing:
        fields = ", ".join(sorted(missing))
        raise CorruptStateError(f"Session state missing required fields ({fields}): {path}")
    if data["schema_version"] != SCHEMA_VERSION:
        raise CorruptStateError(f"Unsupported session state schema: {path}")
    if data["session_id"] != path.stem:
        raise CorruptStateError(f"Session id does not match state filename: {path}")
    if not isinstance(data["messages"], list):
        raise CorruptStateError(f"Session state messages must be a list: {path}")
    return data


def _write_state(path: Path, state: JsonObject) -> None:
    lock = FileLock(str(_lock_path(path)))
    with lock:
        _write_state_unlocked(path, state)


def _write_state_unlocked(path: Path, state: JsonObject) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(state, tmp_file, indent=2, sort_keys=True)
            tmp_file.write("\n")
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise


def _lock_path(path: Path) -> Path:
    return path.with_suffix(f"{path.suffix}.lock")
