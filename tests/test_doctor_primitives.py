from loki_sentinel.config import (
    CodebaseConfig,
    check_codebase_allowlist,
    check_config_presence,
    check_dependency_importable,
    check_path_writable,
)


def test_config_presence_reports_structured_result(tmp_path) -> None:
    result = check_config_presence(tmp_path)

    assert result.name == "config_presence"
    assert result.ok is False
    assert str(tmp_path / "config.yaml") == result.detail


def test_dependency_importability_uses_import_specs_only() -> None:
    result = check_dependency_importable("yaml")

    assert result.name == "dependency_importable"
    assert result.ok is True


def test_codebase_allowlist_valid_result(tmp_path) -> None:
    result = check_codebase_allowlist([CodebaseConfig(name="repo", path=str(tmp_path))])

    assert result.ok is True


def test_path_writability_reports_structured_result(tmp_path) -> None:
    result = check_path_writable(tmp_path / "new-file")

    assert result.name == "path_writable"
    assert result.ok is True
