"""Rewrite tasks that can move to django.tasks without a person.

A task is rewritten only together with every place that uses it: its
decorator, its ``.delay()`` / ``.apply_async()`` / direct calls, and the
imports. If any of those needs a person, nothing about that task changes, so
the code never ends up half Celery, half django.tasks.
"""

from __future__ import annotations

import difflib
import functools
import keyword
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor
from libcst.metadata import Assignment, GlobalScope, MetadataWrapper, ScopeProvider

from taskshift._parse import run_with_large_stack
from taskshift.analyze import DROPPABLE_OPTIONS, Analysis, SettingUse
from taskshift.models import CallSite, Finding, Severity, TaskDef
from taskshift.project import ParsedFile
from taskshift.rules import main_settings_file
from taskshift.targets import Target

IMMEDIATE = "django.tasks.backends.immediate.ImmediateBackend"


@dataclass
class FileChange:
    path: Path
    relpath: str
    before: str
    after: str

    def diff(self) -> str:
        return "".join(
            difflib.unified_diff(
                self.before.splitlines(keepends=True),
                self.after.splitlines(keepends=True),
                fromfile=f"a/{self.relpath}",
                tofile=f"b/{self.relpath}",
            )
        )


@dataclass
class FixResult:
    changes: list[FileChange] = field(default_factory=list)
    migrated: list[str] = field(default_factory=list)
    skipped: dict[str, list[str]] = field(default_factory=dict)  # task -> reasons
    errors: list[str] = field(default_factory=list)


def migratable_tasks(
    analysis: Analysis, findings: list[Finding], writable: set[str] | None = None
) -> tuple[set[str], dict[str, list[str]]]:
    """Which Celery tasks can be rewritten, and why the others cannot."""
    reasons: dict[str, list[str]] = defaultdict(list)
    for f in findings:
        if f.task is None:
            continue
        if f.severity is Severity.BLOCKER or (f.severity is Severity.WARNING and not f.fixable):
            reasons[f.task].append(f"{f.code} at {f.path}:{f.span.line}")
    ok: set[str] = set()
    for name, task in analysis.tasks.items():
        if task.migrated:
            continue
        if writable is not None:
            paths = {task.path} | {c.path for c in analysis.calls if c.task == name}
            outside = sorted(p for p in paths if p not in writable)
            if outside:
                reasons[name].append(f"used in files outside the paths being fixed: {', '.join(outside)}")
        if name not in reasons:
            ok.add(name)
    return ok, {k: v for k, v in reasons.items() if k in analysis.tasks and not analysis.tasks[k].migrated}


def _global_bindings(pf: ParsedFile) -> dict[str, set[str]]:
    """Names bound at module level and the qualified names they stand for."""
    scope = pf.metadata[ScopeProvider].get(pf.tree)
    if not isinstance(scope, GlobalScope):
        return {}
    out: dict[str, set[str]] = {}
    for assignment in scope.assignments:
        names = {q.name for q in scope.get_qualified_names_for(assignment.name)}
        out.setdefault(assignment.name, set()).update(names)
    return out


class _Names:
    """Choose local names for imports without clobbering existing bindings."""

    def __init__(self, pf: ParsedFile, context: CodemodContext) -> None:
        self.bindings = _global_bindings(pf)
        self.context = context
        self.chosen: dict[tuple[str, str], str] = {}

    def get(self, module: str, obj: str, fallback: str) -> str:
        key = (module, obj)
        if key in self.chosen:
            return self.chosen[key]
        full = f"{module}.{obj}"
        bound = self.bindings.get(obj)
        if bound is not None and full in bound:
            name = obj  # already imported
        elif bound is None:
            name = obj
            AddImportsVisitor.add_needed_import(self.context, module, obj)
        else:
            name = fallback
            AddImportsVisitor.add_needed_import(self.context, module, obj, asname=fallback)
        self.chosen[key] = name
        return name


