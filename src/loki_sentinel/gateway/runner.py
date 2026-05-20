"""Foreground gateway runner and local healthcheck helpers."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
import subprocess
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from loki_sentinel.agent import AgentResult, LokiSentinelAgent
from loki_sentinel.config import (
    CheckResult,
    LokiSentinelConfig,
    check_path_writable,
    load_config,
)
from loki_sentinel.constants import APP_NAME, get_loki_sentinel_home
from loki_sentinel.gateway.adapters.feishu import FeishuAdapter
from loki_sentinel.gateway.base import BasePlatformAdapter
from loki_sentinel.gateway.delivery import DeliveryRouter
from loki_sentinel.gateway.models import MessageEvent, MessageReply
from loki_sentinel.logging import setup_logging

STATUS_RUNNING = "running"
STATUS_STARTING = "starting"
STATUS_STOPPED = "stopped"
STATUS_ERROR = "error"
STATUS_REPLACING = "replacing"

AsyncOrSyncNone = Awaitable[None] | None
ConfigFactory = Callable[..., LokiSentinelConfig]
LoggingSetup = Callable[..., Path]
AgentFactory = Callable[..., Any]
AdapterFactory = Callable[..., BasePlatformAdapter]
RouterFactory = Callable[..., Any]
RunnerHook = Callable[["GatewayRunner"], AsyncOrSyncNone]
SleepFn = Callable[[float], Awaitable[None] | None]
SignalCleanup = Callable[[], None]
SignalInstaller = Callable[[asyncio.AbstractEventLoop, Callable[[str], None]], SignalCleanup]
NetworkChecks = Callable[[LokiSentinelConfig], Sequence[CheckResult | Mapping[str, Any]]]


class ProcessOps(Protocol):
    """Small seam for PID operations used by tests and production."""

    def getpid(self) -> int:
        """Return the current process id."""

    def exists(self, pid: int) -> bool:
        """Return True when *pid* is currently running."""

    def terminate(self, pid: int) -> None:
        """Ask *pid* to terminate gracefully."""

    def matches_gateway_process(self, pid: int, *, service_name: str, home: Path) -> bool:
        """Return True when *pid* looks like this gateway's live process."""


