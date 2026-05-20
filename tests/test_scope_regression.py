import ast
import json
import tomllib
from pathlib import Path

from loki_sentinel import cli
from loki_sentinel.config import (
    CodebaseConfig,
    CodeInvestigationConfig,
    FeishuConfig,
    GrafanaConfig,
    LokiSentinelConfig,
    ModelConfig,
)
from loki_sentinel.gateway.runner import healthcheck
from loki_sentinel.tools.code import dispatch_code_tool

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_RUNTIME_DEPENDENCIES = {"fastapi", "uvicorn", "fastmcp", "mcp"}


def test_no_fastapi_uvicorn_mcp_runtime_dependencies(capsys) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime_dependencies = {
        _dependency_name(dependency) for dependency in project["project"].get("dependencies", [])
    }

    assert runtime_dependencies.isdisjoint(FORBIDDEN_RUNTIME_DEPENDENCIES)
    assert cli.main(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert "config" in help_text
    assert "doctor" in help_text
    assert "healthcheck" in help_text
    assert "gateway" in help_text
    assert "chat" not in help_text
    assert cli.main(["chat"]) == 2


def test_no_external_network_in_default_suite(tmp_path: Path) -> None:
    unsafe_calls = _find_unsafe_test_calls()
    assert unsafe_calls == []

    network_calls: list[str] = []

    def forbidden_network_check(_config: LokiSentinelConfig):
        network_calls.append("network")
        raise AssertionError("default healthcheck must not call external network checks")

    config = LokiSentinelConfig(
        model=ModelConfig(model="openai/gpt-test"),
        grafana=GrafanaConfig(url="https://grafana.example.test", api_key="grafana-key"),
        feishu=FeishuConfig(app_id="cli_test", app_secret="secret_test"),
    )

    result = healthcheck(
        config=config,
        home=tmp_path / "home",
        include_network=False,
        network_checks=forbidden_network_check,
    )

    assert result["network_checks_enabled"] is False
    assert result["ok"] is True
    assert network_calls == []


def test_no_code_access_outside_allowlist_in_e2e(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    src = root / "src"
    outside = tmp_path / "outside"
    src.mkdir(parents=True)
    outside.mkdir()
    (src / "handler.py").write_text("SAFE = 'PaymentTimeoutError'\n", encoding="utf-8")
    outside_file = outside / "secret.py"
    outside_file.write_text("SECRET = 'PaymentTimeoutError'\n", encoding="utf-8")
    (src / "linked_secret.py").symlink_to(outside_file)
    config = LokiSentinelConfig(
        codebases=[
            CodebaseConfig(name="repo", path=str(root), services=["payment"], include=["src/**"])
        ],
        code_investigation=CodeInvestigationConfig(
            enabled=True,
            max_search_results=10,
            max_file_bytes=10_000,
            max_read_lines=20,
            show_absolute_paths=False,
        ),
    )

    search = _json_result(
        dispatch_code_tool("code_search", {"query": "PaymentTimeoutError"}, config=config)
    )
    absolute_escape = _json_result(
        dispatch_code_tool("code_read", {"path": str(outside_file)}, config=config)
    )
    traversal_escape = _json_result(
        dispatch_code_tool(
            "code_read",
            {"path": "../outside/secret.py", "codebase": "repo"},
            config=config,
        )
    )
    symlink_escape = _json_result(
        dispatch_code_tool(
            "code_read",
            {"path": "src/linked_secret.py", "codebase": "repo"},
            config=config,
        )
    )

    assert search["ok"] is True
    assert [item["path"] for item in search["data"]["results"]] == ["repo:src/handler.py"]
    assert str(outside) not in json.dumps(search, ensure_ascii=False)
    assert absolute_escape["error"]["code"] == "path_outside_allowlist"
    assert traversal_escape["error"]["code"] == "path_outside_allowlist"
    assert symlink_escape["error"]["code"] == "path_outside_allowlist"


def _dependency_name(requirement: str) -> str:
    normalized = requirement.split(";", 1)[0].split("[", 1)[0].strip().lower()
    for separator in ("<", ">", "=", "!", "~"):
        normalized = normalized.split(separator, 1)[0].strip()
    return normalized.replace("_", "-")


def _find_unsafe_test_calls() -> list[str]:
    unsafe: list[str] = []
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            dotted = _call_name(node.func)
            if dotted in {
                "requests.get",
                "requests.post",
                "requests.put",
                "requests.delete",
                "requests.request",
                "subprocess.run",
                "subprocess.call",
                "subprocess.check_call",
                "subprocess.check_output",
                "subprocess.Popen",
                "urllib.request.urlopen",
                "socket.create_connection",
            }:
                unsafe.append(f"{path.relative_to(ROOT)}:{node.lineno}:{dotted}")
    return unsafe


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _json_result(rendered: str) -> dict:
    return json.loads(rendered)