def _arg(value: cst.BaseExpression, keyword_name: str | None = None, star: str = "") -> cst.Arg:
    if keyword_name is not None:
        return cst.Arg(
            value=value,
            keyword=cst.Name(keyword_name),
            equal=cst.AssignEqual(cst.SimpleWhitespace(""), cst.SimpleWhitespace("")),
        )
    return cst.Arg(value=value, star=star)  # type: ignore[arg-type]


def _with_commas(args: list[cst.Arg]) -> list[cst.Arg]:
    out = []
    for i, a in enumerate(args):
        if i < len(args) - 1:
            a = a.with_changes(comma=cst.Comma(whitespace_after=cst.SimpleWhitespace(" ")))
        else:
            a = a.with_changes(comma=cst.MaybeSentinel.DEFAULT)
        out.append(a)
    return out


class _FileTransformer(cst.CSTTransformer):
    def __init__(
        self,
        pf: ParsedFile,
        tasks: dict[int, TaskDef],
        calls: dict[int, CallSite],
        names: _Names,
        eager: dict[int, SettingUse],
        queues: set[str] | None = None,
    ) -> None:
        super().__init__()
        self.queues = queues or set()
        self.pf = pf
        self.tasks_by_func = tasks
        self.calls = calls
        self.names = names
        self.eager = eager
        self.removals: list[tuple[str, str | None]] = []
        self.bound_funcs: dict[int, str] = {}  # id(func) -> old self name
        self.self_stack: list[str | None] = []

    # -- task definitions -----------------------------------------------------

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        task = self.tasks_by_func.get(id(node))
        if task is not None:
            self.self_stack.append(task.params[0].name if task.bound and task.params else None)
            return
        inherited = self.self_stack[-1] if self.self_stack else None
        if inherited is not None and any(p.name.value == inherited for p in node.params.params):
            inherited = None
        self.self_stack.append(inherited)

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        self.self_stack.pop()
        task = self.tasks_by_func.get(id(original_node))
        if task is None:
            return updated_node
        decorators = []
        for original_dec, dec in zip(original_node.decorators, updated_node.decorators, strict=True):
            if original_dec is task.decorator:
                decorators.append(self._new_decorator(task, dec))
            else:
                decorators.append(dec)
        updated_node = updated_node.with_changes(decorators=decorators)
        if task.bound and task.params:
            params = updated_node.params
            first_list = "posonly_params" if params.posonly_params else "params"
            seq = list(getattr(params, first_list))
            if seq:
                seq[0] = seq[0].with_changes(name=cst.Name("context"), annotation=None)
                updated_node = updated_node.with_changes(params=params.with_changes(**{first_list: seq}))
        return updated_node

    def _new_decorator(self, task: TaskDef, dec: cst.Decorator) -> cst.Decorator:
        task_name = self.names.get("django.tasks", "task", "django_task")
        args: list[cst.Arg] = []
        for key, value in task.options.items():
            if key == "queue":
                args.append(_arg(value, "queue_name"))
        if task.bound:
            args.append(_arg(cst.Name("True"), "takes_context"))
        expr: cst.BaseExpression = cst.Name(task_name)
        if args:
            expr = cst.Call(func=cst.Name(task_name), args=_with_commas(args))
        self._schedule_removal(task.decorator)
        return dec.with_changes(decorator=expr)

    def _schedule_removal(self, dec: cst.Decorator) -> None:
        expr = dec.decorator
        target = expr.func if isinstance(expr, cst.Call) else expr
        base = target.value if isinstance(target, cst.Attribute) else target
        for qname in self.pf.qualified_names(base):
            module, _, obj = qname.rpartition(".")
            if module:
                self.removals.append((module, obj))
            else:
                self.removals.append((obj, None))

    def leave_Attribute(self, original_node: cst.Attribute, updated_node: cst.Attribute) -> cst.BaseExpression:
        if not self.self_stack or self.self_stack[-1] is None:
            return updated_node
        self_name = self.self_stack[-1]
        code = self.pf.code(original_node)
        if code == f"{self_name}.request.id":
            return cst.parse_expression("context.task_result.id")
        if code == f"{self_name}.request.retries":
            return cst.parse_expression("(context.attempt - 1)")
        return updated_node

    # -- call sites -------------------------------------------------------------

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.BaseExpression:
        site = self.calls.get(id(original_node))
        if site is None:
            return self._eager_call(original_node, updated_node)
        func = updated_node.func
        if site.method == "delay" and isinstance(func, cst.Attribute):
            return updated_node.with_changes(func=func.with_changes(attr=cst.Name("enqueue")))
        if site.method == "direct":
            return updated_node.with_changes(func=cst.Attribute(value=func, attr=cst.Name("call")))
        if site.method == "apply_async" and isinstance(func, cst.Attribute):
            return self._apply_async(func.value, updated_node)
        return updated_node

    def _apply_async(self, owner: cst.BaseExpression, call: cst.Call) -> cst.BaseExpression:
        positional = [a for a in call.args if a.keyword is None]
        keywords = {a.keyword.value: a.value for a in call.args if a.keyword is not None}
        args_expr = keywords.get("args", positional[0].value if positional else None)
        kwargs_expr = keywords.get("kwargs", positional[1].value if len(positional) > 1 else None)
        enqueue_args: list[cst.Arg] = []
        if isinstance(args_expr, cst.Tuple | cst.List):
            for el in args_expr.elements:
                if isinstance(el, cst.StarredElement):
                    enqueue_args.append(_arg(el.value, star="*"))
                else:
                    enqueue_args.append(_arg(el.value))
        elif args_expr is not None and not (isinstance(args_expr, cst.Name) and args_expr.value == "None"):
            enqueue_args.append(_arg(args_expr, star="*"))
        if isinstance(kwargs_expr, cst.Dict) and all(
            isinstance(el, cst.StarredDictElement)
            or (
                isinstance(el, cst.DictElement)
                and isinstance(el.key, cst.SimpleString)
                and isinstance(el.key.evaluated_value, str)
                and el.key.evaluated_value.isidentifier()
                and not keyword.iskeyword(el.key.evaluated_value)
            )
            for el in kwargs_expr.elements
        ):
            for item in kwargs_expr.elements:
                if isinstance(item, cst.StarredDictElement):
                    enqueue_args.append(_arg(item.value, star="**"))
                elif isinstance(item, cst.DictElement) and isinstance(item.key, cst.SimpleString):
                    enqueue_args.append(_arg(item.value, str(item.key.evaluated_value)))
        elif kwargs_expr is not None and not (isinstance(kwargs_expr, cst.Name) and kwargs_expr.value == "None"):
            enqueue_args.append(_arg(kwargs_expr, star="**"))

        using: list[cst.Arg] = []
        if "queue" in keywords:
            using.append(_arg(keywords["queue"], "queue_name"))
        if "eta" in keywords:
            using.append(_arg(keywords["eta"], "run_after"))
        elif "countdown" in keywords:
            tz = self.names.get("django.utils", "timezone", "dj_timezone")
            td = self.names.get("datetime", "timedelta", "dt_timedelta")
            countdown = keywords["countdown"]
            run_after = cst.BinaryOperation(
                left=cst.parse_expression(f"{tz}.now()"),
                operator=cst.Add(),
                right=cst.Call(func=cst.Name(td), args=[_arg(countdown, "seconds")]),
            )
            using.append(_arg(run_after, "run_after"))
        base: cst.BaseExpression = owner
        if using:
            base = cst.Call(func=cst.Attribute(value=owner, attr=cst.Name("using")), args=_with_commas(using))
        return cst.Call(func=cst.Attribute(value=base, attr=cst.Name("enqueue")), args=_with_commas(enqueue_args))

    # -- eager mode in tests ------------------------------------------------------

    # Celery tasks may still be left in the project, so the eager setting is
    # kept and a TASKS setting for django.tasks is added beside it.

    def _eager_call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        if not any(id(a) in self.eager for a in original_node.args):
            return updated_node
        if any(a.keyword is not None and a.keyword.value == "TASKS" for a in updated_node.args):
            return updated_node
        args = list(updated_node.args)
        last = args[-1]
        trailing = last.comma
        args[-1] = last.with_changes(comma=cst.Comma(whitespace_after=cst.SimpleWhitespace(" ")))
        args.append(_arg(cst.parse_expression(_immediate_setting(self.queues)), "TASKS").with_changes(comma=trailing))
        return updated_node.with_changes(args=args)

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine | cst.FlattenSentinel[cst.BaseStatement]:
        if not any(id(small) in self.eager for small in original_node.body):
            return updated_node
        tasks_line = cst.parse_statement(f"TASKS = {_immediate_setting(self.queues)}\n")
        return cst.FlattenSentinel([updated_node, tasks_line])