class OsProcessOps:
    """Default PID operations backed by ``os.kill``."""

    def getpid(self) -> int:
        return os.getpid()

    def exists(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def terminate(self, pid: int) -> None:
        os.kill(pid, signal.SIGTERM)

    def matches_gateway_process(self, pid: int, *, service_name: str, home: Path) -> bool:
        if pid <= 0:
            return False
        command = _process_command(pid)
        return _command_looks_like_gateway(command)


@dataclass(slots=True)
class GatewayPaths:
    """Resolved runtime paths for the foreground gateway."""

    home: Path
    pid_file: Path
    status_file: Path


class GatewayRunner:
    """Coordinate config, logging, adapter lifecycle, delivery, and status files."""

    def __init__(
        self,
        *,
        config: LokiSentinelConfig | None = None,
        config_factory: ConfigFactory = load_config,
        home: Path | None = None,
        setup_logging_fn: LoggingSetup = setup_logging,
        agent_factory: AgentFactory = LokiSentinelAgent,
        adapter_factory: AdapterFactory = FeishuAdapter,
        router_factory: RouterFactory = DeliveryRouter,
        process_ops: ProcessOps | None = None,
        signal_installer: SignalInstaller | None = None,
        sleep: SleepFn = asyncio.sleep,
        clock: Callable[[], datetime] | None = None,
        on_started: RunnerHook | None = None,
        on_stopped: RunnerHook | None = None,
        replace_timeout_seconds: float = 10.0,
        replace_poll_seconds: float = 0.2,
    ) -> None:
        self.home = (home or get_loki_sentinel_home()).expanduser()
        self._config_arg = config
        self._config_factory = config_factory
        self._setup_logging = setup_logging_fn
        self._agent_factory = agent_factory
        self._adapter_factory = adapter_factory
        self._router_factory = router_factory
        self._process_ops = process_ops or OsProcessOps()
        self._signal_installer = signal_installer or _install_signal_handlers
        self._sleep = sleep
        self._clock = clock or _utcnow
        self._on_started = on_started
        self._on_stopped = on_stopped
        self._replace_timeout_seconds = replace_timeout_seconds
        self._replace_poll_seconds = replace_poll_seconds

        self.config: LokiSentinelConfig | None = config
        self.paths: GatewayPaths | None = None
        self.agent: Any | None = None
        self.router: Any | None = None
        self.adapters: dict[str, BasePlatformAdapter] = {}
        self.log_path: Path | None = None
        self.started_at: str | None = None

        self._stop_event: asyncio.Event | None = None
        self._stop_requested = False
        self._stop_reason = "stop requested"
        self._owns_pid_file = False

    async def run(self, *, replace: bool = False) -> bool:
        """Run the gateway in the foreground until stopped."""

        self._stop_event = asyncio.Event()
        self.config = self._config_arg or _load_config(self._config_factory, self.home)
        self.paths = _gateway_paths(self.home, self.config)
        self.home.mkdir(parents=True, exist_ok=True)
        self.started_at = _format_time(self._clock())

        await self._handle_existing_pid(replace=replace)
        self.log_path = self._setup_logging(
            level=self.config.service.log_level,
            log_dir=self.home / "logs",
        )
        self._write_pid_file()
        self._write_status(STATUS_STARTING, message="gateway starting")

        cleanup_signals = self._signal_installer(
            asyncio.get_running_loop(),
            lambda reason: asyncio.create_task(self.stop(reason)),
        )

        try:
            self._build_components()
            connected = await self._connect_adapters()
            if connected == 0:
                self._write_status(STATUS_ERROR, error="no adapters connected")
                return False

            self._write_status(STATUS_RUNNING, message="gateway running")
            await _maybe_await(self._on_started(self) if self._on_started else None)
            await self._wait_until_stopped()
            return True
        except Exception as exc:
            self._write_status(STATUS_ERROR, error=str(exc))
            raise
        finally:
            await self._disconnect_adapters()
            self._write_status(STATUS_STOPPED, message=self._stop_reason)
            self._remove_pid_file()
            cleanup_signals()
            await _maybe_await(self._on_stopped(self) if self._on_stopped else None)

    async def stop(self, reason: str = "stop requested") -> None:
        """Request graceful foreground shutdown."""

        self._stop_requested = True
        self._stop_reason = reason
        if self._stop_event is not None:
            self._stop_event.set()

    async def _wait_until_stopped(self) -> None:
        if self._stop_requested:
            return
        if self._stop_event is None:
            return
        await self._stop_event.wait()

    def _build_components(self) -> None:
        assert self.config is not None
        feishu_config = self.config.feishu
        adapter = self._adapter_factory(
            feishu_config,
            home=self.home,
            bot_open_id=feishu_config.bot_open_id or None,
            bot_user_id=feishu_config.bot_user_id or None,
            bot_name=feishu_config.bot_name or None,
        )
        adapters = {adapter.platform: adapter}
        self.agent = self._agent_factory(self.config, home=self.home)
        self.router = self._router_factory(adapters, home=self.home)
        self.adapters = adapters
        for item in self.adapters.values():
            item.set_message_handler(self._handle_message)

    async def _connect_adapters(self) -> int:
        connected = 0
        for adapter in self.adapters.values():
            try:
                if await adapter.connect():
                    connected += 1
                else:
                    await adapter.disconnect()
            except Exception:
                await _safe_disconnect(adapter)
                raise
        return connected

    async def _disconnect_adapters(self) -> None:
        for adapter in reversed(list(self.adapters.values())):
            await _safe_disconnect(adapter)

    async def _handle_message(self, event: MessageEvent) -> None:
        if self.agent is None or self.router is None:
            raise RuntimeError("gateway runner components are not initialized")

        result = self.agent.handle_message(
            event.session_key,
            event.text,
            source=event.to_dict(),
        )
        if inspect.isawaitable(result):
            result = await result
        reply_text = _reply_text(result)
        if not reply_text:
            return None
        await self.router.deliver(MessageReply(text=reply_text), event=event)
        return None

    async def _handle_existing_pid(self, *, replace: bool) -> None:
        paths = self._require_paths()
        record = _read_pid_record(paths.pid_file)
        existing_pid = _record_pid(record)
        if existing_pid is None or existing_pid == self._process_ops.getpid():
            return
        if not self._process_ops.exists(existing_pid):
            paths.pid_file.unlink(missing_ok=True)
            return

        if not _owned_by_this_gateway(
            pid=existing_pid,
            pid_record=record,
            status_record=_read_json(paths.status_file),
            service_name=self._require_config().gateway.service_name,
            home=self.home,
        ):
            raise RuntimeError(
                f"refusing to replace unrelated process from {paths.pid_file}: pid={existing_pid}"
            )

        if not self._process_ops.matches_gateway_process(
            existing_pid,
            service_name=self._require_config().gateway.service_name,
            home=self.home,
        ):
            raise RuntimeError(
                f"refusing to replace unrelated process from {paths.pid_file}: pid={existing_pid}"
            )

        if not replace:
            raise RuntimeError(f"gateway already running with pid {existing_pid}")

        self._write_status(
            STATUS_REPLACING,
            pid=existing_pid,
            message=f"terminating existing gateway pid {existing_pid}",
        )
        self._process_ops.terminate(existing_pid)
        await self._wait_for_pid_exit(existing_pid)
        paths.pid_file.unlink(missing_ok=True)

    async def _wait_for_pid_exit(self, pid: int) -> None:
        deadline = _monotonic_seconds() + self._replace_timeout_seconds
        while _monotonic_seconds() < deadline:
            if not self._process_ops.exists(pid):
                return
            await _maybe_await(self._sleep(self._replace_poll_seconds))
        raise RuntimeError(f"existing gateway pid {pid} did not stop gracefully")

    def _write_pid_file(self) -> None:
        paths = self._require_paths()
        payload = _runtime_metadata(
            pid=self._process_ops.getpid(),
            status=STATUS_RUNNING,
            service_name=self._require_config().gateway.service_name,
            home=self.home,
            started_at=self.started_at or _format_time(self._clock()),
        )
        paths.pid_file.parent.mkdir(parents=True, exist_ok=True)
        paths.pid_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._owns_pid_file = True

    def _remove_pid_file(self) -> None:
        if not self._owns_pid_file:
            return
        paths = self._require_paths()
        record = _read_pid_record(paths.pid_file)
        if _record_pid(record) == self._process_ops.getpid():
            paths.pid_file.unlink(missing_ok=True)
        self._owns_pid_file = False

    def _write_status(
        self,
        status: str,
        *,
        pid: int | None = None,
        message: str = "",
        error: str | None = None,
    ) -> None:
        paths = self._require_paths()
        config = self._require_config()
        current_pid = self._process_ops.getpid() if pid is None else pid
        now = _format_time(self._clock())
        existing = _read_json(paths.status_file)
        started_at = self.started_at or existing.get("started_at") or now
        payload = _runtime_metadata(
            pid=current_pid,
            status=status,
            service_name=config.gateway.service_name,
            home=self.home,
            started_at=started_at,
        )
        payload["updated_at"] = now
        payload["message"] = message
        if error:
            payload["error"] = error
        paths.status_file.parent.mkdir(parents=True, exist_ok=True)
        paths.status_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _require_config(self) -> LokiSentinelConfig:
        if self.config is None:
            raise RuntimeError("gateway config is not loaded")
        return self.config

    def _require_paths(self) -> GatewayPaths:
        if self.paths is None:
            raise RuntimeError("gateway paths are not resolved")
        return self.paths


def run_foreground(replace: bool = False, **runner_kwargs: Any) -> bool:
    """Run the gateway foreground lifecycle with SIGINT/SIGTERM handling."""

    return asyncio.run(GatewayRunner(**runner_kwargs).run(replace=replace))


def healthcheck(
    *,
    config: LokiSentinelConfig | None = None,
    config_factory: ConfigFactory = load_config,
    home: Path | None = None,
    include_network: bool = False,
    network_checks: NetworkChecks | None = None,
) -> dict[str, Any]:
    """Return structured local readiness checks without default network calls."""

    resolved_home = (home or get_loki_sentinel_home()).expanduser()
    checks: list[dict[str, Any]] = []
    loaded_config = config
    try:
        if loaded_config is None:
            loaded_config = _load_config(config_factory, resolved_home)
        checks.append(_check_dict("config_validity", True, "config loaded"))
    except Exception as exc:
        loaded_config = LokiSentinelConfig()
        checks.append(_check_dict("config_validity", False, "config failed to load", str(exc)))

    state_check = check_path_writable(resolved_home)
    checks.append(
        _check_dict(
            "state_path_writable",
            state_check.ok,
            state_check.message,
            state_check.detail,
        )
    )
    checks.append(
        _check_dict(
            "feishu_adapter_configured",
            bool(loaded_config.feishu.app_id and loaded_config.feishu.app_secret),
            "Feishu adapter configured"
            if loaded_config.feishu.app_id and loaded_config.feishu.app_secret
            else "FEISHU_APP_ID and FEISHU_APP_SECRET are required",
        )
    )
    checks.append(
        _check_dict(
            "grafana_config_present",
            bool(loaded_config.grafana.url and loaded_config.grafana.api_key),
            "Grafana config present"
            if loaded_config.grafana.url and loaded_config.grafana.api_key
            else "GRAFANA_URL and GRAFANA_API_KEY are required",
        )
    )
    checks.append(
        _check_dict(
            "model_configured",
            bool(loaded_config.model.model),
            "model configured" if loaded_config.model.model else "LOKI_SENTINEL_MODEL is required",
        )
    )

    if include_network:
        if network_checks is None:
            checks.append(
                _check_dict(
                    "network_checks",
                    True,
                    "network checks requested but no checker configured",
                    network=True,
                    skipped=True,
                )
            )
        else:
            for item in network_checks(loaded_config):
                checks.append(_coerce_check(item, network=True))

    ok = all(check["ok"] for check in checks)
    return {
        "ok": ok,
        "status": "ok" if ok else "error",
        "network_checks_enabled": include_network,
        "home": str(resolved_home),
        "checks": checks,
    }


def _load_config(factory: ConfigFactory, home: Path) -> LokiSentinelConfig:
    try:
        return factory(home=home)
    except TypeError:
        return factory()


def _gateway_paths(home: Path, config: LokiSentinelConfig) -> GatewayPaths:
    return GatewayPaths(
        home=home,
        pid_file=_home_path(home, config.gateway.pid_file),
        status_file=_home_path(home, config.gateway.status_file),
    )


def _home_path(home: Path, configured: str) -> Path:
    path = Path(configured).expanduser()
    return path if path.is_absolute() else home / path


def _install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    request_stop: Callable[[str], None],
) -> SignalCleanup:
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop, sig.name)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
        installed.append(sig)

    def cleanup() -> None:
        for sig in installed:
            try:
                loop.remove_signal_handler(sig)
            except (RuntimeError, ValueError):
                pass

    return cleanup


