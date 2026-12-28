"""Light, conservative type inference for task arguments and return values.

``django.tasks`` passes arguments and return values through
``django.utils.json.normalize_json`` and a JSON round trip. Some Python types
raise ``TypeError`` there (``Decimal``, ``datetime``, model instances, sets...),
and some come back as a different type (tuples become lists, bytes become str).
This module works out, from source alone, when an expression is one of those.

It is deliberately conservative: when it cannot tell, it says ``unknown`` and
no blocker is reported.
"""

from __future__ import annotations

from dataclasses import dataclass

import libcst as cst
from libcst.metadata import Assignment, ScopeProvider

from taskshift.project import ParsedFile

JSON = "json"
UNKNOWN = "unknown"

# Raise TypeError inside normalize_json: the task cannot be enqueued, or for a
# return value, the task runs and is then marked FAILED.
TYPE_ERROR_TAGS = {
    "decimal": "Decimal",
    "datetime": "datetime",
    "date": "date",
    "time": "time",
    "timedelta": "timedelta",
    "uuid": "UUID",
    "set": "set",
    "frozenset": "frozenset",
    "model": "model instance",
    "queryset": "QuerySet",
    "values_queryset": "QuerySet",
    "object": "custom object",
    "generator": "generator",
    "complex": "complex number",
}

# Survive the round trip but come back as another type.
CHANGES_TYPE_TAGS = {
    "tuple": "tuple (comes back as a list)",
    "bytes": "bytes (comes back as str)",
    "bytearray": "bytearray (comes back as a list of ints)",
    "nonstr_key": "dict with non-string keys (keys come back as strings)",
}

CODE_FOR_TAG = {
    "decimal": "TS201",
    "datetime": "TS202",
    "date": "TS202",
    "time": "TS202",
    "timedelta": "TS202",
    "model": "TS203",
    "queryset": "TS203",
    "values_queryset": "TS203",
    "uuid": "TS204",
    "set": "TS204",
    "frozenset": "TS204",
    "object": "TS204",
    "generator": "TS204",
    "complex": "TS204",
    "tuple": "TS205",
    "bytes": "TS205",
    "bytearray": "TS205",
    "nonstr_key": "TS206",
}

SUGGESTION_FOR_TAG = {
    "decimal": "pass str(value) and rebuild it with Decimal(value) inside the task",
    "datetime": "pass value.isoformat() and rebuild it with datetime.fromisoformat() inside the task",
    "date": "pass value.isoformat() and rebuild it with date.fromisoformat() inside the task",
    "time": "pass value.isoformat() and rebuild it with time.fromisoformat() inside the task",
    "timedelta": "pass value.total_seconds() and rebuild it with timedelta(seconds=...)",
    "model": "pass the primary key (obj.pk) and load the object inside the task",
    "queryset": "pass a list of primary keys and query again inside the task",
    "values_queryset": "pass list(...) of the values",
    "uuid": "pass str(value) and rebuild it with UUID(value) inside the task",
    "set": "pass a sorted list",
    "frozenset": "pass a sorted list",
    "object": "pass plain JSON data (dict, list, str, int, float, bool, None)",
    "generator": "pass a list",
    "complex": "pass the real and imaginary parts separately",
    "tuple": "pass a list, or convert back with tuple() inside the task",
    "bytes": "pass str or base64 text and decode it inside the task",
    "bytearray": "pass str or base64 text and decode it inside the task",
    "nonstr_key": "use string keys",
}

PROBLEM_ORDER = [*TYPE_ERROR_TAGS, *CHANGES_TYPE_TAGS]