def _separator(items: Sequence[cst.CSTNode], first_ws: cst.BaseParenthesizableWhitespace) -> cst.Comma:
    """The comma to put between an existing last item and a new one.

    Copies the layout already used between items; for a single item, uses the
    whitespace after the opening bracket, so a one-item-per-line literal stays
    one item per line.
    """
    if len(items) >= 2:
        comma = getattr(items[-2], "comma", None)
        if isinstance(comma, cst.Comma):
            return comma
    if isinstance(first_ws, cst.ParenthesizedWhitespace):
        return cst.Comma(whitespace_after=first_ws)
    return cst.Comma(whitespace_after=cst.SimpleWhitespace(" "))


def _queue_list(queues: set[str]) -> list[str]:
    return ["default", *sorted(q for q in queues if q != "default")]


def _tasks_block(target: Target, queues: set[str]) -> str:
    lines = [
        "",
        "# django.tasks backend (added by taskshift).",
        "TASKS = {",
        '    "default": {',
        f'        "BACKEND": "{target.backend_path}",',
    ]
    if queues - {"default"}:
        names = ", ".join(f'"{q}"' for q in _queue_list(queues))
        lines.append(f'        "QUEUES": [{names}],')
    lines += ["    },", "}", ""]
    return "\n".join(lines)