def _runtime_metadata(
    *,
    pid: int,
    status: str,
    service_name: str,
    home: Path,
    started_at: str,
) -> dict[str, Any]:
    return {
        "project": APP_NAME,
        "service_name": service_name,
        "home": _safe_resolve(home),
        "pid": pid,
        "status": status,
        "started_at": started_at,
        "updated_at": started_at,
    }


def _owned_by_this_gateway(
    *,
    pid: int,
    pid_record: Mapping[str, Any],
    status_record: Mapping[str, Any],
    service_name: str,
    home: Path,
) -> bool:
    return _record_matches(pid_record, pid, service_name, home) or _record_matches(
        status_record,
        pid,
        service_name,
        home,
    )


def _record_matches(
    record: Mapping[str, Any],
    pid: int,
    service_name: str,
    home: Path,
) -> bool:
    return (
        record.get("project") == APP_NAME
        and record.get("service_name") == service_name
        and record.get("home") == _safe_resolve(home)
        and _record_pid(record) == pid
    )


def _read_pid_record(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        try:
            return {"pid": int(raw)}
        except ValueError:
            return {}
    if isinstance(payload, Mapping):
        return dict(payload)
    if isinstance(payload, int):
        return {"pid": payload}
    return {}


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}


def _record_pid(record: Mapping[str, Any]) -> int | None:
    try:
        pid = int(record.get("pid", 0))
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _reply_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, MessageReply):
        return result.text
    if isinstance(result, AgentResult):
        return result.reply
    reply = getattr(result, "reply", None)
    if reply is not None:
        return str(reply)
    return str(result)


