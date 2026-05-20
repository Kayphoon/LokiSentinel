"""User-level gateway service generation and lifecycle helpers."""

from __future__ import annotations

import os
import platform
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from xml.sax.saxutils import escape

from loki_sentinel.constants import HOME_ENV_VAR, get_loki_sentinel_home

ServiceManager = Literal["launchd", "systemd"]
ManagerSelection = ServiceManager | Literal["auto"]

LAUNCHD_LABEL = "dev.loki-sentinel.gateway"
LAUNCHD_FILENAME = f"{LAUNCHD_LABEL}.plist"
SYSTEMD_UNIT = "loki-sentinel-gateway.service"
ENV_FILENAME = "gateway.env"
_DEFAULT_TIMEOUT = 30.0


class CommandRunner(Protocol):
    """Subprocess seam used by tests and the CLI."""

    def run(
        self,
        command: Sequence[str],
        *,
        check: bool = False,
        capture_output: bool = True,
        text: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run *command* and return a subprocess-compatible result."""


class SubprocessCommandRunner:
    """Production command runner backed by ``subprocess.run``."""

    def run(
        self,
        command: Sequence[str],
        *,
        check: bool = False,
        capture_output: bool = True,
        text: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(command),
            check=check,
            capture_output=capture_output,
            text=text,
            timeout=timeout,
        )


@dataclass(frozen=True, slots=True)
class ServicePaths:
    """Resolved user-level service paths."""

    manager: ServiceManager
    service_file: Path
    env_file: Path
    home: Path

    def to_dict(self) -> dict[str, str]:
        return {
            "manager": self.manager,
            "service_file": str(self.service_file),
            "env_file": str(self.env_file),
            "home": str(self.home),
        }


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Serializable subprocess outcome."""

    command: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ServiceResult:
    """Structured lifecycle result for future CLI rendering."""

    ok: bool
    action: str
    manager: ServiceManager | str
    status: str
    message: str
    service_file: str = ""
    env_file: str = ""
    commands: tuple[CommandResult, ...] = ()
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["commands"] = [command.to_dict() for command in self.commands]
        data["metadata"] = dict(self.metadata or {})
        return data


def select_manager(manager: ManagerSelection = "auto") -> ServiceManager:
    """Return an explicit service manager, auto-detecting only by OS."""

    if manager in ("launchd", "systemd"):
        return manager
    if manager != "auto":
        raise ValueError(f"unsupported service manager: {manager}")
    system = platform.system().lower()
    if system == "darwin":
        return "launchd"
    if system == "linux":
        return "systemd"
    raise ValueError(f"unsupported platform for gateway service: {platform.system()}")


def service_paths(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
) -> ServicePaths:
    """Return user-level service paths without creating directories."""

    selected = select_manager(manager)
    resolved_home = (home or get_loki_sentinel_home()).expanduser()
    resolved_user_home = (user_home or Path.home()).expanduser()
    if selected == "launchd":
        service_file = resolved_user_home / "Library" / "LaunchAgents" / LAUNCHD_FILENAME
    else:
        service_file = resolved_user_home / ".config" / "systemd" / "user" / SYSTEMD_UNIT
    return ServicePaths(
        manager=selected,
        service_file=service_file,
        env_file=resolved_home / ENV_FILENAME,
        home=resolved_home,
    )


def generate_launchd_plist(
    *,
    home: Path | None = None,
    python_executable: str | None = None,
    working_directory: Path | None = None,
) -> str:
    """Generate macOS LaunchAgent plist content for the gateway."""

    paths = service_paths("launchd", home=home)
    command = _shell_command(paths.env_file, python_executable=python_executable)
    workdir = str((working_directory or _default_working_directory()).expanduser())
    log_dir = paths.home / "logs"
    path_value = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>-lc</string>
        <string>{escape(command)}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>{escape(workdir)}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>{HOME_ENV_VAR}</key>
        <string>{escape(str(paths.home))}</string>
        <key>LOKI_SENTINEL_GATEWAY_ENV</key>
        <string>{escape(str(paths.env_file))}</string>
        <key>PATH</key>
        <string>{escape(path_value)}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>StandardOutPath</key>
    <string>{escape(str(log_dir / "gateway-service.out.log"))}</string>
    <key>StandardErrorPath</key>
    <string>{escape(str(log_dir / "gateway-service.err.log"))}</string>
</dict>
</plist>
"""


def generate_systemd_unit(
    *,
    home: Path | None = None,
    python_executable: str | None = None,
    working_directory: Path | None = None,
) -> str:
    """Generate Linux systemd user unit content for the gateway."""

    paths = service_paths("systemd", home=home)
    command = _shell_command(paths.env_file, python_executable=python_executable)
    workdir = str((working_directory or _default_working_directory()).expanduser())
    return f"""[Unit]
Description=LokiSentinel Gateway
After=network.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
ExecStart=/bin/sh -lc {shlex.quote(command)}
WorkingDirectory={workdir}
Environment={HOME_ENV_VAR}={paths.home}
Environment=LOKI_SENTINEL_GATEWAY_ENV={paths.env_file}
EnvironmentFile=-{paths.env_file}
Restart=on-failure
RestartSec=30
KillSignal=SIGTERM
TimeoutStopSec=60
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""


def install(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
    python_executable: str | None = None,
) -> ServiceResult:
    """Write and register the selected user-level service file."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("install", manager, exc)
    paths.home.mkdir(parents=True, exist_ok=True)
    (paths.home / "logs").mkdir(parents=True, exist_ok=True)
    paths.service_file.parent.mkdir(parents=True, exist_ok=True)
    content = _service_content(paths.manager, home=paths.home, python_executable=python_executable)
    paths.service_file.write_text(content, encoding="utf-8")

    if paths.manager == "launchd":
        commands = _run_commands(
            runner,
            [
                ["launchctl", "bootstrap", _launchd_domain(), str(paths.service_file)],
            ],
        )
    else:
        commands = _run_commands(
            runner,
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", SYSTEMD_UNIT],
            ],
        )
    return _result_from_commands("install", paths, commands, "installed")


def uninstall(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> ServiceResult:
    """Unregister and remove the selected user-level service file."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("uninstall", manager, exc)
    if paths.manager == "launchd":
        commands = _run_commands(
            runner,
            [["launchctl", "bootout", f"{_launchd_domain()}/{LAUNCHD_LABEL}"]],
        )
    else:
        commands = _run_commands(
            runner,
            [
                ["systemctl", "--user", "stop", SYSTEMD_UNIT],
                ["systemctl", "--user", "disable", SYSTEMD_UNIT],
                ["systemctl", "--user", "daemon-reload"],
            ],
        )
    paths.service_file.unlink(missing_ok=True)
    return _result_from_commands("uninstall", paths, commands, "uninstalled")


def start(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> ServiceResult:
    """Start the selected user-level service."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("start", manager, exc)
    if not paths.service_file.exists():
        return _not_installed("start", paths)
    if paths.manager == "launchd":
        commands = _run_commands(
            runner,
            [
                ["launchctl", "bootstrap", _launchd_domain(), str(paths.service_file)],
                ["launchctl", "kickstart", f"{_launchd_domain()}/{LAUNCHD_LABEL}"],
            ],
        )
    else:
        commands = _run_commands(
            runner,
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "start", SYSTEMD_UNIT],
            ],
        )
    return _result_from_commands("start", paths, commands, "started")


def stop(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> ServiceResult:
    """Stop the selected user-level service."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("stop", manager, exc)
    if not paths.service_file.exists():
        return _not_installed("stop", paths)
    command = ["launchctl", "bootout", f"{_launchd_domain()}/{LAUNCHD_LABEL}"]
    if paths.manager == "systemd":
        command = ["systemctl", "--user", "stop", SYSTEMD_UNIT]
    commands = _run_commands(runner, [command], timeout=90.0)
    return _result_from_commands("stop", paths, commands, "stopped")


def restart(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> ServiceResult:
    """Restart the selected user-level service."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("restart", manager, exc)
    if not paths.service_file.exists():
        return _not_installed("restart", paths)
    if paths.manager == "launchd":
        command = ["launchctl", "kickstart", "-k", f"{_launchd_domain()}/{LAUNCHD_LABEL}"]
    else:
        command = ["systemctl", "--user", "reload-or-restart", SYSTEMD_UNIT]
    commands = _run_commands(runner, [command], timeout=90.0)
    return _result_from_commands("restart", paths, commands, "restarted")


def status(
    manager: ManagerSelection = "auto",
    *,
    home: Path | None = None,
    user_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> ServiceResult:
    """Return selected user-level service status without raising when absent."""

    try:
        paths = service_paths(manager, home=home, user_home=user_home)
    except ValueError as exc:
        return _selection_error("status", manager, exc)
    if not paths.service_file.exists():
        return _not_installed("status", paths)
    if paths.manager == "launchd":
        command = ["launchctl", "list", LAUNCHD_LABEL]
        running_stdout = ""
    else:
        command = ["systemctl", "--user", "is-active", SYSTEMD_UNIT]
        running_stdout = "active"
    commands = _run_commands(runner, [command], timeout=10.0)
    last = commands[-1] if commands else CommandResult(tuple(command), 1)
    running = last.returncode == 0 and (not running_stdout or last.stdout.strip() == running_stdout)
    return ServiceResult(
        ok=True,
        action="status",
        manager=paths.manager,
        status="running" if running else "stopped",
        message="gateway service is running" if running else "gateway service is stopped",
        service_file=str(paths.service_file),
        env_file=str(paths.env_file),
        commands=commands,
    )


def _service_content(
    manager: ServiceManager,
    *,
    home: Path,
    python_executable: str | None,
) -> str:
    if manager == "launchd":
        return generate_launchd_plist(home=home, python_executable=python_executable)
    return generate_systemd_unit(home=home, python_executable=python_executable)


def _result_from_commands(
    action: str,
    paths: ServicePaths,
    commands: tuple[CommandResult, ...],
    success_status: str,
) -> ServiceResult:
    ok = all(command.returncode == 0 for command in commands)
    return ServiceResult(
        ok=ok,
        action=action,
        manager=paths.manager,
        status=success_status if ok else "error",
        message=f"gateway service {success_status}" if ok else "gateway service command failed",
        service_file=str(paths.service_file),
        env_file=str(paths.env_file),
        commands=commands,
    )


def _run_commands(
    runner: CommandRunner | None,
    commands: Sequence[Sequence[str]],
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> tuple[CommandResult, ...]:
    active_runner = runner or SubprocessCommandRunner()
    results: list[CommandResult] = []
    for command in commands:
        command_tuple = tuple(command)
        try:
            completed = active_runner.run(
                command_tuple,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            completed_result = CommandResult(command_tuple, 127, stderr=str(exc))
        except subprocess.TimeoutExpired as exc:
            completed_result = CommandResult(
                command_tuple,
                124,
                stdout=_text(exc.output),
                stderr=_text(exc.stderr),
            )
        else:
            completed_result = CommandResult(
                command_tuple,
                int(completed.returncode),
                stdout=_text(completed.stdout),
                stderr=_text(completed.stderr),
            )
        results.append(completed_result)
        if completed_result.returncode != 0:
            break
    return tuple(results)


def _not_installed(action: str, paths: ServicePaths) -> ServiceResult:
    return ServiceResult(
        ok=False,
        action=action,
        manager=paths.manager,
        status="not_installed",
        message="gateway service is not installed",
        service_file=str(paths.service_file),
        env_file=str(paths.env_file),
    )


def _selection_error(action: str, manager: str, exc: ValueError) -> ServiceResult:
    return ServiceResult(
        ok=False,
        action=action,
        manager=manager,
        status="unsupported",
        message=str(exc),
    )


def _shell_command(env_file: Path, *, python_executable: str | None = None) -> str:
    python = shlex.quote(python_executable or sys.executable or "python3")
    quoted_env = shlex.quote(str(env_file))
    return (
        f"set -a; if [ -f {quoted_env} ]; then . {quoted_env}; fi; "
        f"exec {python} -m loki_sentinel gateway run --replace"
    )


def _default_working_directory() -> Path:
    return Path(__file__).resolve().parents[3]


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)
