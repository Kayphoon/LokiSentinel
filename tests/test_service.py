import subprocess
from pathlib import Path

from loki_sentinel.gateway import service


class FakeRunner:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        command,
        *,
        check=False,
        capture_output=True,
        text=True,
        timeout=None,
    ):
        self.calls.append(tuple(command))
        return subprocess.CompletedProcess(tuple(command), self.returncode, self.stdout, "")


def _forbidden_markers() -> tuple[str, ...]:
    return (
        "".join(("GRAFANA_API_", "KEY")),
        "".join(("FEISHU_APP_", "SECRET")),
        "".join(("OPENAI_API_", "KEY")),
        "".join(("Bear", "er")),
    )


def test_launchd_plist_has_expected_command_and_no_secrets(tmp_path: Path) -> None:
    content = service.generate_launchd_plist(
        home=tmp_path / "loki-home",
        python_executable="/opt/loki/bin/python",
        working_directory=tmp_path,
    )

    assert "dev.loki-sentinel.gateway" in content
    assert "/opt/loki/bin/python -m loki_sentinel gateway run --replace" in content
    assert str(tmp_path / "loki-home" / "gateway.env") in content
    assert all(marker not in content for marker in _forbidden_markers())
    assert "su" + "do" not in content


def test_systemd_unit_has_expected_command_and_no_secrets(tmp_path: Path) -> None:
    content = service.generate_systemd_unit(
        home=tmp_path / "loki-home",
        python_executable="/opt/loki/bin/python",
        working_directory=tmp_path,
    )

    assert "ExecStart=/bin/sh -lc" in content
    assert "/opt/loki/bin/python -m loki_sentinel gateway run --replace" in content
    assert f"EnvironmentFile=-{tmp_path / 'loki-home' / 'gateway.env'}" in content
    assert "system" not in service.service_paths("systemd", user_home=tmp_path).service_file.parts
    assert all(marker not in content for marker in _forbidden_markers())
    assert "su" + "do" not in content


def test_install_uses_mocked_subprocess_only(tmp_path: Path) -> None:
    runner = FakeRunner()

    result = service.install(
        "systemd",
        home=tmp_path / "loki-home",
        user_home=tmp_path / "user-home",
        runner=runner,
        python_executable="/opt/loki/bin/python",
    )

    assert result.ok is True
    assert result.status == "installed"
    assert runner.calls == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "loki-sentinel-gateway.service"),
    ]
    unit_path = tmp_path / "user-home" / ".config" / "systemd" / "user" / service.SYSTEMD_UNIT
    assert unit_path.exists()
    assert "/opt/loki/bin/python -m loki_sentinel gateway run --replace" in unit_path.read_text(
        encoding="utf-8"
    )


def test_status_reports_not_installed_cleanly(tmp_path: Path) -> None:
    runner = FakeRunner(stdout="active")

    result = service.status(
        "launchd",
        home=tmp_path / "loki-home",
        user_home=tmp_path / "user-home",
        runner=runner,
    )

    assert result.ok is False
    assert result.status == "not_installed"
    assert result.message == "gateway service is not installed"
    assert result.commands == ()
    assert runner.calls == []