async def _safe_disconnect(adapter: BasePlatformAdapter) -> None:
    try:
        await adapter.disconnect()
    except Exception:
        return


async def _maybe_await(value: Awaitable[Any] | Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _check_dict(
    name: str,
    ok: bool,
    message: str,
    detail: str = "",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "ok": bool(ok),
        "message": message,
        "detail": detail,
    }
    payload.update(extra)
    return payload


def _coerce_check(item: CheckResult | Mapping[str, Any], *, network: bool) -> dict[str, Any]:
    if isinstance(item, CheckResult):
        payload = asdict(item)
    else:
        payload = dict(item)
    payload.setdefault("detail", "")
    payload["ok"] = bool(payload.get("ok"))
    payload["network"] = network
    return payload


def _safe_resolve(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path.absolute())


def _process_command(pid: int) -> str:
    proc_cmdline = Path("/proc") / str(pid) / "cmdline"
    try:
        raw = proc_cmdline.read_bytes()
    except OSError:
        raw = b""
    if raw:
        return " ".join(part.decode(errors="replace") for part in raw.split(b"\0") if part)

    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _command_looks_like_gateway(command: str) -> bool:
    normalized = " ".join(command.split()).lower()
    if not normalized:
        return False
    has_app = "loki_sentinel" in normalized or "loki-sentinel" in normalized
    return has_app and "gateway" in normalized and "run" in normalized


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _monotonic_seconds() -> float:
    return asyncio.get_running_loop().time()


__all__ = [
    "GatewayRunner",
    "OsProcessOps",
    "ProcessOps",
    "healthcheck",
    "run_foreground",
]
