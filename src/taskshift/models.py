"""Data types shared by the analyser, the rules, the fixer and the outputs."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst


class Severity(str, enum.Enum):
    """How much a finding stands in the way of the migration.

    ``blocker``: the task cannot move without a design change.
    ``warning``: the task can move, but a person must check or change something.
    ``info``: a mechanical change, usually one ``taskshift fix`` makes.
    """

    BLOCKER = "blocker"
    WARNING = "warning"
    INFO = "info"

    @property
    def rank(self) -> int:
        return {"info": 0, "warning": 1, "blocker": 2}[self.value]

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class Span:
    """A 1-based line, 1-based column source range."""

    line: int
    column: int
    end_line: int
    end_column: int


@dataclass
class Finding:
    code: str
    severity: Severity
    message: str
    path: str  # relative to the project root, with forward slashes
    span: Span
    task: str | None = None  # qualified name of the task the finding belongs to
    fixable: bool = False
    suggestion: str | None = None

    def sort_key(self) -> tuple[str, int, int, str]:
        return (self.path, self.span.line, self.span.column, self.code)


@dataclass
class Param:
    name: str
    annotation: cst.BaseExpression | None
    kind: str  # "positional", "vararg", "kwonly", "varkw"


@dataclass
class TaskDef:
    """A function registered as a Celery task (or already a django.tasks task)."""

    qualname: str  # module.function
    name: str
    module: str
    path: str
    span: Span
    func: cst.FunctionDef
    decorator: cst.Decorator
    decorator_kind: str  # "shared_task", "app_task", "celery_task", "django_task"
    options: dict[str, cst.BaseExpression] = field(default_factory=dict)
    params: list[Param] = field(default_factory=list)
    is_async: bool = False
    module_level: bool = True
    bound: bool = False
    # Attributes read off ``self`` in a bound task, e.g. {"request.id", "retry"}.
    self_uses: set[str] = field(default_factory=set)
    # ``self`` used in any way other than ``self.<attr>`` (passed along, stored...).
    self_escapes: bool = False

    @property
    def migrated(self) -> bool:
        return self.decorator_kind == "django_task"


@dataclass
class CallSite:
    """``task.delay(...)``, ``task.apply_async(...)``, ``task.s(...)`` and friends."""

    task: str  # qualified name of the task
    method: str  # delay, apply_async, s, si, signature, map, starmap, chunks, apply, direct
    path: str
    span: Span
    call: cst.Call
    in_on_commit: bool = False


@dataclass
class SourceFile:
    path: Path
    relpath: str
    module: str
    package: str
    text: str
    tree: cst.Module | None = None
    error: str | None = None
    # Set from the file's text: whether it looks like a Django settings module.
    settings_content: bool | None = None

    @property
    def is_test(self) -> bool:
        parts = self.relpath.lower().split("/")
        name = parts[-1]
        return (
            any(p in ("tests", "test", "testing") for p in parts[:-1])
            or name.startswith("test_")
            or name.endswith("_test.py")
            or name in ("conftest.py", "tests.py")
        )

    @property
    def is_test_settings(self) -> bool:
        """A settings module used only by tests: test_settings.py, settings/test.py..."""
        parts = self.relpath.lower().split("/")
        return self.is_test or "test" in parts[-1] or any(p in ("test", "tests", "testing") for p in parts[:-1])

    @property
    def named_like_settings(self) -> bool:
        parts = self.relpath.lower().split("/")
        name = parts[-1]
        return (
            name in ("settings.py", "settings_test.py", "test_settings.py")
            or (len(parts) >= 2 and parts[-2] == "settings")
            or name.endswith("_settings.py")
        )

    @property
    def is_settings(self) -> bool:
        """Named like a settings module and, once read, assigning settings."""
        return self.named_like_settings and self.settings_content is not False
