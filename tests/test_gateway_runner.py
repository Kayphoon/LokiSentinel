import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from loki_sentinel.config import (
    FeishuConfig,
    GatewayConfig,
    GrafanaConfig,
    LokiSentinelConfig,
    ModelConfig,
)
from loki_sentinel.constants import APP_NAME
from loki_sentinel.gateway.base import BasePlatformAdapter
from loki_sentinel.gateway.models import SendResult
from loki_sentinel.gateway.runner import GatewayRunner, healthcheck


class FakeAdapter(BasePlatformAdapter):
    def __init__(self) -> None:
        super().__init__("feishu")
        self.connected = False
        self.disconnected = False

    async def connect(self) -> bool:
        self.connected = True
        return True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendResult:
        return SendResult(
            success=True,
            channel=chat_id,
            message_id=reply_to,
            metadata=dict(metadata or {}),
        )

    async def send_typing(self, chat_id: str) -> None:
        return None

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"chat_id": chat_id}


class FakeAgent:
    def __init__(self, config: LokiSentinelConfig, *, home: Path) -> None:
        self.config = config
        self.home = home

    def handle_message(self, session_id: str, user_message: str, *, source: Any = None) -> str:
        return f"reply to {session_id}: {user_message}"


class FakeRouter:
    def __init__(self, adapters: Mapping[str, BasePlatformAdapter], *, home: Path) -> None:
        self.adapters = dict(adapters)
        self.home = home
        self.delivered: list[Any] = []

    async def deliver(self, reply: Any, *, event: Any = None, source: Any = None) -> SendResult:
        self.delivered.append({"reply": reply, "event": event, "source": source})
        return SendResult(success=True, destination="origin")


class FakeProcessOps:
    def __init__(
        self,
        *,
        pid: int = 9000,
        running: set[int] | None = None,
        gateway_pids: set[int] | None = None,
    ) -> None:
        self.pid = pid
        self.running = set(running or set())
        self.gateway_pids = set(gateway_pids or set())
        self.terminated: list[int] = []

    def getpid(self) -> int:
        return self.pid

    def exists(self, pid: int) -> bool:
        return pid in self.running

    def terminate(self, pid: int) -> None:
        self.terminated.append(pid)
        self.running.discard(pid)

    def matches_gateway_process(self, pid: int, *, service_name: str, home: Path) -> bool:
        return pid in self.gateway_pids


