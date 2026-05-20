"""Tests for README and environment example documentation."""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXTERNAL_URL_PATTERN = r"https?://(?![^\s#]*\.example\.test\b)[^\s#]+\.(?:com|cn|net|io|dev)\b"


def _read_root_file(name: str) -> str:
    path = PROJECT_ROOT / name
    assert path.exists(), f"Missing required root file: {name}"
    return path.read_text(encoding="utf-8")


def test_readme_declares_no_cli_chat_fastapi_or_mcp() -> None:
    """README states unsupported runtime surfaces explicitly."""
    readme = _read_root_file("README.md")
    lowered = readme.casefold()

    assert (
        "does not expose an\nmcp runtime" in lowered or "does not expose an mcp runtime" in lowered
    )
    assert "does not run a fastapi server" in lowered
    assert "does not provide cli chat" in lowered
    assert "cli is for\nconfiguration" in lowered or "cli is for configuration" in lowered


def test_env_example_has_no_real_secrets() -> None:
    """The env example uses placeholder values only."""
    env_example = _read_root_file(".env.example")

    required_placeholders = (
        "your-feishu-app-id",
        "your-feishu-app-secret",
        "your-grafana-api-key",
        "https://grafana.example.test",
    )
    for placeholder in required_placeholders:
        assert placeholder in env_example

    forbidden_patterns = (
        r"(?i)xox[baprs]-",
        r"(?i)ghp_[a-z0-9]",
        r"(?i)sk-[a-z0-9]{16,}",
        r"(?i)secret_[a-z0-9]{8,}",
        r"(?i)bearer\s+[a-z0-9._-]{12,}",
        EXTERNAL_URL_PATTERN,
    )
    for pattern in forbidden_patterns:
        assert re.search(pattern, env_example) is None, pattern


def test_readme_documents_feishu_websocket_not_custom_bot() -> None:
    """README explains why an App Bot WebSocket integration is required."""
    readme = _read_root_file("README.md")

    assert "Feishu App Bot" in readme
    assert "WebSocket" in readme
    assert "custom bot webhook is not enough" in readme
    assert "im.message.receive_v1" in readme
    assert "FEISHU_APP_ID" in readme
    assert "FEISHU_APP_SECRET" in readme


def test_readme_lists_gateway_commands() -> None:
    """README lists the expected admin gateway and diagnostic commands."""
    readme = _read_root_file("README.md")

    commands = (
        "loki-sentinel setup",
        "loki-sentinel config init",
        "loki-sentinel config show",
        "loki-sentinel config set",
        "loki-sentinel doctor",
        "loki-sentinel healthcheck",
        "loki-sentinel gateway run",
        "loki-sentinel gateway start",
        "loki-sentinel gateway stop",
        "loki-sentinel gateway restart",
        "loki-sentinel gateway status",
        "loki-sentinel gateway install",
        "loki-sentinel gateway uninstall",
        "loki-sentinel gateway setup",
    )
    for command in commands:
        assert command in readme

    assert "launchd" in readme
    assert "systemd" in readme


def test_readme_documents_agent_workflow_and_reply_contract() -> None:
    """README documents the Feishu workflow and required Chinese reply sections."""
    readme = _read_root_file("README.md")

    workflow_terms = (
        "Receive a Feishu message",
        "Ask for clarification",
        "Query Loki",
        "Extract configured signals",
        "code_search",
        "code_read",
    )
    for term in workflow_terms:
        assert term in readme

    for label in ("结论", "范围", "日志证据", "代码证据", "可能根因", "修复方案", "验证建议"):
        assert f"{label}：" in readme


def test_readme_documents_codebase_allowlist() -> None:
    """README states read-only access inside configured codebase roots only."""
    readme = _read_root_file("README.md")
    lowered = readme.casefold()

    assert "codebase allowlist" in lowered
    assert "configured allowlisted repo roots" in lowered
    assert "can only read text files" in lowered
    assert "never writes files" in lowered
    assert "executes shell commands" in lowered
    assert "path traversal and symlink escapes are rejected" in lowered