def _immediate_setting(queues: set[str]) -> str:
    if queues - {"default"}:
        names = ", ".join(f'"{q}"' for q in _queue_list(queues))
        return f'{{"default": {{"BACKEND": "{IMMEDIATE}", "QUEUES": [{names}]}}}}'
    return f'{{"default": {{"BACKEND": "{IMMEDIATE}"}}}}'


def ensure_queues(tree: cst.Module, queues: set[str]) -> cst.Module:
    """Make TASKS["default"]["QUEUES"] list every queue the moved tasks use.

    django.tasks only accepts queue names listed in the backend's QUEUES
    (["default"] when unset), and checks it when the task is defined.
    """
    wanted = _queue_list(queues)

    class T(cst.CSTTransformer):
        def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
            if not any(isinstance(t.target, cst.Name) and t.target.value == "TASKS" for t in updated_node.targets):
                return updated_node
            value = updated_node.value
            if not isinstance(value, cst.Dict):
                return updated_node
            elements = list(value.elements)
            for i, el in enumerate(elements):
                if not (
                    isinstance(el, cst.DictElement)
                    and isinstance(el.key, cst.SimpleString)
                    and el.key.evaluated_value == "default"
                    and isinstance(el.value, cst.Dict)
                ):
                    continue
                inner = list(el.value.elements)
                for j, item in enumerate(inner):
                    if (
                        isinstance(item, cst.DictElement)
                        and isinstance(item.key, cst.SimpleString)
                        and item.key.evaluated_value == "QUEUES"
                        and isinstance(item.value, cst.List | cst.Tuple)
                    ):
                        have = [
                            v
                            for e in item.value.elements
                            if isinstance(e.value, cst.SimpleString) and isinstance(v := e.value.evaluated_value, str)
                        ]
                        missing = [q for q in wanted if q not in have]
                        if missing:
                            names = ", ".join(f'"{q}"' for q in [*have, *missing])
                            inner[j] = item.with_changes(value=cst.parse_expression(f"[{names}]"))
                        break
                else:
                    names = ", ".join(f'"{q}"' for q in wanted)
                    new_item = cst.DictElement(
                        key=cst.SimpleString('"QUEUES"'), value=cst.parse_expression(f"[{names}]")
                    )
                    if inner:
                        last = inner[-1]
                        new_item = new_item.with_changes(comma=last.comma)
                        inner[-1] = last.with_changes(comma=_separator(inner, el.value.lbrace.whitespace_after))
                    inner.append(new_item)
                elements[i] = el.with_changes(value=el.value.with_changes(elements=inner))
            return updated_node.with_changes(value=value.with_changes(elements=elements))

    return tree.visit(T())