def _config(**overrides: Any) -> LokiSentinelConfig:
    config = LokiSentinelConfig(
        model=ModelConfig(model="openai/gpt-test"),
        grafana=GrafanaConfig(url="https://grafana.example", api_key="grafana-key"),
        feishu=FeishuConfig(app_id="cli_test", app_secret="secret_test"),
        gateway=GatewayConfig(),
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _runner(
    tmp_path: Path,
    *,
    config: LokiSentinelConfig | None = None,
    adapter: FakeAdapter | None = None,
    process_ops: FakeProcessOps | None = None,
    on_started: Any = None,
) -> GatewayRunner:
    adapter = adapter or FakeAdapter()
    return GatewayRunner(
        config=config or _config(),
        home=tmp_path,
        setup_logging_fn=lambda **_kwargs: tmp_path / "logs" / "loki-sentinel.log",
        agent_factory=FakeAgent,
        adapter_factory=lambda *_args, **_kwargs: adapter,
        router_factory=FakeRouter,
        process_ops=process_ops or FakeProcessOps(),
        signal_installer=lambda *_args, **_kwargs: lambda: None,
        sleep=lambda _seconds: None,
        on_started=on_started,
        replace_timeout_seconds=0.01,
        replace_poll_seconds=0,
    )


def _owned_runtime_record(pid: int, home: Path, config: LokiSentinelConfig) -> dict[str, Any]:
    return {
        "project": APP_NAME,
        "service_name": config.gateway.service_name,
        "home": str(home.resolve()),
        "pid": pid,
        "status": "running",
        "started_at": "2026-04-26T00:00:00Z",
        "updated_at": "2026-04-26T00:00:00Z",
    }


def test_gateway_run_connects_and_disconnects_adapter(tmp_path) -> None:
    adapter = FakeAdapter()

    async def on_started(runner: GatewayRunner) -> None:
        await runner.stop("test complete")

    runner = _runner(tmp_path, adapter=adapter, on_started=on_started)

    assert asyncio.run(runner.run()) is True

    assert adapter.connected is True
    assert adapter.disconnected is True


def test_replace_rejects_unrelated_pid(tmp_path) -> None:
    config = _config()
    process_ops = FakeProcessOps(running={1234})
    (tmp_path / config.gateway.pid_file).write_text("1234", encoding="utf-8")
    (tmp_path / config.gateway.status_file).write_text(
        json.dumps({"project": "other", "pid": 1234}),
        encoding="utf-8",
    )
    runner = _runner(tmp_path, config=config, process_ops=process_ops)

    with pytest.raises(RuntimeError, match="refusing to replace unrelated process"):
        asyncio.run(runner.run(replace=True))

    assert process_ops.terminated == []


def test_replace_terminates_owned_pid_before_start(tmp_path) -> None:
    config = _config()
    process_ops = FakeProcessOps(running={1234}, gateway_pids={1234})
    adapter = FakeAdapter()
    owned = _owned_runtime_record(1234, tmp_path, config)
    (tmp_path / config.gateway.pid_file).write_text(json.dumps(owned), encoding="utf-8")
    (tmp_path / config.gateway.status_file).write_text(json.dumps(owned), encoding="utf-8")

    async def on_started(runner: GatewayRunner) -> None:
        await runner.stop("replace verified")

    runner = _runner(
        tmp_path,
        config=config,
        adapter=adapter,
        process_ops=process_ops,
        on_started=on_started,
    )

    assert asyncio.run(runner.run(replace=True)) is True

    assert process_ops.terminated == [1234]
    assert adapter.connected is True
    assert adapter.disconnected is True


def test_replace_rejects_owned_metadata_when_live_process_identity_mismatches(tmp_path) -> None:
    config = _config()
    process_ops = FakeProcessOps(running={1234}, gateway_pids=set())
    owned = _owned_runtime_record(1234, tmp_path, config)
    (tmp_path / config.gateway.pid_file).write_text(json.dumps(owned), encoding="utf-8")
    (tmp_path / config.gateway.status_file).write_text(json.dumps(owned), encoding="utf-8")
    runner = _runner(tmp_path, config=config, process_ops=process_ops)

    with pytest.raises(RuntimeError, match="refusing to replace unrelated process"):
        asyncio.run(runner.run(replace=True))

    assert process_ops.terminated == []


def test_gateway_runner_passes_configured_feishu_bot_identity(tmp_path) -> None:
    adapter = FakeAdapter()
    captured_kwargs: dict[str, Any] = {}
    config = _config(
        feishu=FeishuConfig(
            app_id="cli_test",
            app_secret="secret_test",
            bot_open_id="ou_bot_001",
            bot_user_id="u_bot_001",
            bot_name="LokiSentinel",
        )
    )
    runner = GatewayRunner(
        config=config,
        home=tmp_path,
        setup_logging_fn=lambda **_kwargs: tmp_path / "logs" / "loki-sentinel.log",
        agent_factory=FakeAgent,
        adapter_factory=lambda *_args, **kwargs: captured_kwargs.update(kwargs) or adapter,
        router_factory=FakeRouter,
        process_ops=FakeProcessOps(),
        signal_installer=lambda *_args, **_kwargs: lambda: None,
        sleep=lambda _seconds: None,
        on_started=lambda started_runner: started_runner.stop("identity verified"),
    )

    assert asyncio.run(runner.run()) is True

    assert captured_kwargs["bot_open_id"] == "ou_bot_001"
    assert captured_kwargs["bot_user_id"] == "u_bot_001"
    assert captured_kwargs["bot_name"] == "LokiSentinel"


def test_healthcheck_reports_missing_feishu_config_without_network(tmp_path) -> None:
    calls: list[str] = []
    config = _config(feishu=FeishuConfig())

    def network_checks(_config: LokiSentinelConfig) -> list[dict[str, Any]]:
        calls.append("network")
        return [{"name": "network", "ok": True, "message": "called"}]

    result = healthcheck(config=config, home=tmp_path, network_checks=network_checks)

    assert result["ok"] is False
    assert result["network_checks_enabled"] is False
    assert calls == []
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["feishu_adapter_configured"]["ok"] is False
    assert checks["grafana_config_present"]["ok"] is True
    assert checks["model_configured"]["ok"] is True


def test_status_file_written_on_start_and_stop(tmp_path) -> None:
    snapshots: list[dict[str, Any]] = []

    async def on_started(runner: GatewayRunner) -> None:
        assert runner.paths is not None
        snapshots.append(json.loads(runner.paths.status_file.read_text(encoding="utf-8")))
        assert runner.paths.pid_file.exists()
        await runner.stop("status verified")

    runner = _runner(tmp_path, on_started=on_started)

    assert asyncio.run(runner.run()) is True

    assert runner.paths is not None
    snapshots.append(json.loads(runner.paths.status_file.read_text(encoding="utf-8")))

    assert snapshots[0]["status"] == "running"
    assert snapshots[0]["pid"] == 9000
    assert snapshots[0]["started_at"]
    assert snapshots[0]["updated_at"]
    assert snapshots[1]["status"] == "stopped"
    assert snapshots[1]["message"] == "status verified"
    assert not runner.paths.pid_file.exists()
