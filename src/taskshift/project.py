"""Find, read and parse the Python files of a project.

Nothing is imported: files are read as text and parsed with libcst, so the
project's dependencies, settings, database and broker are never needed.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import libcst as cst
from libcst.metadata import (
    MetadataWrapper,
    PositionProvider,
    QualifiedNameSource,
    ScopeProvider,
)

from taskshift._parse import run_with_large_stack
from taskshift.index import (
    Facts,
    index_file,
    needs_full_analysis,
    task_modules,
    worth_indexing,
)
from taskshift.models import SourceFile, Span

DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        ".env",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        ".tox",
        ".nox",
        "site-packages",
        "migrations",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".eggs",
    }
)

PROVIDERS = (PositionProvider, ScopeProvider)

# A Django settings module assigns at least one of these at module level.
SETTINGS_RE = re.compile(
    r"^(?:INSTALLED_APPS|DATABASES|MIDDLEWARE|SECRET_KEY|ROOT_URLCONF|TASKS|CELERY_\w+|BROKER_URL)\s*[+:]?=",
    re.MULTILINE,
)


@dataclass
class ParsedFile:
    """A parsed file and its resolved libcst metadata."""

    source: SourceFile
    wrapper: MetadataWrapper
    metadata: Mapping[Any, Mapping[cst.CSTNode, Any]]
    _qname_cache: dict[int, set[str]] = field(default_factory=dict, repr=False)

    @property
    def tree(self) -> cst.Module:
        return self.wrapper.module

    def span(self, node: cst.CSTNode) -> Span:
        pos = self.metadata[PositionProvider][node]
        return Span(pos.start.line, pos.start.column + 1, pos.end.line, pos.end.column + 1)

    def qualified_names(self, node: cst.CSTNode) -> set[str]:
        """Fully qualified names ``node`` may refer to, e.g. ``celery.shared_task``.

        Worked out from the scope analysis on demand. libcst's own
        FullyQualifiedNameProvider computes this for every node up front and
        costs several times the memory of the parse itself.
        """
        key = id(node)
        cached = self._qname_cache.get(key)
        if cached is not None:
            return cached
        scope = self.metadata[ScopeProvider].get(node)
        out: set[str] = set()
        if scope is not None:
            try:
                names = scope.get_qualified_names_for(node)
            except Exception:  # libcst cannot answer for some node shapes
                names = set()
            for q in names:
                full = self._absolute(q.name, q.source)
                if full:
                    out.add(full)
        self._qname_cache[key] = out
        return out

    def _absolute(self, name: str, source: QualifiedNameSource) -> str | None:
        if source is QualifiedNameSource.LOCAL:
            return f"{self.source.module}.{name}" if self.source.module else name
        if source is QualifiedNameSource.IMPORT and name.startswith("."):
            dots = len(name) - len(name.lstrip("."))
            rest = name[dots:]
            parts = self.source.package.split(".") if self.source.package else []
            if dots - 1 > len(parts):
                return None
            if dots > 1:
                parts = parts[: len(parts) - (dots - 1)]
            prefix = ".".join(parts)
            return f"{prefix}.{rest}" if prefix and rest else (prefix or rest or None)
        return name

    def code(self, node: cst.CSTNode) -> str:
        return self.tree.code_for_node(node)


@dataclass
class Project:
    root: Path
    files: list[ParsedFile] = field(default_factory=list)
    errors: list[SourceFile] = field(default_factory=list)
    facts: Facts = field(default_factory=Facts)
    pending: list[SourceFile] = field(default_factory=list)  # selected, not parsed yet

    def by_relpath(self, relpath: str) -> ParsedFile | None:
        for f in self.files:
            if f.source.relpath == relpath:
                return f
        return None


def module_and_package(root: Path, path: Path) -> tuple[str, str]:
    """Work out a file's dotted module name from the packages that contain it.

    The first directory above the file without an ``__init__.py`` is treated as
    a source root, which is how Django projects are usually put on ``sys.path``.
    """
    parts: list[str] = []
    if path.name == "__init__.py":
        directory = path.parent
    else:
        parts.append(path.stem)
        directory = path.parent
    root = root.resolve()
    while (directory / "__init__.py").is_file():
        parts.append(directory.name)
        if directory == root or directory.parent == directory:
            break
        directory = directory.parent
    if not parts:  # a top-level __init__.py with no package above it
        parts.append(path.parent.name)
    parts.reverse()
    module = ".".join(parts)
    package = module if path.name == "__init__.py" else ".".join(parts[:-1])
    return module, package


def _excluded(relpath: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        pat = pattern.strip().rstrip("/")
        if not pat:
            continue
        if fnmatch.fnmatch(relpath, pat) or fnmatch.fnmatch(relpath, pat + "/*"):
            return True
        if relpath.startswith(pat + "/") or relpath == pat:
            return True
    return False


def iter_python_files(root: Path, paths: Iterable[Path], exclude: Iterable[str] = ()) -> Iterator[tuple[Path, str]]:
    """Yield ``(absolute path, relative path)`` for every Python file to scan."""
    exclude = list(exclude)
    root = root.resolve()
    seen: set[Path] = set()
    for start in paths:
        start = start.resolve()
        if start.is_file():
            candidates: Iterable[Path] = [start] if start.suffix == ".py" else []
        else:
            candidates = _walk(start)
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                rel = path.as_posix()
            if _excluded(rel, exclude):
                continue
            yield path, rel


def _walk(directory: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_EXCLUDED_DIRS and not d.endswith(".egg-info"))
        for name in sorted(filenames):
            if name.endswith(".py"):
                yield Path(dirpath) / name


def read_text(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def parse_file(source: SourceFile) -> ParsedFile:
    """Parse one file and resolve its metadata on a large-stack thread."""

    def work() -> ParsedFile:
        tree = cst.parse_module(source.text)
        wrapper = MetadataWrapper(tree, unsafe_skip_copy=True)
        metadata = wrapper.resolve_many(PROVIDERS)
        return ParsedFile(source=source, wrapper=wrapper, metadata=metadata)

    return run_with_large_stack(work)


def load_project(root: Path, paths: Iterable[Path] | None = None, exclude: Iterable[str] = ()) -> Project:
    """Index every file cheaply, then fully parse the ones that matter."""
    root = root.resolve()
    project = Project(root=root)
    facts = Facts()
    candidates: list[SourceFile] = []
    for path, rel in iter_python_files(root, list(paths or [root]), exclude):
        module, package = module_and_package(root, path)
        try:
            text = read_text(path)
        except OSError as exc:
            project.errors.append(SourceFile(path, rel, module, package, "", error=f"cannot read: {exc}"))
            continue
        source = SourceFile(path=path, relpath=rel, module=module, package=package, text=text)
        if source.named_like_settings:
            source.settings_content = bool(SETTINGS_RE.search(text))
        if not (source.is_settings or worth_indexing(source)):
            source.text = ""
            candidates.append(source)
            continue
        try:
            index_file(source, facts)
        except (SyntaxError, RecursionError, MemoryError, ValueError) as exc:
            source.error = _short_error(exc)
            project.errors.append(source)
            continue
        source.text = ""  # read again below only if the file is selected
        candidates.append(source)
    project.facts = facts
    modules = task_modules(facts)
    for source in candidates:
        try:
            source.text = read_text(source.path)
        except OSError as exc:
            source.error = f"cannot read: {exc}"
            project.errors.append(source)
            continue
        if needs_full_analysis(source, facts, modules):
            project.pending.append(source)
        else:
            source.text = ""
    # Files that define tasks first: every task must be known before call
    # sites in other files are matched.
    project.pending.sort(key=lambda s: (s.relpath not in facts.task_files, s.relpath))
    return project


def parse_pending(project: Project, source: SourceFile) -> ParsedFile | None:
    """Fully parse one selected file; record and skip it if that fails."""
    try:
        parsed = parse_file(source)
    except (cst.ParserSyntaxError, SyntaxError, RecursionError, MemoryError, ValueError) as exc:
        source.error = _short_error(exc)
        project.errors.append(source)
        return None
    source.tree = parsed.tree
    return parsed


def _short_error(exc: BaseException) -> str:
    if isinstance(exc, cst.ParserSyntaxError):
        return f"syntax error at line {exc.raw_line}, column {exc.raw_column}: {exc.message}"
    if isinstance(exc, RecursionError):
        return "file is nested too deeply to parse"
    first = str(exc).strip().splitlines()
    return f"{type(exc).__name__}: {first[0] if first else ''}".rstrip(": ")
