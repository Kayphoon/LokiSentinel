import pytest

from loki_sentinel import state as state_module
from loki_sentinel.state import (
    CorruptStateError,
    append_message,
    load_session,
    new_session,
    session_path,
)


class SequenceClock:
    def __init__(self) -> None:
        self.index = 0

    def __call__(self) -> str:
        self.index += 1
        return f"2026-04-25T00:00:0{self.index}+00:00"


def test_append_message_persists_ordered_history(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOKI_SENTINEL_HOME", str(tmp_path))
    clock = SequenceClock()

    new_session("session-1", {"platform": "feishu", "chat_id": "chat-1"}, clock=clock)
    append_message("session-1", {"role": "user", "content": "first"}, clock=clock)
    append_message("session-1", {"role": "assistant", "content": "second"}, clock=clock)

    loaded = load_session("session-1")

    assert session_path("session-1") == tmp_path / "sessions" / "session-1.json"
    assert loaded["schema_version"] == 1
    assert loaded["session_id"] == "session-1"
    assert loaded["source"] == {"platform": "feishu", "chat_id": "chat-1"}
    assert loaded["messages"] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second"},
    ]


def test_file_lock_used_for_state_write(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOKI_SENTINEL_HOME", str(tmp_path))
    lock_paths: list[str] = []

    class RecordingLock:
        def __init__(self, path: str) -> None:
            self.path = path

        def __enter__(self):
            lock_paths.append(self.path)
            return self

        def __exit__(self, exc_type, exc, traceback) -> bool:
            return False

    monkeypatch.setattr(state_module, "FileLock", RecordingLock)

    new_session("locked", {"platform": "feishu"}, clock=lambda: "2026-04-25T00:00:00+00:00")

    assert lock_paths == [str(tmp_path / "sessions" / "locked.json.lock")]
    assert (tmp_path / "sessions" / "locked.json").exists()


def test_corrupt_json_requires_explicit_recovery(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOKI_SENTINEL_HOME", str(tmp_path))
    path = session_path("corrupt")
    path.parent.mkdir(parents=True)
    path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(CorruptStateError):
        load_session("corrupt")

    assert path.read_text(encoding="utf-8") == "{not valid json"

    recovered = load_session(
        "corrupt",
        recover_corrupt=True,
        recovery_source={"platform": "feishu"},
        clock=lambda: "2026-04-25T00:00:00+00:00",
    )

    assert recovered == {
        "schema_version": 1,
        "session_id": "corrupt",
        "source": {"platform": "feishu"},
        "created_at": "2026-04-25T00:00:00+00:00",
        "updated_at": "2026-04-25T00:00:00+00:00",
        "messages": [],
    }
    assert load_session("corrupt")["messages"] == []
