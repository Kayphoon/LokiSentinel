"""Read-only codebase allowlist and path-safety helpers."""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from loki_sentinel.config import DEFAULT_EXCLUDES, CodebaseConfig

DEFAULT_IGNORED_DIRS = frozenset({".git", "node_modules", ".venv", "dist", "build"})
BINARY_EXTENSIONS = frozenset(
    {
        ".7z",
        ".avif",
        ".bin",
        ".bmp",
        ".class",
        ".dll",
        ".dmg",
        ".exe",
        ".gif",
        ".ico",
        ".jar",
        ".jpeg",
        ".jpg",
        ".lockb",
        ".mov",
        ".mp3",
        ".mp4",
        ".o",
        ".pdf",
        ".png",
        ".pyc",
        ".so",
        ".wasm",
        ".webp",
        ".zip",
    }
)


class CodebaseAccessError(ValueError):
    """Raised when a path or allowlist request is unsafe or invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ResolvedCodebase:
    """A configured codebase with its root resolved once for containment checks."""

    name: str
    root: Path
    services: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = DEFAULT_EXCLUDES


@dataclass(frozen=True, slots=True)
class ResolvedCodePath:
    """A safe path resolved inside one allowlisted codebase."""

    codebase: ResolvedCodebase
    absolute_path: Path
    relative_path: str


def resolve_codebases(codebases: Sequence[CodebaseConfig]) -> list[ResolvedCodebase]:
    """Resolve configured allowlist roots with ``Path.resolve()``."""

    resolved: list[ResolvedCodebase] = []
    seen_names: set[str] = set()
    for index, codebase in enumerate(codebases, start=1):
        name = (codebase.name or f"codebase-{index}").strip()
        if name in seen_names:
            raise CodebaseAccessError("duplicate_codebase", f"Duplicate codebase name: {name}")
        seen_names.add(name)
        root = Path(codebase.path).expanduser().resolve()
        if not root.exists():
            raise CodebaseAccessError("missing_codebase", f"Codebase root does not exist: {name}")
        if not root.is_dir():
            raise CodebaseAccessError(
                "invalid_codebase",
                f"Codebase root is not a directory: {name}",
            )
        resolved.append(
            ResolvedCodebase(
                name=name,
                root=root,
                services=tuple(str(service) for service in codebase.services),
                include=tuple(str(item) for item in codebase.include),
                exclude=tuple(dict.fromkeys((*DEFAULT_EXCLUDES, *codebase.exclude))),
            )
        )
    return resolved


def filter_codebases(
    codebases: Sequence[ResolvedCodebase],
    *,
    name: str | None = None,
    service: str | None = None,
) -> list[ResolvedCodebase]:
    """Return allowlisted codebases matching optional name/service filters."""

    selected = list(codebases)
    if name:
        selected = [codebase for codebase in selected if codebase.name == name]
    if service:
        selected = [
            codebase
            for codebase in selected
            if service in codebase.services or service == codebase.name
        ]
    if name and not selected:
        raise CodebaseAccessError("unknown_codebase", f"Unknown codebase: {name}")
    if service and not selected:
        raise CodebaseAccessError(
            "unknown_service",
            f"No codebase configured for service: {service}",
        )
    return selected


def resolve_code_path(
    requested_path: str | Path,
    codebases: Sequence[ResolvedCodebase],
    *,
    codebase_name: str | None = None,
) -> ResolvedCodePath:
    """Resolve a requested path and prove it remains inside an allowlisted root."""

    if not codebases:
        raise CodebaseAccessError("no_codebases", "No codebases are configured")
    selected = filter_codebases(codebases, name=codebase_name)
    raw = Path(requested_path).expanduser()
    candidates: list[ResolvedCodePath] = []

    if raw.is_absolute():
        resolved_path = raw.resolve()
        for codebase in selected:
            if _is_within(codebase.root, resolved_path):
                candidates.append(_code_path(codebase, resolved_path))
    else:
        for codebase in selected:
            resolved_path = (codebase.root / raw).resolve()
            if _is_within(codebase.root, resolved_path):
                candidates.append(_code_path(codebase, resolved_path))

    if candidates:
        existing = [candidate for candidate in candidates if candidate.absolute_path.exists()]
        return existing[0] if existing else candidates[0]

    raise CodebaseAccessError(
        "path_outside_allowlist",
        "Requested path resolves outside the configured codebase allowlist",
    )


def iter_allowlisted_files(
    codebases: Sequence[ResolvedCodebase],
    *,
    max_file_bytes: int,
) -> Iterator[ResolvedCodePath]:
    """Yield text-file candidates inside allowlisted roots without following symlinks."""

    for codebase in codebases:
        for path in codebase.root.rglob("*"):
            if _has_ignored_part(path, codebase.root):
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if not _is_within(codebase.root, resolved):
                continue
            if not resolved.is_file():
                continue
            code_path = _code_path(codebase, resolved)
            if not path_is_included(code_path.relative_path, codebase):
                continue
            if is_large_file(resolved, max_file_bytes=max_file_bytes):
                continue
            if is_binary_file(resolved):
                continue
            yield code_path


def path_is_included(relative_path: str, codebase: ResolvedCodebase) -> bool:
    """Return True when include/exclude globs allow ``relative_path``."""

    rel = _normalize_relative(relative_path)
    if any(_match_glob(rel, pattern) for pattern in codebase.exclude):
        return False
    if not codebase.include:
        return True
    return any(_match_glob(rel, pattern) for pattern in codebase.include)


def is_large_file(path: Path, *, max_file_bytes: int) -> bool:
    """Return True when a file exceeds configured read/search limits."""

    try:
        return path.stat().st_size > max_file_bytes
    except OSError:
        return True


def is_binary_file(path: Path) -> bool:
    """Detect binary files by extension and a small byte sample."""

    if path.suffix.casefold() in BINARY_EXTENSIONS:
        return True
    try:
        chunk = path.read_bytes()[:4096]
    except OSError:
        return True
    if b"\0" in chunk:
        return True
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def display_path(path: ResolvedCodePath, *, show_absolute_paths: bool) -> str:
    """Render a safe path for model output."""

    if show_absolute_paths:
        return str(path.absolute_path)
    return f"{path.codebase.name}:{path.relative_path}"


def _code_path(codebase: ResolvedCodebase, path: Path) -> ResolvedCodePath:
    relative = path.relative_to(codebase.root).as_posix()
    return ResolvedCodePath(codebase=codebase, absolute_path=path, relative_path=relative)


def _is_within(root: Path, path: Path) -> bool:
    return path == root or root in path.parents


def _has_ignored_part(path: Path, root: Path) -> bool:
    try:
        relative_parts = path.relative_to(root).parts
    except ValueError:
        return True
    return any(part in DEFAULT_IGNORED_DIRS for part in relative_parts)


def _normalize_relative(relative_path: str) -> str:
    return str(relative_path).replace("\\", "/").lstrip("/")


def _match_glob(relative_path: str, pattern: str) -> bool:
    pattern = _normalize_relative(pattern)
    rel = _normalize_relative(relative_path)
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return rel == prefix or rel.startswith(prefix + "/")
    if pattern.endswith("/**/*"):
        prefix = pattern[:-5].rstrip("/")
        return rel.startswith(prefix + "/")
    if "/" not in pattern:
        return fnmatch.fnmatchcase(Path(rel).name, pattern) or any(
            fnmatch.fnmatchcase(part, pattern) for part in Path(rel).parts
        )
    return fnmatch.fnmatchcase(rel, pattern)


def codebase_names(codebases: Iterable[ResolvedCodebase]) -> list[str]:
    """Return deterministic codebase names for result metadata."""

    return [codebase.name for codebase in codebases]