def _add_installed_app(tree: cst.Module, app: str) -> tuple[cst.Module, bool]:
    """Append ``app`` to a literal INSTALLED_APPS list or tuple, if there is one."""
    done = False

    class T(cst.CSTTransformer):
        def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
            nonlocal done
            if done:
                return updated_node
            if not any(
                isinstance(t.target, cst.Name) and t.target.value == "INSTALLED_APPS" for t in updated_node.targets
            ):
                return updated_node
            value = updated_node.value
            if not isinstance(value, cst.List | cst.Tuple) or not value.elements:
                return updated_node
            for el in value.elements:
                if isinstance(el.value, cst.SimpleString) and el.value.evaluated_value == app:
                    done = True
                    return updated_node
            elements = list(value.elements)
            last = elements[-1]
            opening = value.lbracket if isinstance(value, cst.List) else value.lpar[0] if value.lpar else None
            first_ws = opening.whitespace_after if opening is not None else cst.SimpleWhitespace("")
            trailing = last.comma
            elements[-1] = last.with_changes(comma=_separator(elements, first_ws))
            elements.append(cst.Element(value=cst.SimpleString(f'"{app}"'), comma=trailing))
            done = True
            return updated_node.with_changes(value=value.with_changes(elements=elements))

    return tree.visit(T()), done


