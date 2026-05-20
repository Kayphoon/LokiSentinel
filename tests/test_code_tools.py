import json

from loki_sentinel.config import CodebaseConfig, CodeInvestigationConfig, LokiSentinelConfig
from loki_sentinel.tools.code import CODE_TOOL_NAMES, dispatch_code_tool, get_code_tool_definitions


def _config(root, *, max_file_bytes: int = 200, max_read_lines: int = 2) -> LokiSentinelConfig:
    return LokiSentinelConfig(
        codebases=[
            CodebaseConfig(
                name="repo",
                path=str(root),
                services=["api"],
                include=["src/**"],
            )
        ],
        code_investigation=CodeInvestigationConfig(
            max_search_results=10,
            max_file_bytes=max_file_bytes,
            max_read_lines=max_read_lines,
            show_absolute_paths=False,
        ),
    )


def _json_result(rendered: str) -> dict:
    return json.loads(rendered)


def test_code_tool_definitions_are_read_only_and_separate_from_loki_registry() -> None:
    definitions = get_code_tool_definitions()
    names = {definition["function"]["name"] for definition in definitions}

    assert names == set(CODE_TOOL_NAMES) == {"code_search", "code_read"}
    assert not any(name in names for name in {"write_file", "patch", "delete", "shell"})
    assert all(definition["type"] == "function" for definition in definitions)


def test_code_search_only_reads_allowlisted_roots(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "src"
    outside = tmp_path / "outside"
    src.mkdir(parents=True)
    outside.mkdir()
    (src / "handler.py").write_text(
        "class PaymentTimeoutError(Exception):\n    pass\n",
        encoding="utf-8",
    )
    (outside / "handler.py").write_text(
        "class PaymentTimeoutError(Exception):\n    pass\n",
        encoding="utf-8",
    )

    result = _json_result(
        dispatch_code_tool(
            "code_search",
            {"query": "PaymentTimeoutError", "service": "api"},
            config=_config(root),
        )
    )

    assert result["ok"] is True
    assert result["data"]["searched_codebases"] == ["repo"]
    assert [item["path"] for item in result["data"]["results"]] == ["repo:src/handler.py"]
    assert str(outside) not in json.dumps(result, ensure_ascii=False)


def test_code_read_returns_bounded_normalized_ranges(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "src"
    src.mkdir(parents=True)
    (src / "handler.py").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

    result = _json_result(
        dispatch_code_tool(
            "code_read",
            {"path": "src/handler.py", "codebase": "repo", "offset": 2, "limit": 99},
            config=_config(root),
        )
    )

    assert result["ok"] is True
    assert result["data"]["path"] == "repo:src/handler.py"
    assert result["data"]["lines"] == [
        {"line_number": 2, "text": "two"},
        {"line_number": 3, "text": "three"},
    ]
    assert str(root) not in json.dumps(result, ensure_ascii=False)


def test_code_tools_skip_binary_large_and_default_ignored_files(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "src"
    git_dir = root / ".git"
    node_dir = root / "node_modules" / "pkg"
    src.mkdir(parents=True)
    git_dir.mkdir()
    node_dir.mkdir(parents=True)
    (git_dir / "config").write_text("NeedleInIgnoredGit\n", encoding="utf-8")
    (node_dir / "index.js").write_text("NeedleInIgnoredNode\n", encoding="utf-8")
    (src / "image.png").write_bytes(b"\x00NeedleInBinary")
    (src / "large.py").write_text("NeedleInLarge\n" + "x" * 1000, encoding="utf-8")
    (src / "handler.py").write_text("safe = True\n", encoding="utf-8")
    cfg = _config(root, max_file_bytes=100)

    ignored_search = _json_result(
        dispatch_code_tool("code_search", {"query": "NeedleInIgnored"}, config=cfg)
    )
    large_search = _json_result(
        dispatch_code_tool("code_search", {"query": "NeedleInLarge"}, config=cfg)
    )
    binary_read = _json_result(
        dispatch_code_tool("code_read", {"path": "src/image.png", "codebase": "repo"}, config=cfg)
    )
    large_read = _json_result(
        dispatch_code_tool("code_read", {"path": "src/large.py", "codebase": "repo"}, config=cfg)
    )
    git_read = _json_result(
        dispatch_code_tool("code_read", {"path": ".git/config", "codebase": "repo"}, config=cfg)
    )

    assert ignored_search["ok"] is True
    assert ignored_search["data"]["results"] == []
    assert large_search["ok"] is True
    assert large_search["data"]["results"] == []
    assert binary_read["ok"] is False
    assert binary_read["error"]["code"] == "binary_file"
    assert large_read["ok"] is False
    assert large_read["error"]["code"] == "file_too_large"
    assert git_read["ok"] is False
    assert git_read["error"]["code"] == "path_excluded"


def test_code_read_rejects_absolute_paths_outside_allowlist(tmp_path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.py"
    outside_file.write_text("SECRET = True\n", encoding="utf-8")

    result = _json_result(
        dispatch_code_tool("code_read", {"path": str(outside_file)}, config=_config(root))
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "path_outside_allowlist"