_DATETIME_CALLS = {
    "datetime.datetime",
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
    "datetime.datetime.today",
    "datetime.datetime.fromisoformat",
    "datetime.datetime.fromtimestamp",
    "datetime.datetime.utcfromtimestamp",
    "datetime.datetime.strptime",
    "datetime.datetime.combine",
    "datetime.datetime.astimezone",
    "django.utils.timezone.now",
    "django.utils.timezone.localtime",
    "django.utils.timezone.make_aware",
    "django.utils.timezone.make_naive",
    "django.utils.dateparse.parse_datetime",
}
_DATE_CALLS = {
    "datetime.date",
    "datetime.date.today",
    "datetime.date.fromisoformat",
    "datetime.date.fromtimestamp",
    "django.utils.timezone.localdate",
    "django.utils.dateparse.parse_date",
}
_SIMPLE_CALLS = {
    "decimal.Decimal": "decimal",
    "datetime.time": "time",
    "django.utils.dateparse.parse_time": "time",
    "datetime.timedelta": "timedelta",
    "django.utils.dateparse.parse_duration": "timedelta",
    "uuid.UUID": "uuid",
    "uuid.uuid1": "uuid",
    "uuid.uuid3": "uuid",
    "uuid.uuid4": "uuid",
    "uuid.uuid5": "uuid",
    "builtins.set": "set",
    "builtins.frozenset": "frozenset",
    "builtins.tuple": "tuple",
    "builtins.bytes": "bytes",
    "builtins.bytearray": "bytearray",
    "builtins.complex": "complex",
    "builtins.str": JSON,
    "builtins.int": JSON,
    "builtins.float": JSON,
    "builtins.bool": JSON,
    "builtins.len": JSON,
    "builtins.round": JSON,
    "builtins.repr": JSON,
    "builtins.abs": JSON,
    "builtins.sorted": UNKNOWN,
    "json.dumps": JSON,
    "django.shortcuts.get_object_or_404": "model",
    "django.shortcuts.get_list_or_404": UNKNOWN,
}
_ANNOTATIONS = {
    "decimal.Decimal": "decimal",
    "datetime.datetime": "datetime",
    "datetime.date": "date",
    "datetime.time": "time",
    "datetime.timedelta": "timedelta",
    "uuid.UUID": "uuid",
    "builtins.set": "set",
    "builtins.frozenset": "frozenset",
    "typing.Set": "set",
    "typing.FrozenSet": "frozenset",
    "typing.AbstractSet": "set",
    "collections.abc.Set": "set",
    "builtins.tuple": "tuple",
    "typing.Tuple": "tuple",
    "builtins.bytes": "bytes",
    "builtins.bytearray": "bytearray",
    "builtins.str": JSON,
    "builtins.int": JSON,
    "builtins.float": JSON,
    "builtins.bool": JSON,
    "builtins.None": JSON,
    "django.db.models.QuerySet": "queryset",
    "django.db.models.query.QuerySet": "queryset",
    "typing.Iterator": "generator",
    "typing.Generator": "generator",
    "collections.abc.Iterator": "generator",
    "collections.abc.Generator": "generator",
}
_STR_METHODS = {
    "isoformat",
    "strftime",
    "decode",
    "lower",
    "upper",
    "strip",
    "lstrip",
    "rstrip",
    "format",
    "join",
    "replace",
    "title",
    "capitalize",
    "hexdigest",
}
_QUERYSET_METHODS = {
    "filter",
    "exclude",
    "all",
    "order_by",
    "select_related",
    "prefetch_related",
    "annotate",
    "distinct",
    "none",
    "using",
    "only",
    "defer",
    "values",
    "values_list",
    "reverse",
    "select_for_update",
}
_INSTANCE_METHODS = {"get", "create", "first", "last", "latest", "earliest", "in_bulk_get"}
_PAIR_METHODS = {"get_or_create", "update_or_create"}
_COUNT_METHODS = {"count", "exists"}

MAX_DEPTH = 6


@dataclass
class TypeContext:
    """What inference needs to know about the whole project."""

    models: set[str]
    classes: set[str]  # every project class, models included


def is_problem(tag: str) -> bool:
    return tag in TYPE_ERROR_TAGS or tag in CHANGES_TYPE_TAGS


def describe(tag: str) -> str:
    return TYPE_ERROR_TAGS.get(tag) or CHANGES_TYPE_TAGS.get(tag) or tag


def worst(tags: list[str]) -> str:
    """The most serious tag in a list: a problem beats unknown beats json."""
    problems = [t for t in tags if is_problem(t)]
    if problems:
        return min(problems, key=PROBLEM_ORDER.index)
    if any(t == UNKNOWN for t in tags):
        return UNKNOWN
    return JSON