def fix(
    analysis: Analysis,
    findings: list[Finding],
    target: Target,
    writable: set[str] | None = None,
) -> FixResult:
    """Work out and apply (in memory) every safe rewrite. Nothing is written."""
    result = FixResult()
    ok, reasons = migratable_tasks(analysis, findings, writable)
    result.skipped = reasons
    result.migrated = sorted(ok)

    tasks_by_file: dict[int, dict[int, TaskDef]] = defaultdict(dict)
    calls_by_file: dict[int, dict[int, CallSite]] = defaultdict(dict)
    for name in ok:
        task = analysis.tasks[name]
        tasks_by_file[id(analysis.task_files[name])][id(task.func)] = task
    for site in analysis.calls:
        if site.task in ok:
            calls_by_file[id(analysis.file_for_call(site))][id(site.call)] = site

    eager_by_file: dict[int, dict[int, SettingUse]] = defaultdict(dict)  # filled only if a task moves
    eager_fixable = {(f.path, f.span.line, f.span.column) for f in findings if f.code == "TS501" and f.fixable}
    for use in analysis.settings if ok else ():
        span = use.pf.span(use.node)
        if (use.pf.source.relpath, span.line, span.column) in eager_fixable and (
            writable is None or use.pf.source.relpath in writable
        ):
            eager_by_file[id(use.pf)][id(use.node)] = use

    queues: set[str] = set()
    for name in ok:
        value = analysis.tasks[name].options.get("queue")
        if isinstance(value, cst.SimpleString) and isinstance(value.evaluated_value, str):
            queues.add(value.evaluated_value)
    for site in analysis.calls:
        if site.task in ok and site.method == "apply_async":
            for arg in site.call.args:
                if (
                    arg.keyword is not None
                    and arg.keyword.value == "queue"
                    and isinstance(arg.value, cst.SimpleString)
                    and isinstance(arg.value.evaluated_value, str)
                ):
                    queues.add(arg.value.evaluated_value)
    queue_files: set[int] = set()
    if queues - {"default"}:
        for use in analysis.tasks_settings:
            if isinstance(use.value, cst.Dict) and (writable is None or use.pf.source.relpath in writable):
                queue_files.add(id(use.pf))

    settings_pf: ParsedFile | None = None
    if any(f.code == "TS401" and f.fixable for f in findings) and ok:
        settings_pf = main_settings_file(analysis)
        if settings_pf is not None and writable is not None and settings_pf.source.relpath not in writable:
            settings_pf = None
    has_tasks_setting = any(not u.pf.source.is_test_settings for u in analysis.tasks_settings)
    if ok and not has_tasks_setting and settings_pf is None:
        # Without TASKS, django.tasks runs every task inline in the request.
        # Moving tasks there would quietly change production behaviour.
        for name in sorted(ok):
            result.skipped.setdefault(name, []).append(
                "no TASKS setting and taskshift cannot add one (no writable settings module found)"
            )
        ok = set()
        result.migrated = []
        tasks_by_file.clear()
        calls_by_file.clear()
        eager_by_file.clear()

    for pf in analysis.project.files:
        key = id(pf)
        tasks = tasks_by_file.get(key, {})
        calls = calls_by_file.get(key, {})
        eager = eager_by_file.get(key, {})
        edit_queues = key in queue_files
        if not tasks and not calls and not eager and pf is not settings_pf and not edit_queues:
            continue
        try:
            after = run_with_large_stack(
                functools.partial(_fix_file, pf, tasks, calls, eager, target, pf is settings_pf, queues, edit_queues)
            )
        except Exception as exc:  # a fixer bug must not write a broken file
            result.errors.append(f"{pf.source.relpath}: could not rewrite ({type(exc).__name__}: {exc})")
            continue
        if after != pf.source.text:
            result.changes.append(FileChange(pf.source.path, pf.source.relpath, pf.source.text, after))
    return result


def _fix_file(
    pf: ParsedFile,
    tasks: dict[int, TaskDef],
    calls: dict[int, CallSite],
    eager: dict[int, SettingUse],
    target: Target,
    add_tasks_setting: bool,
    queues: set[str] | None = None,
    edit_queues: bool = False,
) -> str:
    queues = queues or set()
    context = CodemodContext(full_module_name=pf.source.module, full_package_name=pf.source.package)
    names = _Names(pf, context)
    transformer = _FileTransformer(pf, tasks, calls, names, eager, queues)
    tree = pf.wrapper.visit(transformer)
    if transformer.removals:
        tree = remove_unused_imports(tree, transformer.removals, pf.source.package)
    tree = AddImportsVisitor(context).transform_module(tree)
    if edit_queues:
        tree = ensure_queues(tree, queues)
    code = tree.code
    if add_tasks_setting:
        if target.installed_app:
            tree2, added = _add_installed_app(cst.parse_module(code), target.installed_app)
            code = tree2.code
            if not added:
                code = code.rstrip("\n") + f'\n\n# Add "{target.installed_app}" to INSTALLED_APPS for this backend.\n'
        code = code.rstrip("\n") + "\n" + _tasks_block(target, queues)
    # The result must still parse; if it does not, keep the file as it was.
    cst.parse_module(code)
    return code


