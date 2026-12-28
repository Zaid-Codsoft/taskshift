"""Build a picture of a project's Celery usage from its source.

The analysis collects:

* Celery app objects and project model classes,
* every task definition and its options,
* every call site of a task (``delay``, ``apply_async``, ``s``, direct calls),
* other Celery-only usage: canvas primitives, ``send_task``, ``AsyncResult``,
  signals, mocks of task methods,
* settings that matter for the migration (``TASKS``, beat schedules, routes,
  eager mode).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import libcst as cst
from libcst.metadata import GlobalScope, ScopeProvider

from taskshift.models import CallSite, Param, Span, TaskDef
from taskshift.project import ParsedFile, Project, parse_pending

CALL_METHODS = {
    "delay",
    "apply_async",
    "s",
    "si",
    "signature",
    "subtask",
    "map",
    "starmap",
    "chunks",
    "apply",
}
CANVAS_FUNCTIONS = {
    "celery.chain": "chain",
    "celery.group": "group",
    "celery.chord": "chord",
    "celery.signature": "signature",
    "celery.canvas.chain": "chain",
    "celery.canvas.group": "group",
    "celery.canvas.chord": "chord",
    "celery.canvas.signature": "signature",
    "celery.canvas.Signature": "signature",
    "celery.subtask": "signature",
    "celery.chunks": "chunks",
    "celery.xmap": "map",
    "celery.xstarmap": "starmap",
}
ASYNC_RESULT_NAMES = {
    "celery.result.AsyncResult",
    "celery.result.GroupResult",
    "celery.result.ResultSet",
    "celery.AsyncResult",
}
RESULT_METHODS = {"get", "ready", "successful", "failed", "wait", "forget", "revoke", "collect"}
RESULT_ATTRS = {"state", "status", "result", "traceback", "info", "task_id", "children", "parent", "date_done"}

# Celery signals and their nearest django.tasks equivalent, if any.
SIGNAL_MAP = {
    "task_prerun": "task_started",
    "task_postrun": "task_finished",
    "task_success": "task_finished (check task_result.status == SUCCESSFUL)",
    "task_failure": "task_finished (check task_result.status == FAILED)",
    "after_task_publish": "task_enqueued",
    "before_task_publish": "task_enqueued (sent after enqueueing, not before)",
    "task_sent": "task_enqueued",
}

DROPPABLE_OPTIONS = {"ignore_result", "track_started", "typing", "trail", "send_events", "throws"}
RETRY_OPTIONS = {
    "autoretry_for",
    "retry_backoff",
    "retry_backoff_max",
    "retry_jitter",
    "max_retries",
    "default_retry_delay",
    "retry_kwargs",
    "dont_autoretry_for",
}
LIMIT_OPTIONS = {"rate_limit", "time_limit", "soft_time_limit", "expires"}
WORKER_OPTIONS = {
    "acks_late",
    "acks_on_failure_or_timeout",
    "reject_on_worker_lost",
    "store_errors_even_if_ignored",
    "serializer",
    "compression",
    "pydantic",
    "pydantic_strict",
    "pydantic_context",
    "pydantic_dump_kwargs",
    "lazy",
    "shared",
    "routing_key",
    "exchange",
}

EAGER_NAMES = {
    "CELERY_TASK_ALWAYS_EAGER",
    "CELERY_ALWAYS_EAGER",
    "CELERY_TASK_EAGER_PROPAGATES",
    "CELERY_EAGER_PROPAGATES_EXCEPTIONS",
    "task_always_eager",
    "task_eager_propagates",
    "always_eager",
}
BEAT_SETTING_NAMES = {"CELERY_BEAT_SCHEDULE", "CELERYBEAT_SCHEDULE", "beat_schedule"}
ROUTE_SETTING_NAMES = {"CELERY_TASK_ROUTES", "CELERY_ROUTES", "task_routes"}
CELERY_APPS = {"django_celery_beat", "django_celery_results", "djcelery"}

MODEL_BASES = {
    "django.db.models.Model",
    "django.db.models.base.Model",
    "django.contrib.auth.models.AbstractUser",
    "django.contrib.auth.models.AbstractBaseUser",
    "django.contrib.auth.base_user.AbstractBaseUser",
    "django.contrib.auth.models.User",
    "django.contrib.auth.models.PermissionsMixin",
    "django.contrib.auth.models.Group",
}
KNOWN_MODELS = {
    "django.contrib.auth.models.User",
    "django.contrib.auth.models.Group",
    "django.contrib.auth.models.Permission",
    "django.contrib.sites.models.Site",
    "django.contrib.contenttypes.models.ContentType",
}


@dataclass
class Usage:
    """A Celery-only construct found in the source."""

    kind: str
    detail: str
    pf: ParsedFile
    node: cst.CSTNode
    task: str | None = None

    @property
    def span(self) -> Span:
        return self.pf.span(self.node)


@dataclass
class SettingUse:
    """A setting or Celery config value that matters for the migration."""

    name: str
    pf: ParsedFile
    node: cst.CSTNode  # the statement or keyword
    value: cst.BaseExpression | None
    form: str  # "module" (NAME = ...), "conf" (app.conf.x = ...), "keyword", "attribute"
    call: cst.Call | None = None  # for "keyword": the override_settings(...) call


@dataclass
class Analysis:
    project: Project
    apps: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    classes: set[str] = field(default_factory=set)
    aliases: dict[str, str] = field(default_factory=dict)
    tasks: dict[str, TaskDef] = field(default_factory=dict)
    task_files: dict[str, ParsedFile] = field(default_factory=dict)
    calls: list[CallSite] = field(default_factory=list)
    call_files: dict[int, ParsedFile] = field(default_factory=dict)
    usages: list[Usage] = field(default_factory=list)
    settings: list[SettingUse] = field(default_factory=list)
    tasks_settings: list[SettingUse] = field(default_factory=list)
    installed_apps: list[tuple[ParsedFile, cst.CSTNode, str]] = field(default_factory=list)
    settings_files: list[ParsedFile] = field(default_factory=list)
    # Call sites already checked and released while streaming, per task.
    call_counts: Counter[str] = field(default_factory=Counter)
    _resolve_cache: dict[str, str] = field(default_factory=dict, repr=False)

    def resolve(self, name: str) -> str:
        """Follow re-exports: ``pkg.tasks.send`` -> ``pkg.tasks.email.send``.

        Iterative with a step limit: real projects have alias cycles
        (``from .b import c as b`` makes ``a.b`` point inside itself).
        """
        cached = self._resolve_cache.get(name)
        if cached is not None:
            return cached
        original = name
        seen: set[str] = set()
        for _ in range(64):
            if name in self.tasks or name in self.apps or name in seen:
                break
            seen.add(name)
            target = self.aliases.get(name)
            if target is not None and target != name:
                name = target
                continue
            # A re-exported prefix: pkg.app.task where pkg.app -> pkg.celery.app
            head, _, tail = name.rpartition(".")
            replaced = False
            while head:
                mapped = self.aliases.get(head)
                # Skip aliases that point inside themselves (a.b -> a.b.c):
                # applied to a.b.x they would grow the name forever.
                if mapped is not None and mapped != head and not mapped.startswith(head + "."):
                    name = f"{mapped}.{tail}"
                    replaced = True
                    break
                head, _, rest = head.rpartition(".")
                tail = f"{rest}.{tail}"
            if not replaced:
                break
        self._resolve_cache[original] = name
        return name

    def file_for_call(self, call: CallSite) -> ParsedFile:
        return self.call_files[id(call)]


def _dotted(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr.value}" if base else None
    return None


def _first_qname(pf: ParsedFile, node: cst.CSTNode) -> set[str]:
    return pf.qualified_names(node)


def _is_true(node: cst.BaseExpression | None) -> bool:
    return isinstance(node, cst.Name) and node.value == "True"


def _collect_module_level(analysis: Analysis) -> None:
    facts = analysis.project.facts
    analysis.aliases.update(facts.aliases)
    analysis.apps |= facts.apps
    analysis.classes |= set(facts.class_bases)
    # Models: classes whose bases reach django.db.models.Model, to a fixpoint.
    models = set(KNOWN_MODELS)
    resolved_bases = {cls: {analysis.resolve(b) for b in bases} for cls, bases in facts.class_bases.items()}
    changed = True
    while changed:
        changed = False
        for cls, bases in resolved_bases.items():
            if cls in models:
                continue
            if bases & MODEL_BASES or bases & models:
                models.add(cls)
                changed = True
    analysis.models = models
    analysis.classes |= models


class _TaskCollector(cst.CSTVisitor):
    def __init__(self, analysis: Analysis, pf: ParsedFile) -> None:
        self.a = analysis
        self.pf = pf
        self.class_stack: list[str] = []
        self.func_stack: list[str] = []

    def visit_ClassDef(self, node: cst.ClassDef) -> None:
        self.class_stack.append(node.name.value)
        bases = set()
        for arg in node.bases:
            bases |= {self.a.resolve(n) for n in self.pf.qualified_names(arg.value)}
        if bases & {"celery.Task", "celery.app.task.Task", "celery.task.Task"}:
            self.a.usages.append(Usage("class_task", node.name.value, self.pf, node.name))

    def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
        self.class_stack.pop()

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        for dec in node.decorators:
            kind, call = self._task_decorator(dec)
            if kind is not None:
                self._add_task(node, dec, kind, call)
                break
        self.func_stack.append(node.name.value)

    def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
        self.func_stack.pop()

    def _task_decorator(self, dec: cst.Decorator) -> tuple[str | None, cst.Call | None]:
        expr = dec.decorator
        call = expr if isinstance(expr, cst.Call) else None
        target = call.func if call is not None else expr
        names = {self.a.resolve(n) for n in self.pf.qualified_names(target)}
        if not names:
            return None, None
        for name in names:
            if name in ("celery.shared_task", "celery.app.shared_task"):
                return "shared_task", call
            if name in ("celery.task", "celery.decorators.task", "celery.task.task"):
                return "celery_task", call
            if name in ("django.tasks.task", "django_tasks.task"):
                return "django_task", call
            if name.endswith(".task"):
                base = self.a.resolve(name[: -len(".task")])
                if base in self.a.apps or base == "celery.current_app":
                    return "app_task", call
                last = base.rsplit(".", 1)[-1]
                if last in ("celery_app", "celery") or base.endswith(".celery.app"):
                    return "app_task", call
                # An app built by a factory (app = create_app()) in a module
                # that imports Celery.
                if base.rpartition(".")[0] in self.a.project.facts.celery_modules:
                    return "app_task", call
        return None, None

    def _add_task(self, node: cst.FunctionDef, dec: cst.Decorator, kind: str, call: cst.Call | None) -> None:
        scope = self.pf.metadata[ScopeProvider].get(node)
        module_level = isinstance(scope, GlobalScope)
        qual_parts = [*self.func_stack, *self.class_stack]
        qualname = (
            f"{self.pf.source.module}.{node.name.value}"
            if module_level
            else (f"{self.pf.source.module}.{'.'.join([*self.class_stack, *self.func_stack, node.name.value])}")
        )
        del qual_parts
        options: dict[str, cst.BaseExpression] = {}
        if call is not None:
            for arg in call.args:
                if arg.keyword is not None:
                    options[arg.keyword.value] = arg.value
        params: list[Param] = []
        p = node.params
        for param in [*p.posonly_params, *p.params]:
            params.append(
                Param(param.name.value, param.annotation.annotation if param.annotation else None, "positional")
            )
        if isinstance(p.star_arg, cst.Param):
            params.append(Param(p.star_arg.name.value, None, "vararg"))
        for param in p.kwonly_params:
            params.append(Param(param.name.value, param.annotation.annotation if param.annotation else None, "kwonly"))
        if p.star_kwarg is not None:
            params.append(Param(p.star_kwarg.name.value, None, "varkw"))
        task = TaskDef(
            qualname=qualname,
            name=node.name.value,
            module=self.pf.source.module,
            path=self.pf.source.relpath,
            span=self.pf.span(node.name),
            func=node,
            decorator=dec,
            decorator_kind=kind,
            options=options,
            params=params,
            is_async=node.asynchronous is not None,
            module_level=module_level,
            bound=_is_true(options.get("bind")),
        )
        if task.bound and params:
            uses, escapes = _self_uses(node, params[0].name)
            task.self_uses = uses
            task.self_escapes = escapes
        self.a.tasks[qualname] = task
        self.a.task_files[qualname] = self.pf
        self.a._resolve_cache.clear()  # a new task can end a resolution chain


def _self_uses(func: cst.FunctionDef, self_name: str) -> tuple[set[str], bool]:
    """Collect ``self.<attr>`` chains read in a bound task body."""
    uses: set[str] = set()
    escapes = False

    class V(cst.CSTVisitor):
        def __init__(self) -> None:
            self.in_attr: set[int] = set()
            self.inner: set[int] = set()

        def visit_Attribute(self, node: cst.Attribute) -> None:
            if id(node) in self.inner:
                return
            chain = []
            current: cst.BaseExpression = node
            while isinstance(current, cst.Attribute):
                chain.append(current.attr.value)
                if current is not node:
                    self.inner.add(id(current))
                current = current.value
            if isinstance(current, cst.Name) and current.value == self_name:
                chain.reverse()
                uses.add(".".join(chain[:2]))
                self.in_attr.add(id(current))

        def visit_Name(self, node: cst.Name) -> None:
            nonlocal escapes
            if node.value == self_name and id(node) not in self.in_attr:
                escapes = True

        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            # Closures see self too, unless they rebind the name.
            if node is func:
                return True
            return not any(p.name.value == self_name for p in node.params.params)

        def visit_Lambda(self, node: cst.Lambda) -> bool:
            return not any(p.name.value == self_name for p in node.params.params)

        def visit_Param(self, node: cst.Param) -> bool:
            return False

    func.visit(V())
    return uses, escapes


class _UsageCollector(cst.CSTVisitor):
    def __init__(self, analysis: Analysis, pf: ParsedFile) -> None:
        self.a = analysis
        self.pf = pf
        self.on_commit_depth = 0
        self.periodic_signatures: set[int] = set()

    def _resolve_names(self, node: cst.CSTNode) -> set[str]:
        return {self.a.resolve(n) for n in self.pf.qualified_names(node)}

    def _task_for(self, node: cst.BaseExpression) -> str | None:
        for name in self._resolve_names(node):
            if name in self.a.tasks:
                return name
        return None

    def visit_Call(self, node: cst.Call) -> None:
        func = node.func
        names = self._resolve_names(func)
        if names & {"django.db.transaction.on_commit"}:
            self.on_commit_depth += 1
        # Canvas primitives used as functions: chain(...), group(...), chord(...).
        # Only a named callee counts: chain(...)() calls the chain's result.
        for name in names if isinstance(func, cst.Name | cst.Attribute) else ():
            if name in CANVAS_FUNCTIONS:
                self.a.usages.append(Usage("canvas", CANVAS_FUNCTIONS[name], self.pf, node))
                break
            if name in ASYNC_RESULT_NAMES:
                self.a.usages.append(Usage("async_result", name.rsplit(".", 1)[-1], self.pf, node))
                break
        if isinstance(func, cst.Attribute):
            method = func.attr.value
            if method in ("enqueue", "aenqueue"):
                owner = func.value
                if (
                    isinstance(owner, cst.Call)
                    and isinstance(owner.func, cst.Attribute)
                    and owner.func.attr.value == "using"
                ):
                    owner = owner.func.value
                task = self._task_for(owner)
                if task is not None:
                    site = CallSite(
                        task=task,
                        method=method,
                        path=self.pf.source.relpath,
                        span=self.pf.span(node),
                        call=node,
                        in_on_commit=self.on_commit_depth > 0,
                    )
                    self.a.calls.append(site)
                    self.a.call_files[id(site)] = self.pf
                    return
            if method in CALL_METHODS:
                task = self._task_for(func.value)
                if id(node) in self.periodic_signatures:
                    return
                if task is not None:
                    site = CallSite(
                        task=task,
                        method=method,
                        path=self.pf.source.relpath,
                        span=self.pf.span(node),
                        call=node,
                        in_on_commit=self.on_commit_depth > 0,
                    )
                    self.a.calls.append(site)
                    self.a.call_files[id(site)] = self.pf
                    return
            if method == "send_task":
                base = self._resolve_names(func.value)
                if (
                    base & self.a.apps
                    or base & {"celery.current_app"}
                    or any(b.rsplit(".", 1)[-1] in ("app", "celery_app") for b in base)
                ):
                    detail = ""
                    if node.args and isinstance(node.args[0].value, cst.SimpleString):
                        detail = node.args[0].value.evaluated_value  # type: ignore[assignment]
                    self.a.usages.append(Usage("send_task", str(detail), self.pf, node))
                    return
            if method == "AsyncResult":
                base = self._resolve_names(func.value)
                if base & self.a.apps or self._task_for(func.value) or base & {"celery.current_app"}:
                    self.a.usages.append(
                        Usage("async_result", "AsyncResult", self.pf, node, task=self._task_for(func.value))
                    )
                    return
            if method == "add_periodic_task":
                # sender.add_periodic_task(60, cleanup.s(), ...): the signature
                # is the schedule's target, reported with TS402, not as canvas.
                target_task = None
                for arg in node.args:
                    value = arg.value
                    if (
                        isinstance(value, cst.Call)
                        and isinstance(value.func, cst.Attribute)
                        and value.func.attr.value in ("s", "si", "signature")
                    ):
                        found = self._task_for(value.func.value)
                        if found is not None:
                            target_task = found
                            self.periodic_signatures.add(id(value))
                self.a.usages.append(Usage("periodic", "add_periodic_task", self.pf, node, task=target_task))
                return
            if method == "connect":
                self._signal(func.value, node)
            if method in ("patch", "object") or names & {"unittest.mock.patch", "mock.patch"}:
                self._patch(node, names)
                return
            self._direct_call(node, func)
        else:
            if names & {"unittest.mock.patch", "mock.patch"}:
                self._patch(node, names)
                return
            if self._direct_call(node, func):
                return
        # override_settings(CELERY_TASK_ALWAYS_EAGER=True) and friends
        for arg in node.args:
            if arg.keyword is not None and arg.keyword.value in EAGER_NAMES:
                self.a.settings.append(SettingUse(arg.keyword.value, self.pf, arg, arg.value, "keyword", call=node))

    def _direct_call(self, node: cst.Call, func: cst.BaseExpression) -> bool:
        task = self._task_for(func)
        if task is None or self.a.tasks[task].migrated:
            return False
        site = CallSite(
            task=task,
            method="direct",
            path=self.pf.source.relpath,
            span=self.pf.span(node),
            call=node,
            in_on_commit=self.on_commit_depth > 0,
        )
        self.a.calls.append(site)
        self.a.call_files[id(site)] = self.pf
        return True

    def leave_Call(self, original_node: cst.Call) -> None:
        if self._resolve_names(original_node.func) & {"django.db.transaction.on_commit"}:
            self.on_commit_depth -= 1

    def visit_Decorator(self, node: cst.Decorator) -> None:
        expr = node.decorator
        target = expr.func if isinstance(expr, cst.Call) else expr
        if isinstance(target, cst.Attribute) and target.attr.value == "connect":
            self._signal(target.value, node)

    def _signal(self, sig: cst.BaseExpression, node: cst.CSTNode) -> None:
        for name in self._resolve_names(sig):
            if name.startswith("celery.signals."):
                self.a.usages.append(Usage("signal", name.rsplit(".", 1)[-1], self.pf, node))
                return

    def _patch(self, node: cst.Call, names: set[str]) -> None:
        args = node.args
        if not args:
            return
        first = args[0].value
        if isinstance(first, cst.SimpleString):
            target = first.evaluated_value
            if isinstance(target, str):
                head, _, method = target.rpartition(".")
                if method in ("delay", "apply_async", "s", "si"):
                    resolved = self.a.resolve(head)
                    if resolved in self.a.tasks:
                        self.a.usages.append(Usage("patch", target, self.pf, node, task=resolved))
            return
        # patch.object(task, "delay")
        if len(args) >= 2 and isinstance(args[1].value, cst.SimpleString):
            attr = args[1].value.evaluated_value
            if isinstance(attr, str) and attr in ("delay", "apply_async", "s", "si"):
                owner = self._task_for(first)
                if owner is not None:
                    self.a.usages.append(Usage("patch", f"{owner}.{attr}", self.pf, node, task=owner))

    def visit_Assign(self, node: cst.Assign) -> None:
        for target in node.targets:
            dotted = _dotted(target.target)
            if dotted is None:
                continue
            last = dotted.rsplit(".", 1)[-1]
            if isinstance(target.target, cst.Name):
                self._module_setting(node, last)
            elif ".conf." in f".{dotted}." or dotted.endswith(f"conf.{last}"):
                if last in EAGER_NAMES | BEAT_SETTING_NAMES | ROUTE_SETTING_NAMES:
                    self.a.settings.append(SettingUse(last, self.pf, node, node.value, "conf"))
            elif last in EAGER_NAMES:
                # settings.CELERY_TASK_ALWAYS_EAGER = True (pytest-django fixture)
                self.a.settings.append(SettingUse(last, self.pf, node, node.value, "attribute"))

    def visit_AugAssign(self, node: cst.AugAssign) -> None:
        if isinstance(node.target, cst.Name) and node.target.value == "INSTALLED_APPS":
            self._installed_apps(node.value)

    def _module_setting(self, node: cst.Assign, name: str) -> None:
        scope = self.pf.metadata[ScopeProvider].get(node.targets[0].target)
        if not isinstance(scope, GlobalScope):
            return
        if name == "TASKS":
            self.a.tasks_settings.append(SettingUse(name, self.pf, node, node.value, "module"))
        elif name == "INSTALLED_APPS":
            self._installed_apps(node.value)
        elif name in EAGER_NAMES | BEAT_SETTING_NAMES | ROUTE_SETTING_NAMES:
            self.a.settings.append(SettingUse(name, self.pf, node, node.value, "module"))

    def _installed_apps(self, value: cst.BaseExpression) -> None:
        elements = getattr(value, "elements", None)
        if elements is None:
            if isinstance(value, cst.BinaryOperation):
                self._installed_apps(value.left)
                self._installed_apps(value.right)
            return
        for el in elements:
            v = getattr(el, "value", None)
            if isinstance(v, cst.SimpleString):
                app = v.evaluated_value
                if isinstance(app, str) and app.split(".")[0] in CELERY_APPS:
                    self.a.installed_apps.append((self.pf, v, app))


class _ConfUpdateCollector(cst.CSTVisitor):
    """``app.conf.update(beat_schedule=..., task_routes=...)``."""

    def __init__(self, analysis: Analysis, pf: ParsedFile) -> None:
        self.a = analysis
        self.pf = pf

    def visit_Call(self, node: cst.Call) -> None:
        func = node.func
        if not (isinstance(func, cst.Attribute) and func.attr.value == "update"):
            return
        owner = _dotted(func.value)
        if owner is None or not owner.endswith("conf"):
            return
        for arg in node.args:
            if arg.keyword is None:
                continue
            key = arg.keyword.value
            if key in BEAT_SETTING_NAMES | ROUTE_SETTING_NAMES | EAGER_NAMES:
                self.a.settings.append(SettingUse(key, self.pf, arg, arg.value, "conf"))


class _ResultUseCollector(cst.CSTVisitor):
    """``r = task.delay(...)`` followed by ``r.get()`` / ``r.state``."""

    def __init__(self, analysis: Analysis, pf: ParsedFile, call_nodes: dict[int, str]) -> None:
        self.a = analysis
        self.pf = pf
        self.call_nodes = call_nodes
        self.stack: list[dict[str, str]] = [{}]

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        self.stack.append({})

    def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
        self.stack.pop()

    def visit_Assign(self, node: cst.Assign) -> None:
        value = node.value
        if isinstance(value, cst.Call) and id(value) in self.call_nodes:
            for target in node.targets:
                if isinstance(target.target, cst.Name):
                    self.stack[-1][target.target.value] = self.call_nodes[id(value)]

    def visit_Attribute(self, node: cst.Attribute) -> None:
        if not isinstance(node.value, cst.Name):
            return
        task = self.stack[-1].get(node.value.value)
        if task is None:
            return
        attr = node.attr.value
        if attr in RESULT_METHODS or attr in RESULT_ATTRS:
            self.a.usages.append(Usage("result_use", attr, self.pf, node, task=task))

    def visit_Call(self, node: cst.Call) -> None:
        # t.delay(...).get()
        func = node.func
        if (
            isinstance(func, cst.Attribute)
            and isinstance(func.value, cst.Call)
            and id(func.value) in self.call_nodes
            and func.attr.value in RESULT_METHODS
        ):
            self.a.usages.append(
                Usage("result_use", func.attr.value, self.pf, node, task=self.call_nodes[id(func.value)])
            )


Listener = Callable[["Analysis", ParsedFile, list[CallSite], list[Usage], list[SettingUse]], None]


def analyze(project: Project, listener: Listener | None = None) -> Analysis:
    """Parse the selected files and collect everything the rules need.

    Files are parsed one at a time and a file is kept only when something in
    it matters (a task, a call site, a setting, a Celery construct), so memory
    stays proportional to the Celery code, not to the size of the project.
    """
    analysis = Analysis(project=project)
    _collect_module_level(analysis)
    task_files = project.facts.task_files
    pending = list(project.pending)
    project.pending = []
    app_modules = {app.rpartition(".")[0] for app in analysis.apps}
    defining = [s for s in pending if s.relpath in task_files]
    others = [s for s in pending if s.relpath not in task_files]
    parsed_defining: list[ParsedFile] = []
    for source in defining:
        pf = parse_pending(project, source)
        if pf is None:
            continue
        pf.tree.visit(_TaskCollector(analysis, pf))
        parsed_defining.append(pf)
    for pf in parsed_defining:
        _collect_usages(analysis, pf)
        project.files.append(pf)
    for source in others:
        pf = parse_pending(project, source)
        if pf is None:
            continue
        tasks_before = len(analysis.tasks)
        pf.tree.visit(_TaskCollector(analysis, pf))  # a task the ast pass did not flag
        marks = (len(analysis.calls), len(analysis.usages), len(analysis.settings))
        found = _collect_usages(analysis, pf)
        must_keep = (
            source.is_settings
            or len(analysis.tasks) != tasks_before
            or source.module in app_modules  # TS405 points at the app's assignment
        )
        if listener is not None and not must_keep:
            # Streaming: turn this file's call sites and usages into findings
            # now and let the file go, so memory does not grow with it.
            calls = analysis.calls[marks[0] :]
            usages = analysis.usages[marks[1] :]
            settings = analysis.settings[marks[2] :]
            listener(analysis, pf, calls, usages, settings)
            for site in calls:
                analysis.call_counts[site.task] += 1
                analysis.call_files.pop(id(site), None)
            del analysis.calls[marks[0] :]
            del analysis.usages[marks[1] :]
            del analysis.settings[marks[2] :]
            source.text = ""
            source.tree = None
            continue
        if found or must_keep or "celery" in source.text.lower():
            project.files.append(pf)
        else:
            source.text = ""
            source.tree = None
    return analysis


def _collect_usages(analysis: Analysis, pf: ParsedFile) -> bool:
    """Run the per-file collectors; return whether anything was found."""
    before = (
        len(analysis.calls),
        len(analysis.usages),
        len(analysis.settings),
        len(analysis.tasks_settings),
        len(analysis.installed_apps),
    )
    pf.tree.visit(_UsageCollector(analysis, pf))
    pf.tree.visit(_ConfUpdateCollector(analysis, pf))
    if pf.source.is_settings:
        analysis.settings_files.append(pf)
    nodes = {
        id(site.call): site.task for site in analysis.calls[before[0] :] if site.method in ("delay", "apply_async")
    }
    if nodes:
        pf.tree.visit(_ResultUseCollector(analysis, pf, nodes))
    after = (
        len(analysis.calls),
        len(analysis.usages),
        len(analysis.settings),
        len(analysis.tasks_settings),
        len(analysis.installed_apps),
    )
    return after != before or any(t.path == pf.source.relpath for t in analysis.tasks.values())