class Inferrer:
    def __init__(self, pf: ParsedFile, ctx: TypeContext) -> None:
        self.pf = pf
        self.ctx = ctx
        self._binding_cache: dict[int, dict[int, tuple[str, cst.BaseExpression, cst.BaseExpression | None]]] = {}

    # -- helpers --------------------------------------------------------------

    def _qnames(self, node: cst.CSTNode) -> set[str]:
        names = self.pf.qualified_names(node)
        # Builtins have no import, so libcst reports them as "builtins.<name>".
        return names

    def _line(self, node: cst.CSTNode) -> int:
        try:
            return self.pf.span(node).line
        except KeyError:
            return 0

    def _manager_chain(self, node: cst.BaseExpression) -> bool:
        """Whether an attribute/call chain goes through a model manager.

        ``Order.objects``, ``user.order_set``, ``Order.objects.filter(...)``.
        """
        current: cst.BaseExpression = node
        for _ in range(12):
            if isinstance(current, cst.Call):
                current = current.func
                continue
            if isinstance(current, cst.Attribute):
                attr = current.attr.value
                if attr == "objects" or attr.endswith("_set") or attr == "_default_manager":
                    return True
                if attr in _QUERYSET_METHODS:
                    current = current.value
                    continue
                current = current.value
                continue
            return False
        return False

    # -- public ---------------------------------------------------------------

    def infer(self, expr: cst.BaseExpression, depth: int = 0) -> str:
        if depth > MAX_DEPTH:
            return UNKNOWN
        try:
            return self._infer(expr, depth)
        except (KeyError, AttributeError):
            return UNKNOWN

    def infer_annotation(self, ann: cst.BaseExpression, depth: int = 0) -> str:
        if depth > MAX_DEPTH:
            return UNKNOWN
        if isinstance(ann, cst.SimpleString | cst.ConcatenatedString):
            return UNKNOWN  # string annotations are not resolved
        if isinstance(ann, cst.BinaryOperation) and isinstance(ann.operator, cst.BitOr):
            # X | None: the non-None part decides.
            parts = [self.infer_annotation(ann.left, depth + 1), self.infer_annotation(ann.right, depth + 1)]
            return worst(parts)
        if isinstance(ann, cst.Subscript):
            base = self._qnames(ann.value)
            if base & {"typing.Optional", "typing.Union"}:
                inner = [
                    self.infer_annotation(el.slice.value, depth + 1)
                    for el in ann.slice
                    if isinstance(el.slice, cst.Index)
                ]
                return worst(inner)
            if base & {"typing.Annotated"} and ann.slice:
                first = ann.slice[0].slice
                if isinstance(first, cst.Index):
                    return self.infer_annotation(first.value, depth + 1)
            return self.infer_annotation(ann.value, depth + 1)
        if isinstance(ann, cst.Name) and ann.value == "None":
            return JSON
        names = self._qnames(ann)
        for name in names:
            if name in _ANNOTATIONS:
                return _ANNOTATIONS[name]
            if name in self.ctx.models:
                return "model"
            if name.endswith(".QuerySet"):
                return "queryset"
        if names & {"builtins.dict", "builtins.list", "typing.Dict", "typing.List", "typing.Any"}:
            return UNKNOWN
        return UNKNOWN

    # -- expression kinds -----------------------------------------------------

    def _infer(self, expr: cst.BaseExpression, depth: int) -> str:
        if isinstance(expr, cst.Integer | cst.Float):
            return JSON
        if isinstance(expr, cst.Imaginary):
            return "complex"
        if isinstance(expr, cst.SimpleString):
            return "bytes" if "b" in expr.prefix.lower() else JSON
        if isinstance(expr, cst.ConcatenatedString):
            return worst([self._infer(expr.left, depth), self._infer(expr.right, depth)])
        if isinstance(expr, cst.FormattedString):
            return "bytes" if "b" in expr.prefix.lower() else JSON
        if isinstance(expr, cst.Name):
            if expr.value in ("True", "False", "None"):
                return JSON
            return self._infer_name(expr, depth)
        if isinstance(expr, cst.List):
            return self._infer_elements(expr.elements, depth)
        if isinstance(expr, cst.Tuple):
            inner = self._infer_elements(expr.elements, depth)
            if inner in TYPE_ERROR_TAGS:
                return inner
            return "tuple"
        if isinstance(expr, cst.Set):
            return "set"
        if isinstance(expr, cst.Dict):
            return self._infer_dict(expr, depth)
        if isinstance(expr, cst.GeneratorExp):
            return "generator"
        if isinstance(expr, cst.SetComp):
            return "set"
        if isinstance(expr, cst.ListComp | cst.DictComp):
            return UNKNOWN
        if isinstance(expr, cst.Call):
            return self._infer_call(expr, depth)
        if isinstance(expr, cst.Attribute):
            return self._infer_attribute(expr, depth)
        if isinstance(expr, cst.BinaryOperation):
            left = self.infer(expr.left, depth + 1)
            right = self.infer(expr.right, depth + 1)
            for tag in ("datetime", "date", "timedelta", "decimal"):
                if tag in (left, right):
                    return tag
            if isinstance(expr.operator, cst.Modulo) and left == JSON:
                return JSON  # "%s" % x
            if left == JSON and right == JSON:
                return JSON
            return UNKNOWN
        if isinstance(expr, cst.UnaryOperation):
            return self.infer(expr.expression, depth + 1)
        if isinstance(expr, cst.IfExp):
            return worst([self.infer(expr.body, depth + 1), self.infer(expr.orelse, depth + 1)])
        if isinstance(expr, cst.Comparison | cst.BooleanOperation):
            return JSON if isinstance(expr, cst.Comparison) else UNKNOWN
        return UNKNOWN

    def _infer_elements(self, elements: object, depth: int) -> str:
        tags = []
        for el in elements:  # type: ignore[attr-defined]
            if isinstance(el, cst.StarredElement):
                tags.append(UNKNOWN)
            else:
                tags.append(self.infer(el.value, depth + 1))
        if not tags:
            return JSON
        return worst(tags)

    def _infer_dict(self, expr: cst.Dict, depth: int) -> str:
        tags: list[str] = []
        for el in expr.elements:
            if not isinstance(el, cst.DictElement):
                tags.append(UNKNOWN)
                continue
            key = el.key
            if (
                isinstance(key, cst.Integer | cst.Float)
                or (isinstance(key, cst.Name) and key.value in ("True", "False", "None"))
                or isinstance(key, cst.Tuple)
            ):
                tags.append("nonstr_key")
            tags.append(self.infer(el.value, depth + 1))
        return worst(tags) if tags else JSON

    def _infer_call(self, call: cst.Call, depth: int) -> str:
        names = self._qnames(call.func)
        for name in names:
            if name in _DATETIME_CALLS:
                return "datetime"
            if name in _DATE_CALLS:
                return "date"
            if name in _SIMPLE_CALLS:
                return _SIMPLE_CALLS[name]
            if name in self.ctx.models:
                return "model"
            if name in self.ctx.classes:
                return "object"
        if names & {"builtins.list", "builtins.dict"}:
            if call.args:
                inner = self.infer(call.args[0].value, depth + 1)
                if inner in ("queryset", "values_queryset", "set", "frozenset", "tuple", "generator"):
                    return UNKNOWN  # list(qs) gives a list of models or values: unknown
                if inner in TYPE_ERROR_TAGS:
                    return inner
            return UNKNOWN
        func = call.func
        if isinstance(func, cst.Attribute):
            attr = func.attr.value
            if attr in _STR_METHODS:
                return JSON
            if attr in _COUNT_METHODS and self._manager_chain(func.value):
                return JSON
            if self._manager_chain(func.value) or self._manager_chain(func):
                if attr in _QUERYSET_METHODS:
                    return "values_queryset" if self._is_values_call(call) else "queryset"
                if attr in _INSTANCE_METHODS:
                    return "model"
                if attr in _PAIR_METHODS:
                    return "model"  # (instance, created): the instance is the problem
            if attr in ("now", "utcnow", "today") and isinstance(func.value, cst.Name | cst.Attribute):
                base = self.pf.code(func.value).split(".")[-1]
                if base == "datetime":
                    return "datetime"
                if base == "date":
                    return "date"
        return UNKNOWN

    def _infer_attribute(self, expr: cst.Attribute, depth: int) -> str:
        attr = expr.attr.value
        if attr in ("pk", "id") or attr.endswith("_id"):
            return JSON
        if attr == "user" and isinstance(expr.value, cst.Name | cst.Attribute):
            # request.user, self.request.user
            tail = self.pf.code(expr.value).split(".")[-1]
            if tail == "request":
                return "model"
        if self._manager_chain(expr) and attr in ("objects",):
            return "queryset"
        names = self._qnames(expr)
        for name in names:
            if name in _SIMPLE_CALLS and _SIMPLE_CALLS[name] == JSON:
                continue
        return UNKNOWN

    def _infer_name(self, name: cst.Name, depth: int) -> str:
        scope = self.pf.metadata[ScopeProvider].get(name)
        if scope is None:
            return UNKNOWN
        line = self._line(name)
        best: Assignment | None = None
        best_line = -1
        for assignment in scope[name.value]:
            if not isinstance(assignment, Assignment):
                continue
            node = assignment.node
            node_line = self._line(node)
            if node_line <= line and node_line > best_line:
                best, best_line = assignment, node_line
        if best is None:
            return UNKNOWN
        node = best.node
        if isinstance(node, cst.Param):
            if node.annotation is not None:
                return self.infer_annotation(node.annotation.annotation, depth + 1)
            return UNKNOWN
        if isinstance(node, cst.ClassDef | cst.FunctionDef | cst.Import | cst.ImportFrom):
            return UNKNOWN
        binding = self._bindings(best).get(id(node))
        if binding is None:
            return UNKNOWN
        kind, first, second = binding
        if kind == "assign":
            return self.infer(first, depth + 1)
        if kind == "ann":
            ann = self.infer_annotation(first, depth + 1)
            if ann != UNKNOWN:
                return ann
            return self.infer(second, depth + 1) if second is not None else UNKNOWN
        if kind == "for":
            iterable = self.infer(first, depth + 1)
            if iterable == "queryset":
                return "model"
            return UNKNOWN
        return UNKNOWN

    def _bindings(self, assignment: Assignment) -> dict[int, tuple[str, cst.BaseExpression, cst.BaseExpression | None]]:
        """Map each simple name target in a scope to what binds it.

        Built once per scope from the scope's own node, instead of keeping a
        parent pointer for every node of every file.
        """
        scope_node: cst.CSTNode = assignment.scope.node  # type: ignore[attr-defined]
        key = id(scope_node)
        cached = self._binding_cache.get(key)
        if cached is not None:
            return cached
        table: dict[int, tuple[str, cst.BaseExpression, cst.BaseExpression | None]] = {}

        class V(cst.CSTVisitor):
            def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
                return node is scope_node

            def visit_ClassDef(self, node: cst.ClassDef) -> bool:
                return node is scope_node

            def visit_Lambda(self, node: cst.Lambda) -> bool:
                return node is scope_node

            def visit_Assign(self, node: cst.Assign) -> None:
                for target in node.targets:
                    if isinstance(target.target, cst.Name):
                        table[id(target.target)] = ("assign", node.value, None)

            def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
                if isinstance(node.target, cst.Name):
                    table[id(node.target)] = ("ann", node.annotation.annotation, node.value)

            def visit_For(self, node: cst.For) -> None:
                if isinstance(node.target, cst.Name):
                    table[id(node.target)] = ("for", node.iter, None)

        scope_node.visit(V())
        self._binding_cache[key] = table
        return table

    def _is_values_call(self, expr: cst.BaseExpression) -> bool:
        current = expr
        while isinstance(current, cst.Call):
            func = current.func
            if isinstance(func, cst.Attribute):
                if func.attr.value in ("values", "values_list"):
                    return True
                current = func.value
            else:
                return False
        return False