def _import_module(node: cst.ImportFrom, package: str) -> str | None:
    base = ""
    if node.module is not None:
        base = cst.Module([]).code_for_node(node.module)
    dots = len(node.relative)
    if not dots:
        return base
    parts = package.split(".") if package else []
    if dots > 1:
        parts = parts[: len(parts) - (dots - 1)]
    prefix = ".".join(parts)
    if base:
        return f"{prefix}.{base}" if prefix else base
    return prefix or None


def remove_unused_imports(tree: cst.Module, removals: list[tuple[str, str | None]], package: str) -> cst.Module:
    """Drop the Celery imports the rewrite left unused, keeping comments.

    libcst's RemoveImportsVisitor drops the comment lines above a removed
    import (often a "# Third party imports" header). Here a removed
    statement hands its leading lines to the statement after it.
    """
    wanted = {(module, obj) for module, obj in removals}
    wrapper = MetadataWrapper(tree, unsafe_skip_copy=True)
    scope = wrapper.resolve(ScopeProvider).get(wrapper.module)
    if not isinstance(scope, GlobalScope):
        return tree

    def unused(local: str) -> bool:
        assignments = [
            a for a in scope[local] if isinstance(a, Assignment) and isinstance(a.node, cst.Import | cst.ImportFrom)
        ]
        return bool(assignments) and all(not a.references for a in scope[local])

    new_body: list[cst.CSTNode] = []
    carry: Sequence[cst.EmptyLine] = ()
    for stmt in wrapper.module.body:
        if carry:
            stmt = stmt.with_changes(leading_lines=[*carry, *stmt.leading_lines])
            carry = ()
        if isinstance(stmt, cst.SimpleStatementLine) and len(stmt.body) == 1:
            small = stmt.body[0]
            kept_names: list[cst.ImportAlias] | None = None
            if isinstance(small, cst.ImportFrom) and not isinstance(small.names, cst.ImportStar):
                module = _import_module(small, package)
                kept_names = []
                for alias in small.names:
                    name = cst.Module([]).code_for_node(alias.name)
                    local = (
                        alias.asname.name.value if alias.asname and isinstance(alias.asname.name, cst.Name) else name
                    )
                    if module is not None and (module, name) in wanted and unused(local):
                        continue
                    kept_names.append(alias)
                if len(kept_names) == len(small.names):
                    kept_names = None
            elif isinstance(small, cst.Import):
                kept_names = []
                for alias in small.names:
                    name = cst.Module([]).code_for_node(alias.name)
                    local = (
                        alias.asname.name.value
                        if alias.asname and isinstance(alias.asname.name, cst.Name)
                        else name.split(".")[0]
                    )
                    if (name, None) in wanted and unused(local):
                        continue
                    kept_names.append(alias)
                if len(kept_names) == len(small.names):
                    kept_names = None
            if kept_names is not None:
                if not kept_names:
                    carry = stmt.leading_lines
                    continue
                last = kept_names[-1]
                kept_names[-1] = last.with_changes(comma=cst.MaybeSentinel.DEFAULT)
                new_small = small.with_changes(names=kept_names)
                if isinstance(new_small, cst.ImportFrom) and new_small.rpar is not None and len(kept_names) == 1:
                    new_small = new_small.with_changes(lpar=None, rpar=None)
                stmt = stmt.with_changes(body=[new_small])
        new_body.append(stmt)
    if carry:
        # The removed import was the last statement: keep its comments as the footer.
        return wrapper.module.with_changes(body=new_body, footer=[*carry, *wrapper.module.footer])
    return wrapper.module.with_changes(body=new_body)


def write_changes(result: FixResult) -> None:
    for change in result.changes:
        data = change.after
        # Keep the file's line endings.
        if "\r\n" in change.before and "\r\n" not in data:
            data = data.replace("\n", "\r\n")
        change.path.write_text(data, encoding="utf-8", newline="")


__all__ = ["DROPPABLE_OPTIONS", "FileChange", "FixResult", "fix", "migratable_tasks", "write_changes"]
