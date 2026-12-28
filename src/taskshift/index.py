"""A cheap first pass over every file, with the standard library's ``ast``.

Large projects have tens of thousands of Python files. Parsing all of them with
libcst and its metadata takes a lot of memory, and most of them have nothing to
do with Celery. This pass reads every file once, keeps only small facts
(import aliases, class bases, Celery apps, task names) and decides which files
need the full libcst analysis.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from taskshift._parse import run_with_large_stack
from taskshift.models import SourceFile

TASK_DECORATOR_TAILS = {"task", "shared_task"}
INTERESTING_RE = re.compile(r"django\.tasks|django_tasks|\bTASKS\b")


@dataclass
class Facts:
    aliases: dict[str, str] = field(default_factory=dict)
    class_bases: dict[str, set[str]] = field(default_factory=dict)
    apps: set[str] = field(default_factory=set)
    task_names: set[str] = field(default_factory=set)
    task_files: set[str] = field(default_factory=set)  # files with a task-like decorator
    task_qualnames: set[str] = field(default_factory=set)  # module.function of those tasks
    imports: dict[str, set[str]] = field(default_factory=dict)  # relpath -> imported targets
    celery_modules: set[str] = field(default_factory=set)  # modules that import celery


def _resolve_relative(source: SourceFile, module: str | None, level: int) -> str | None:
    if not level:
        return module
    parts = source.package.split(".") if source.package else []
    if level > 1:
        if level - 1 > len(parts):
            return None
        parts = parts[: len(parts) - (level - 1)]
    prefix = ".".join(parts)
    if module:
        return f"{prefix}.{module}" if prefix else module
    return prefix or None


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def index_file(source: SourceFile, facts: Facts) -> None:
    """Add one file's module-level facts. Raises on unparsable source."""
    tree = run_with_large_stack(lambda: ast.parse(source.text, filename=source.relpath))
    module = source.module
    local: dict[str, str] = {}  # local name -> qualified name, for resolving bases

    def qualify(expr: ast.expr) -> str | None:
        dotted = _dotted(expr)
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        base = local.get(head)
        if base is None:
            base = f"builtins.{head}" if head in ("object",) else f"{module}.{head}"
        return f"{base}.{rest}" if rest else base

    for stmt in tree.body:
        _index_statement(stmt, source, facts, local, qualify, module)
    imported: set[str] = set()
    for walked in ast.walk(tree):
        if isinstance(walked, ast.Import):
            imported.update(alias.name for alias in walked.names)
        elif isinstance(walked, ast.ImportFrom):
            base = _resolve_relative(source, walked.module, walked.level or 0)
            if base:
                imported.add(base)
                imported.update(f"{base}.{alias.name}" for alias in walked.names if alias.name != "*")
        elif isinstance(walked, ast.FunctionDef | ast.AsyncFunctionDef):
            for dec in walked.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                dotted = _dotted(target)
                if dotted and dotted.rsplit(".", 1)[-1] in TASK_DECORATOR_TAILS:
                    facts.task_names.add(walked.name)
                    facts.task_files.add(source.relpath)
                    break
    facts.imports[source.relpath] = imported
    if any(t == "celery" or t.startswith("celery.") for t in imported):
        facts.celery_modules.add(module)
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef) and any(
            (_dotted(d.func if isinstance(d, ast.Call) else d) or "").rsplit(".", 1)[-1] in TASK_DECORATOR_TAILS
            for d in stmt.decorator_list
        ):
            facts.task_qualnames.add(f"{module}.{stmt.name}")


