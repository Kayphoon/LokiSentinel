import pytest

from loki_sentinel.codebase import CodebaseAccessError, resolve_code_path, resolve_codebases
from loki_sentinel.config import CodebaseConfig


def test_symlink_escape_is_rejected(tmp_path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.py"
    outside_file.write_text("SECRET = True\n", encoding="utf-8")
    (root / "linked.py").symlink_to(outside_file)

    codebases = resolve_codebases([CodebaseConfig(name="repo", path=str(root))])

    with pytest.raises(CodebaseAccessError) as exc:
        resolve_code_path("linked.py", codebases, codebase_name="repo")

    assert exc.value.code == "path_outside_allowlist"


def test_path_traversal_is_rejected(tmp_path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = True\n", encoding="utf-8")
    codebases = resolve_codebases([CodebaseConfig(name="repo", path=str(root))])

    with pytest.raises(CodebaseAccessError) as exc:
        resolve_code_path("../outside/secret.py", codebases, codebase_name="repo")

    assert exc.value.code == "path_outside_allowlist"


def test_resolved_relative_paths_stay_inside_named_codebase(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "src"
    src.mkdir(parents=True)
    target = src / "app.py"
    target.write_text("print('ok')\n", encoding="utf-8")
    codebases = resolve_codebases([CodebaseConfig(name="repo", path=str(root))])

    resolved = resolve_code_path("src/app.py", codebases, codebase_name="repo")

    assert resolved.absolute_path == target.resolve()
    assert resolved.relative_path == "src/app.py"
    assert resolved.codebase.name == "repo"
