from pathlib import Path

import yaml

from loki_sentinel import cli
from loki_sentinel.config import load_config
from loki_sentinel.gateway.service import ServiceResult
from loki_sentinel.redaction import MASK


def test_config_show_masks_secrets_by_default(capsys, monkeypatch) -> None:
    raw_values = {
        "grafana": {"api_key": "grafana-secret"},
        "feishu": {"app_secret": "feishu-secret"},
        "model": {
            "litellm_api_key": "model-secret",
            "provider_keys": {"OPENAI_API_KEY": "openai-secret"},
        },
    }
    monkeypatch.setattr(cli, "_load_config", lambda: load_config(raw_values, env={}))

    exit_code = cli.main(["config", "show"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert MASK in captured.out
    assert "grafana-secret" not in captured.out
    assert "feishu-secret" not in captured.out
    assert "model-secret" not in captured.out
    assert "openai-secret" not in captured.out
    assert captured.err == ""


def test_config_show_raw_warns_and_prints_secrets(capsys, monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "_load_config",
        lambda: load_config({"grafana": {"api_key": "grafana-secret"}}, env={}),
    )

    exit_code = cli.main(["config", "show", "--raw"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "grafana-secret" in captured.out
    assert "WARNING" in captured.err


def test_config_init_does_not_overwrite_existing_file(tmp_path: Path, capsys, monkeypatch) -> None:
    home = tmp_path / "home"
    path = home / "config.yaml"
    path.parent.mkdir()
    path.write_text("grafana:\n  url: existing\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_get_home", lambda: home)

    exit_code = cli.main(["config", "init"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "already exists" in captured.err
    assert path.read_text(encoding="utf-8") == "grafana:\n  url: existing\n"


def test_config_set_updates_dotted_key(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(cli, "_get_home", lambda: home)

    exit_code = cli.main(["config", "set", "grafana.url", "https://grafana.example.test"])

    assert exit_code == 0
    stored = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert stored == {"grafana": {"url": "https://grafana.example.test"}}


def test_gateway_status_handles_missing_pid(capsys, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    class FakeService:
        def status(self, manager="auto"):
            calls.append(("status", manager))
            return ServiceResult(
                ok=False,
                action="status",
                manager=manager,
                status="not_installed",
                message="gateway service is not installed",
                service_file="/tmp/missing.service",
                env_file="/tmp/gateway.env",
            )

    monkeypatch.setattr(cli, "_service", FakeService())

    exit_code = cli.main(["gateway", "status", "--manager", "systemd"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert calls == [("status", "systemd")]
    assert "not_installed" in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_gateway_run_delegates_to_runner(monkeypatch) -> None:
    calls: list[bool] = []

    def fake_run_foreground(*, replace=False):
        calls.append(replace)
        return True

    monkeypatch.setattr(cli, "_run_foreground", fake_run_foreground)

    exit_code = cli.main(["gateway", "run", "--replace"])

    assert exit_code == 0
    assert calls == [True]


def test_gateway_service_commands_call_service_functions(capsys, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    class FakeService:
        def start(self, manager="auto"):
            calls.append(("start", manager))
            return ServiceResult(True, "start", manager, "started", "gateway service started")

        def stop(self, manager="auto"):
            calls.append(("stop", manager))
            return ServiceResult(True, "stop", manager, "stopped", "gateway service stopped")

        def restart(self, manager="auto"):
            calls.append(("restart", manager))
            return ServiceResult(True, "restart", manager, "restarted", "gateway service restarted")

        def install(self, manager="auto"):
            calls.append(("install", manager))
            return ServiceResult(True, "install", manager, "installed", "gateway service installed")

        def uninstall(self, manager="auto"):
            calls.append(("uninstall", manager))
            return ServiceResult(
                True, "uninstall", manager, "uninstalled", "gateway service uninstalled"
            )

    monkeypatch.setattr(cli, "_service", FakeService())

    exit_code = cli.main(["gateway", "setup", "--manager", "launchd"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert calls == [("install", "launchd"), ("start", "launchd")]
    assert "launchctl" not in captured.out
    assert "systemctl" not in captured.out


def test_setup_wizard_writes_config_and_gateway_env(tmp_path: Path, capsys, monkeypatch) -> None:
    home = tmp_path / "home"
    root = tmp_path / "repo"
    root.mkdir()
    answers = iter(
        [
            "openai/gpt-4.1-mini",
            "https://litellm.example.test",
            "model-secret",
            "https://grafana.example.test",
            "grafana-secret",
            "loki-uid",
            "",
            "cli_app_id",
            "feishu-secret",
            "feishu",
            "ou_bot",
            "u_bot",
            "Loki Bot",
            "ou_allowed",
            "oc_allowed",
            str(root),
            "n",
        ]
    )
    monkeypatch.setattr(cli, "_get_home", lambda: home)
    monkeypatch.setattr(cli, "_prompt_input", lambda _prompt: next(answers))
    monkeypatch.setattr(cli, "_prompt_secret", lambda _prompt: next(answers))

    exit_code = cli.main(["setup"])

    captured = capsys.readouterr()
    assert exit_code == 0
    stored = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert stored["model"]["model"] == "openai/gpt-4.1-mini"
    assert stored["model"]["api_base"] == "https://litellm.example.test"
    assert stored["model"]["litellm_api_key"] == "model-secret"
    assert stored["grafana"]["url"] == "https://grafana.example.test"
    assert stored["grafana"]["api_key"] == "grafana-secret"
    assert stored["grafana"]["loki_datasource_uid"] == "loki-uid"
    assert stored["feishu"]["app_id"] == "cli_app_id"
    assert stored["feishu"]["app_secret"] == "feishu-secret"
    assert stored["feishu"]["allowed_users"] == ["ou_allowed"]
    assert stored["feishu"]["allowed_chats"] == ["oc_allowed"]
    assert stored["codebases"][0]["path"] == str(root)
    gateway_env = (home / "gateway.env").read_text(encoding="utf-8")
    assert "LOKI_SENTINEL_MODEL='openai/gpt-4.1-mini'" in gateway_env
    assert "GRAFANA_API_KEY='grafana-secret'" in gateway_env
    assert "FEISHU_APP_SECRET='feishu-secret'" in gateway_env
    assert "configuration written" in captured.out
    assert "gateway service skipped" in captured.out


def test_setup_wizard_can_install_and_start_gateway_service(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    home = tmp_path / "home"
    calls: list[tuple[str, str]] = []
    answers = iter(
        [
            "openai/gpt-4.1-mini",
            "",
            "model-secret",
            "https://grafana.example.test",
            "grafana-secret",
            "",
            "Loki",
            "cli_app_id",
            "feishu-secret",
            "feishu",
            "",
            "",
            "",
            "",
            "",
            "",
            "y",
        ]
    )

    class FakeService:
        def install(self, manager="auto"):
            calls.append(("install", manager))
            return ServiceResult(True, "install", manager, "installed", "gateway service installed")

        def start(self, manager="auto"):
            calls.append(("start", manager))
            return ServiceResult(True, "start", manager, "started", "gateway service started")

    monkeypatch.setattr(cli, "_get_home", lambda: home)
    monkeypatch.setattr(cli, "_prompt_input", lambda _prompt: next(answers))
    monkeypatch.setattr(cli, "_prompt_secret", lambda _prompt: next(answers))
    monkeypatch.setattr(cli, "_service", FakeService())

    exit_code = cli.main(["setup", "--manager", "launchd"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert calls == [("install", "launchd"), ("start", "launchd")]
    assert "gateway install: installed" in captured.out
    assert "gateway start: started" in captured.out


def test_setup_wizard_keeps_existing_values_when_answers_are_blank(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    root = tmp_path / "repo"
    root.mkdir()
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "model": {
                    "model": "existing-model",
                    "api_base": "https://litellm.example.test",
                    "litellm_api_key": "existing-model-secret",
                },
                "grafana": {
                    "url": "https://grafana.example.test",
                    "api_key": "existing-grafana-secret",
                    "loki_datasource_uid": "loki-uid",
                    "loki_datasource_name": None,
                },
                "feishu": {
                    "app_id": "existing-app-id",
                    "app_secret": "existing-feishu-secret",
                    "domain": "feishu",
                    "allowed_users": ["ou_existing"],
                    "allowed_chats": ["oc_existing"],
                },
                "codebases": [
                    {
                        "name": "api",
                        "path": str(root),
                        "services": ["payment"],
                        "include": ["src/**"],
                        "exclude": [".git/**"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    answers = iter([""] * 16 + ["n"])
    monkeypatch.setattr(cli, "_get_home", lambda: home)
    monkeypatch.setattr(cli, "_prompt_input", lambda _prompt: next(answers))
    monkeypatch.setattr(cli, "_prompt_secret", lambda _prompt: next(answers))

    exit_code = cli.main(["setup"])

    assert exit_code == 0
    stored = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert stored["model"]["model"] == "existing-model"
    assert stored["model"]["litellm_api_key"] == "existing-model-secret"
    assert stored["feishu"]["allowed_users"] == ["ou_existing"]
    assert stored["codebases"][0]["name"] == "api"
    assert stored["codebases"][0]["services"] == ["payment"]
    assert stored["codebases"][0]["include"] == ["src/**"]


def test_cli_has_no_chat_command(capsys) -> None:
    assert cli.main(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert "config" in help_text
    assert "doctor" in help_text
    assert "healthcheck" in help_text
    assert "gateway" in help_text
    assert "setup" in help_text
    assert "chat" not in help_text
    assert cli.main(["chat"]) == 2