def _index_statement(node, source, facts, local, qualify, module) -> None:  # type: ignore[no-untyped-def]
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname:
                local[alias.asname] = alias.name
                facts.aliases[f"{module}.{alias.asname}"] = alias.name
            else:
                head = alias.name.split(".")[0]
                local[head] = head
    elif isinstance(node, ast.ImportFrom):
        base = _resolve_relative(source, node.module, node.level or 0)
        if base is None:
            return
        for alias in node.names:
            if alias.name == "*":
                continue
            name = alias.asname or alias.name
            local[name] = f"{base}.{alias.name}"
            facts.aliases[f"{module}.{name}"] = f"{base}.{alias.name}"
    elif isinstance(node, ast.ClassDef):
        qname = f"{module}.{node.name}"
        local[node.name] = qname
        facts.class_bases[qname] = {q for q in (qualify(b) for b in node.bases) if q}
    elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        local[node.name] = f"{module}.{node.name}"
    elif isinstance(node, ast.Assign):
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            name = f"{module}.{target.id}"
            value = node.value
            if isinstance(value, ast.Call) and (q := qualify(value.func)) in (
                "celery.Celery",
                "celery.app.base.Celery",
            ):
                facts.apps.add(name)
            elif isinstance(value, ast.Name | ast.Attribute):
                q = qualify(value)
                if q and q != name:
                    facts.aliases[name] = q
            local[target.id] = name
    elif isinstance(node, ast.If | ast.Try):
        for child in [*node.body, *getattr(node, "orelse", []), *getattr(node, "finalbody", [])]:
            _index_statement(child, source, facts, local, qualify, module)
        for handler in getattr(node, "handlers", []):
            for child in handler.body:
                _index_statement(child, source, facts, local, qualify, module)


def resolve_alias(facts: Facts, name: str) -> str:
    seen: set[str] = set()
    while name in facts.aliases and name not in seen:
        seen.add(name)
        name = facts.aliases[name]
    return name


def task_modules(facts: Facts) -> set[str]:
    """Every module that defines a task."""
    return {qname.rpartition(".")[0] for qname in facts.task_qualnames}


def needs_full_analysis(
    source: SourceFile,
    facts: Facts,
    modules: set[str],
) -> bool:
    """Whether a file can hold anything the libcst analysis looks for."""
    text = source.text
    if source.is_settings or source.relpath in facts.task_files:
        return True
    if INTERESTING_RE.search(text) or "celery" in text.lower():
        return True
    if not facts.task_names:
        return False
    words = set(IDENTIFIER_RE.findall(text))
    if words.isdisjoint(facts.task_names):
        return False
    # name.delay(...), name.apply_async(...), or a mock target "x.name.delay".
    if not facts.task_names.isdisjoint(METHOD_CALL_RE.findall(text)):
        return True
    # A direct call or other use: only if the file imports the task or its module.
    imports = facts.imports.get(source.relpath)
    if imports is None:
        imports = imports_of(source)
    for target in imports:
        resolved = resolve_alias(facts, target)
        if resolved in facts.task_qualnames or target in modules or resolved in modules:
            return True
    return False


def imports_of(source: SourceFile) -> set[str]:
    """Imported targets of a file the index pass skipped."""
    try:
        tree = run_with_large_stack(lambda: ast.parse(source.text, filename=source.relpath))
    except (SyntaxError, RecursionError, MemoryError, ValueError):
        return set()
    return _imports(source, tree)


def _imports(source: SourceFile, tree: ast.Module) -> set[str]:
    imported: set[str] = set()
    for walked in ast.walk(tree):
        if isinstance(walked, ast.Import):
            imported.update(alias.name for alias in walked.names)
        elif isinstance(walked, ast.ImportFrom):
            base = _resolve_relative(source, walked.module, walked.level or 0)
            if base:
                imported.add(base)
                imported.update(f"{base}.{alias.name}" for alias in walked.names if alias.name != "*")
    return imported


def worth_indexing(source: SourceFile) -> bool:
    """Whether a file can add a fact the analysis needs.

    Facts are task names (a decorator ending in "task"), Celery apps, model
    classes and re-exports from package __init__ files. Anything else is
    skipped, which keeps the first pass fast on very large projects.
    """
    if source.relpath.endswith("__init__.py"):
        return True
    text = source.text
    return "task" in text or "celery" in text.lower() or "Model" in text or "models" in text


IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
METHOD_CALL_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*(?:delay|apply_async|s|si|signature|map|starmap|chunks|apply|enqueue|aenqueue|using)\b"
)
