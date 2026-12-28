"""The rule catalogue and the checks that turn an analysis into findings."""

from __future__ import annotations

from dataclasses import dataclass

import libcst as cst

from taskshift.analyze import (
    DROPPABLE_OPTIONS,
    EAGER_NAMES,
    LIMIT_OPTIONS,
    RETRY_OPTIONS,
    SIGNAL_MAP,
    WORKER_OPTIONS,
    Analysis,
    SettingUse,
    Usage,
)
from taskshift.inference import (
    CODE_FOR_TAG,
    SUGGESTION_FOR_TAG,
    TYPE_ERROR_TAGS,
    UNKNOWN,
    Inferrer,
    TypeContext,
    describe,
    is_problem,
)
from taskshift.models import CallSite, Finding, Severity, Span, TaskDef
from taskshift.project import ParsedFile
from taskshift.targets import Target

B, W, I = Severity.BLOCKER, Severity.WARNING, Severity.INFO


@dataclass(frozen=True)
class Rule:
    code: str
    name: str
    severity: Severity  # the usual severity; some findings raise or lower it
    summary: str
    explanation: str
    before: str
    after: str
    fixable: str  # "yes", "no" or "sometimes"


RULES: dict[str, Rule] = {}


def _rule(
    code: str, name: str, severity: Severity, fixable: str, summary: str, explanation: str, before: str, after: str
) -> None:
    RULES[code] = Rule(
        code, name, severity, summary, explanation.strip(), before.strip("\n"), after.strip("\n"), fixable
    )


_rule(
    "TS101",
    "celery-task-decorator",
    I,
    "yes",
    "Celery task decorator that can become @task",
    """
A function decorated with @shared_task, @app.task or @celery.task. Under
django.tasks it is decorated with @task from django.tasks. taskshift fix makes
the change when nothing else on the task needs a person.
""",
    """
from celery import shared_task

@shared_task
def send_welcome(user_id):
    ...
""",
    """
from django.tasks import task

@task
def send_welcome(user_id):
    ...
""",
)
_rule(
    "TS102",
    "queue-and-priority-options",
    I,
    "sometimes",
    "queue= or priority= on the task decorator",
    """
queue= becomes queue_name=. django.tasks only accepts queues listed in the
backend's QUEUES option (["default"] when unset) and raises InvalidTask when the
task is defined otherwise, so the fixer also adds each queue to
TASKS["default"]["QUEUES"]. When TASKS is not a plain dict literal, or the queue
is not a string literal, this needs a person and is reported as a warning.

priority= is not changed automatically. Celery priorities run 0 to 9 (Redis,
where 0 is the highest by default) or 0 to 255 (RabbitMQ, where higher is
sooner). django.tasks priorities run -100 to 100 and larger runs sooner, and the
backend must support priorities at all. Pick the new value by hand.
""",
    """
@shared_task(queue="emails")
def send_welcome(user_id): ...
""",
    """
@task(queue_name="emails")
def send_welcome(user_id): ...
""",
)
_rule(
    "TS103",
    "bound-task",
    I,
    "sometimes",
    "bind=True task",
    """
A bound Celery task receives the task object as self. django.tasks has
takes_context=True instead: the first parameter must be named context and is a
TaskContext with task_result and attempt.

When the task only reads self.request.id or self.request.retries, the fixer
rewrites it: context.task_result.id and context.attempt - 1. Any other use of
self (self.update_state, self.request.hostname, passing self along) needs a
person and is reported as a warning.
""",
    """
@shared_task(bind=True)
def export(self, report_id):
    log.info("job %s", self.request.id)
""",
    """
@task(takes_context=True)
def export(context, report_id):
    log.info("job %s", context.task_result.id)
""",
)
_rule(
    "TS104",
    "retries",
    B,
    "no",
    "Celery retries (autoretry_for, max_retries, self.retry)",
    """
django.tasks has no retries in core. A task that relies on autoretry_for,
retry_backoff, max_retries or self.retry() will run once and fail. Either keep
retries in the task body (a loop with a limit), re-enqueue with run_after from
the task, or use a backend that provides retries.
""",
    """
@shared_task(autoretry_for=(ConnectionError,), max_retries=5)
def sync(account_id): ...
""",
    """
@task
def sync(account_id):
    for attempt in range(5):
        try:
            return _sync(account_id)
        except ConnectionError:
            time.sleep(2 ** attempt)
    raise
""",
)
_rule(
    "TS105",
    "rate-and-time-limits",
    B,
    "no",
    "rate_limit, time_limit or soft_time_limit",
    """
Rate limits and time limits are Celery worker features. django.tasks has no
equivalent, so the limit silently disappears. expires= is reported as a warning:
an expired task is no longer dropped.
""",
    """
@shared_task(rate_limit="10/m", time_limit=60)
def call_api(item_id): ...
""",
    """
# enforce the limit yourself, or keep this task on Celery
""",
)
_rule(
    "TS106",
    "worker-options",
    W,
    "sometimes",
    "Celery worker options with no django.tasks meaning",
    """
Options such as ignore_result, track_started or typing mean nothing to
django.tasks and are dropped by the fixer. Options that change delivery or
encoding (acks_late, reject_on_worker_lost, serializer, compression) need a
person to decide whether the new backend gives the same guarantee.
""",
    """
@shared_task(ignore_result=True, acks_late=True)
def charge(order_id): ...
""",
    """
@task  # check: does the backend give at-least-once delivery?
def charge(order_id): ...
""",
)
_rule(
    "TS107",
    "not-module-level",
    B,
    "no",
    "Task not defined at module level",
    """
django.tasks raises InvalidTask("Task function must be defined at a module
level.") for tasks defined inside a function, a class or a method. Move the
function to module level.
""",
    """
def make_task():
    @shared_task
    def inner(): ...
""",
    """
@task
def inner(): ...
""",
)
_rule(
    "TS108",
    "custom-task-class",
    B,
    "no",
    "Custom Celery Task class",
    """
A base= option or a class derived from celery.Task brings hooks such as
on_failure, on_success, after_return or before_start. django.tasks has no task
classes. Move the hook logic into the task body or a task_finished receiver.
""",
    """
@shared_task(base=LoggedTask)
def import_feed(feed_id): ...
""",
    """
@task
def import_feed(feed_id):
    try:
        ...
    except Exception:
        log_failure(feed_id)
        raise
""",
)
_rule(
    "TS109",
    "explicit-task-name",
    I,
    "sometimes",
    "Explicit name= on the task",
    """
django.tasks identifies a task by its import path, not by a registered name.
The fixer drops name=. Anything outside this code base that sends the task by
its old name (another service, a beat entry, send_task) stops reaching it; that
case is reported as a blocker when taskshift can see it.
""",
    """
@shared_task(name="billing.charge")
def charge(order_id): ...
""",
    """
@task
def charge(order_id): ...
""",
)
_rule(
    "TS201",
    "decimal-argument",
    B,
    "no",
    "Decimal passed to or returned from a task",
    """
django.tasks passes arguments and return values through JSON. A Decimal raises
TypeError when the task is enqueued; as a return value, the task runs and is
then marked FAILED. Pass str(value) and rebuild the Decimal inside the task.
""",
    """
charge.delay(order.id, Decimal("19.99"))
""",
    """
charge.enqueue(order.id, "19.99")  # Decimal(amount) inside the task
""",
)
_rule(
    "TS202",
    "datetime-argument",
    B,
    "no",
    "datetime, date, time or timedelta passed to or returned from a task",
    """
Date and time objects are not JSON. Pass value.isoformat() (or seconds for a
timedelta) and rebuild the value inside the task.
""",
    """
remind.delay(user.id, timezone.now())
""",
    """
remind.enqueue(user.id, timezone.now().isoformat())
""",
)
_rule(
    "TS203",
    "model-argument",
    B,
    "no",
    "Model instance or QuerySet passed to or returned from a task",
    """
Model instances and QuerySets are not JSON. Pass the primary key (or a list of
them) and load the objects inside the task. This also avoids acting on stale
data.
""",
    """
send_receipt.delay(order)
""",
    """
send_receipt.enqueue(order.pk)
""",
)
_rule(
    "TS204",
    "other-non-json-argument",
    B,
    "no",
    "UUID, set, generator or other non-JSON value",
    """
UUIDs, sets, frozensets, generators, complex numbers and instances of your own
classes raise TypeError in django.tasks' JSON handling.
""",
    """
rebuild.delay(uuid4(), {1, 2, 3})
""",
    """
rebuild.enqueue(str(uuid4()), [1, 2, 3])
""",
)
_rule(
    "TS205",
    "type-changing-argument",
    W,
    "no",
    "Tuple or bytes that comes back as another type",
    """
After the JSON round trip a tuple becomes a list and bytes become str. Code
that uses the value as a dict key, compares it with a tuple or calls
bytes-only methods breaks inside the task.
""",
    """
resize.delay(image_id, (800, 600))
""",
    """
resize.enqueue(image_id, [800, 600])  # width, height = size inside the task
""",
)
_rule(
    "TS206",
    "non-string-dict-keys",
    W,
    "no",
    "Dict with non-string keys",
    """
JSON object keys are strings. {1: "a"} comes back as {"1": "a"} from a backend
that stores the payload as JSON, so lookups by int key fail.
""",
    """
tally.delay({1: 10, 2: 20})
""",
    """
tally.enqueue({"1": 10, "2": 20})
""",
)
_rule(
    "TS207",
    "non-json-return",
    B,
    "no",
    "Task returns a value that is not JSON",
    """
django.tasks stores the return value as JSON. A non-JSON return value makes
the task FAILED after its work has already been done. Return plain data or
nothing. Tuples are reported as warnings: they come back as lists.
""",
    """
@shared_task
def create_invoice(order_id):
    return Invoice.objects.create(order_id=order_id)
""",
    """
@task
def create_invoice(order_id):
    return Invoice.objects.create(order_id=order_id).pk
""",
)
_rule(
    "TS208",
    "unknown-argument-type",
    I,
    "no",
    "Argument type could not be worked out (strict mode only)",
    """
Reported only with --strict. taskshift could not tell whether the value is
JSON. Check it by hand or make it explicit (an annotation, str(), .pk).
""",
    """
notify.delay(payload)
""",
    """
notify.enqueue(payload)  # payload: dict[str, str]
""",
)
_rule(
    "TS301",
    "delay-call",
    I,
    "yes",
    ".delay(...) call",
    """
task.delay(*args, **kwargs) becomes task.enqueue(*args, **kwargs).
""",
    """
send_welcome.delay(user.pk)
""",
    """
send_welcome.enqueue(user.pk)
""",
)
_rule(
    "TS302",
    "apply-async-call",
    I,
    "sometimes",
    ".apply_async(...) call",
    """
apply_async(args=..., kwargs=..., queue=..., countdown=..., eta=...) becomes
using(queue_name=..., run_after=...).enqueue(*args, **kwargs). Options with no
equivalent (expires, retry, retry_policy, headers, serializer, routing_key,
task_id, priority...) need a person and are reported as warnings.
""",
    """
send_report.apply_async(args=(report.pk,), queue="reports", countdown=60)
""",
    """
send_report.using(
    queue_name="reports", run_after=timezone.now() + timedelta(seconds=60)
).enqueue(report.pk)
""",
)
_rule(
    "TS303",
    "deferred-run",
    I,
    "sometimes",
    "countdown= or eta= (deferred run)",
    """
countdown= and eta= become run_after=, which must be an aware datetime when
USE_TZ is on. The target backend must support deferred runs
(supports_defer); if it does not, this is a blocker.
""",
    """
remind.apply_async((user.pk,), eta=tomorrow_9am)
""",
    """
remind.using(run_after=tomorrow_9am).enqueue(user.pk)
""",
)
_rule(
    "TS304",
    "canvas",
    B,
    "no",
    "Celery canvas: signatures, chain, group, chord, link",
    """
.s(), .si(), chain, group, chord, map, starmap, chunks and link= callbacks
have no django.tasks equivalent. Replace the workflow by having each task
enqueue the next one, or keep the workflow on Celery.
""",
    """
chain(fetch.s(url), parse.s(), store.s()).delay()
""",
    """
@task
def fetch(url):
    parse.enqueue(download(url))
""",
)
_rule(
    "TS305",
    "async-result",
    W,
    "no",
    "AsyncResult, result.get(), result.state",
    """
Celery's AsyncResult becomes django.tasks' TaskResult: refresh(), status,
return_value, and task.get_result(id) to look one up later. There is no
blocking .get(). If the target backend cannot look results up
(supports_get_result), this is a blocker.
""",
    """
result = export.delay(report.pk)
return result.get(timeout=30)
""",
    """
result = export.enqueue(report.pk)
# poll: result.refresh(); result.status; result.return_value
""",
)
_rule(
    "TS306",
    "send-task",
    B,
    "no",
    'app.send_task("name") string dispatch',
    """
send_task dispatches a task by registered name, often one defined in another
service. django.tasks has no name registry. Import the task and enqueue it, or
keep this path on Celery.
""",
    """
app.send_task("billing.charge", args=[order.pk])
""",
    """
from billing.tasks import charge
charge.enqueue(order.pk)
""",
)
_rule(
    "TS307",
    "direct-call",
    I,
    "yes",
    "Task called like a function",
    """
A Celery task can be called directly and runs in the current process. A
django.tasks Task object is not callable: calling it raises TypeError. The
fixer changes task(...) to task.call(...). For .apply(), use .call() and adapt
the code that read the EagerResult. A bound task called directly is a warning:
.call() passes no context to a takes_context=True task.
""",
    """
send_welcome(user.pk)  # runs now, in this process
""",
    """
send_welcome.call(user.pk)
""",
)
_rule(
    "TS308",
    "enqueue-in-on-commit",
    I,
    "no",
    "Task enqueued inside transaction.on_commit",
    """
Informational. The call keeps its on_commit wrapper, which is still the right
way to make sure the task does not run before the transaction commits.
""",
    """
transaction.on_commit(lambda: send_receipt.delay(order.pk))
""",
    """
transaction.on_commit(lambda: send_receipt.enqueue(order.pk))
""",
)
_rule(
    "TS401",
    "tasks-setting",
    W,
    "sometimes",
    "TASKS setting missing or pointing at a development backend",
    """
Without a TASKS setting django.tasks uses ImmediateBackend, which runs every
task inline, inside the web request, with no worker. The fixer adds a TASKS
block for the chosen target to the main settings module. A non-test settings
module that sets ImmediateBackend or DummyBackend is also reported.
""",
    """
# settings.py has no TASKS
""",
    """
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
""",
)
_rule(
    "TS402",
    "periodic-tasks",
    B,
    "no",
    "Celery beat schedule or django-celery-beat",
    """
django.tasks has no scheduler. Each periodic task listed here needs another
trigger: cron or a systemd timer calling a management command, or a scheduler
package for django.tasks.
""",
    """
CELERY_BEAT_SCHEDULE = {"nightly": {"task": "reports.tasks.nightly", "schedule": crontab(hour=2)}}
""",
    """
# 0 2 * * * python manage.py run_nightly_report
""",
)
_rule(
    "TS403",
    "celery-signals",
    W,
    "no",
    "Celery signal receiver",
    """
Celery signals do not fire for django.tasks. django.tasks sends task_enqueued,
task_started and task_finished (django.tasks.signals). Worker and beat signals
have no equivalent.
""",
    """
@task_failure.connect
def report(sender=None, exception=None, **kw): ...
""",
    """
from django.tasks.signals import task_finished

@receiver(task_finished)
def report(sender, task_result, **kw):
    if task_result.status == "FAILED": ...
""",
)
_rule(
    "TS404",
    "task-routes",
    W,
    "no",
    "task_routes / CELERY_TASK_ROUTES",
    """
Routing moves onto the task: give each task queue_name= on @task (or
.using(queue_name=...) per call) and list the queues in the backend's QUEUES.
""",
    """
CELERY_TASK_ROUTES = {"reports.tasks.*": {"queue": "reports"}}
""",
    """
@task(queue_name="reports")
def nightly(): ...
""",
)
_rule(
    "TS405",
    "celery-leftovers",
    I,
    "no",
    "Celery app, results app or beat app left in the project",
    """
Informational. Once no task uses Celery, remove the Celery app module, the
CELERY_* settings, django_celery_results / django_celery_beat and their
tables, and the worker and beat processes.
""",
    """
app = Celery("proj")
""",
    """
# deleted once nothing imports it
""",
)
_rule(
    "TS501",
    "eager-mode",
    W,
    "sometimes",
    "Celery eager mode in tests",
    """
CELERY_TASK_ALWAYS_EAGER does nothing for django.tasks. Tests that relied on it
need TASKS pointing at ImmediateBackend (run tasks inline) or DummyBackend
(record them without running). When it moves tasks, the fixer adds such a TASKS
setting next to the eager one, in test settings modules and in
override_settings(...), and keeps the eager setting for any task still on
Celery.
""",
    """
@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
def test_signup(self): ...
""",
    """
@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}},
)
def test_signup(self): ...
""",
)
_rule(
    "TS502",
    "mocked-task-method",
    W,
    "no",
    "Mock of task.delay / task.apply_async",
    """
django.tasks Task objects are frozen dataclasses, so patch("app.tasks.send.enqueue")
fails. Use DummyBackend in the test and assert on the recorded results, or
patch the task name where the code under test looks it up.
""",
    """
@patch("shop.tasks.send_receipt.delay")
def test_checkout(self, delay): ...
""",
    """
@override_settings(TASKS={"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}})
def test_checkout(self):
    ...
    assert default_task_backend.results
""",
)
_rule(
    "TS503",
    "celery-test-fixtures",
    I,
    "no",
    "Celery pytest fixtures or test helpers",
    """
Informational. celery_app, celery_worker and celery.contrib.testing helpers
start a Celery worker; tests for django.tasks use ImmediateBackend or
DummyBackend instead.
""",
    """
def test_export(celery_worker): ...
""",
    """
@override_settings(TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}})
def test_export(): ...
""",
)

APPLY_ASYNC_FIXABLE = {"args", "kwargs", "queue", "countdown", "eta"}
APPLY_ASYNC_CALLBACKS = {"link", "link_error"}
CANVAS_METHODS = {"s", "si", "signature", "subtask", "map", "starmap", "chunks"}
CELERY_FIXTURES = {
    "celery_app",
    "celery_worker",
    "celery_session_app",
    "celery_session_worker",
    "celery_config",
    "celery_parameters",
    "celery_includes",
    "celery_enable_logging",
}


class Checker:
    def __init__(self, analysis: Analysis, target: Target, strict: bool = False) -> None:
        self.a = analysis
        self.target = target
        self.strict = strict
        self.findings: list[Finding] = []
        self.ctx = TypeContext(models=analysis.models, classes=analysis.classes)
        self._inferrers: dict[int, Inferrer] = {}
        self._sent_names: set[str] = {u.detail for u in analysis.usages if u.kind == "send_task"}
        # Fixable findings that need a queue added to TASKS QUEUES; downgraded
        # at the end if the TASKS setting cannot be edited.
        self._queue_findings: list[Finding] = []
        # Celery registers a task under name= if given, else under its import path.
        self._by_celery_name: dict[str, str] = {}
        for qname, t in analysis.tasks.items():
            self._by_celery_name[qname] = qname
            explicit = t.options.get("name")
            if isinstance(explicit, cst.SimpleString) and isinstance(explicit.evaluated_value, str):
                self._by_celery_name[explicit.evaluated_value] = qname

    def task_by_celery_name(self, name: str | None) -> str | None:
        if not name:
            return None
        found = self._by_celery_name.get(name)
        if found is None:
            resolved = self.a.resolve(name)
            found = resolved if resolved in self.a.tasks else None
        return found

    # -- helpers --------------------------------------------------------------

    def inferrer(self, pf: ParsedFile) -> Inferrer:
        key = id(pf)
        if key not in self._inferrers:
            self._inferrers[key] = Inferrer(pf, self.ctx)
        return self._inferrers[key]

    def add(
        self,
        code: str,
        message: str,
        pf: ParsedFile | None,
        node: cst.CSTNode | None,
        *,
        severity: Severity | None = None,
        task: str | None = None,
        fixable: bool = False,
        suggestion: str | None = None,
        path: str | None = None,
        span: Span | None = None,
    ) -> Finding:
        if span is None:
            span = pf.span(node) if pf is not None and node is not None else Span(1, 1, 1, 1)
        if path is None:
            path = pf.source.relpath if pf is not None else "."
        finding = Finding(
            code=code,
            severity=severity or RULES[code].severity,
            message=message,
            path=path,
            span=span,
            task=task,
            fixable=fixable,
            suggestion=suggestion,
        )
        self.findings.append(finding)
        return finding

    def run(self) -> list[Finding]:
        for task in self.a.tasks.values():
            self.check_definition(task)
        for site in self.a.calls:
            self.check_call(site)
        self.check_usages()
        self.check_settings()
        self.check_test_fixtures()
        if self._queue_findings and not self.queues_editable():
            for f in self._queue_findings:
                f.severity = W
                f.fixable = False
                f.message += " (TASKS is not a plain dict literal, so taskshift cannot add the queue to QUEUES)"
        self.findings.sort(key=Finding.sort_key)
        return self.findings

    def queues_editable(self) -> bool:
        """Whether taskshift fix can make TASKS QUEUES list a new queue."""
        production = [u for u in self.a.tasks_settings if not u.pf.source.is_test_settings]
        if not production:
            return main_settings_file(self.a) is not None  # the fixer writes TASKS itself
        return all(isinstance(u.value, cst.Dict) for u in production)

    # -- definitions ----------------------------------------------------------

    def check_definition(self, task: TaskDef) -> None:
        pf = self.a.task_files[task.qualname]
        name = task.qualname
        if not task.migrated:
            self._check_celery_definition(task, pf)
        self._check_signature(task, pf)
        self._check_returns(task, pf)
        if task.is_async and not self.target.supports_async_task:
            self.add(
                "TS107",
                f"async task {task.name}: the {self.target.name} target does not run async tasks",
                pf,
                task.func.name,
                task=name,
            )

    def _check_celery_definition(self, task: TaskDef, pf: ParsedFile) -> None:
        name = task.qualname
        dec = task.decorator
        self.add("TS101", f"Celery task {task.name}: use @task from django.tasks", pf, dec, task=name, fixable=True)
        if not task.module_level:
            self.add("TS107", f"task {task.name} is not defined at module level", pf, task.func.name, task=name)
        handled = {"bind", "queue", "priority", "name", "base"}
        for key, value in task.options.items():
            if key == "queue":
                literal = _literal_str(value)
                if literal is None:
                    self.add(
                        "TS102",
                        f"queue={pf.code(value)} is not a string literal: django.tasks only accepts queues "
                        "listed in TASKS QUEUES, so add it there by hand",
                        pf,
                        value,
                        severity=W,
                        task=name,
                    )
                else:
                    finding = self.add(
                        "TS102",
                        f"queue={pf.code(value)} becomes queue_name=; taskshift fix also lists it in TASKS QUEUES",
                        pf,
                        value,
                        task=name,
                        fixable=True,
                    )
                    if literal != "default":
                        self._queue_findings.append(finding)
            elif key == "priority":
                if not self.target.supports_priority:
                    self.add(
                        "TS102",
                        f"priority= on {task.name}: the {self.target.name} target does not support priorities",
                        pf,
                        value,
                        severity=B,
                        task=name,
                    )
                else:
                    self.add(
                        "TS102",
                        f"priority={pf.code(value)} on {task.name}: Celery and django.tasks priority scales differ (-100..100, larger runs sooner); choose the value by hand",
                        pf,
                        value,
                        severity=W,
                        task=name,
                    )
            elif key == "name":
                literal = _literal_str(value)
                if literal is not None and literal in self._sent_names:
                    self.add(
                        "TS109",
                        f"task {task.name} is dispatched by name {literal!r} with send_task, which django.tasks cannot do",
                        pf,
                        value,
                        severity=B,
                        task=name,
                    )
                else:
                    self.add(
                        "TS109",
                        f"name={pf.code(value)} is dropped: django.tasks finds tasks by import path; anything sending this task by name stops reaching it",
                        pf,
                        value,
                        task=name,
                        fixable=True,
                    )
            elif key == "base":
                self.add(
                    "TS108",
                    f"base={pf.code(value)}: custom Task classes have no django.tasks equivalent",
                    pf,
                    value,
                    task=name,
                )
            elif key in RETRY_OPTIONS:
                self.add("TS104", f"{key}= on {task.name}: django.tasks has no retries", pf, value, task=name)
            elif key in LIMIT_OPTIONS:
                if key == "expires":
                    self.add(
                        "TS105",
                        f"expires= on {task.name}: expired tasks are no longer dropped",
                        pf,
                        value,
                        severity=W,
                        task=name,
                    )
                else:
                    self.add(
                        "TS105",
                        f"{key}= on {task.name}: django.tasks has no {key.replace('_', ' ')}",
                        pf,
                        value,
                        task=name,
                    )
            elif key in DROPPABLE_OPTIONS:
                self.add(
                    "TS106",
                    f"{key}= has no meaning for django.tasks and is dropped",
                    pf,
                    value,
                    severity=I,
                    task=name,
                    fixable=True,
                )
            elif key in WORKER_OPTIONS:
                self.add(
                    "TS106",
                    f"{key}= on {task.name}: check whether the {self.target.name} backend gives the same behaviour",
                    pf,
                    value,
                    task=name,
                )
            elif key not in handled:
                self.add("TS106", f"{key}= on {task.name} is not a django.tasks option", pf, value, task=name)
        if task.bound:
            self._check_bound(task, pf)

    def _check_bound(self, task: TaskDef, pf: ParsedFile) -> None:
        name = task.qualname
        bind = task.options["bind"]
        uses = task.self_uses
        if "retry" in uses:
            self.add("TS104", f"{task.name} calls self.retry(): django.tasks has no retries", pf, bind, task=name)
        simple = {"request.id", "request.retries"}
        other = sorted(u for u in uses if u not in simple and u != "retry")
        if task.self_escapes or other:
            what = ", ".join(f"self.{u}" for u in other) or "self passed along"
            self.add(
                "TS103",
                f"bound task {task.name} uses {what}; under takes_context=True only context.task_result and context.attempt exist",
                pf,
                bind,
                severity=W,
                task=name,
            )
        elif "retry" not in uses:
            self.add(
                "TS103",
                "bind=True becomes takes_context=True with a first parameter named context",
                pf,
                bind,
                task=name,
                fixable=True,
            )

    def _check_signature(self, task: TaskDef, pf: ParsedFile) -> None:
        inf = self.inferrer(pf)
        params = task.params[1:] if task.bound or task.options.get("takes_context") else task.params
        for param in params:
            if param.annotation is None:
                continue
            tag = inf.infer_annotation(param.annotation)
            if is_problem(tag):
                # The annotation is a strong hint, not proof: callers may pass
                # a str despite it. A warning, so a person checks the callers.
                self.add(
                    CODE_FOR_TAG[tag],
                    f"parameter {param.name} of {task.name} is annotated {pf.code(param.annotation)}: callers passing a {describe(tag)} will fail, since it does not survive JSON",
                    pf,
                    param.annotation,
                    severity=W,
                    task=task.qualname,
                    suggestion=SUGGESTION_FOR_TAG[tag],
                )

    def _check_returns(self, task: TaskDef, pf: ParsedFile) -> None:
        inf = self.inferrer(pf)
        func = task.func
        if func.returns is not None:
            tag = inf.infer_annotation(func.returns.annotation)
            if is_problem(tag) and tag != "generator":
                self.add(
                    "TS207",
                    f"{task.name} is annotated to return {pf.code(func.returns.annotation)}: {describe(tag)} is not JSON",
                    pf,
                    func.returns.annotation,
                    severity=self._severity_for(tag),
                    task=task.qualname,
                    suggestion=SUGGESTION_FOR_TAG[tag],
                )
                return
        for ret in _returns(func):
            if ret.value is None:
                continue
            tag = inf.infer(ret.value)
            if is_problem(tag):
                self.add(
                    "TS207",
                    f"{task.name} returns a {describe(tag)}: the return value is stored as JSON",
                    pf,
                    ret.value,
                    severity=self._severity_for(tag),
                    task=task.qualname,
                    suggestion=SUGGESTION_FOR_TAG[tag],
                )

    @staticmethod
    def _severity_for(tag: str) -> Severity:
        return B if tag in TYPE_ERROR_TAGS else W

    # -- call sites -----------------------------------------------------------

    def check_call(self, site: CallSite) -> None:
        pf = self.a.file_for_call(site)
        task = self.a.tasks[site.task]
        call = site.call
        name = site.task
        method = site.method
        if method in ("delay", "apply_async", "s", "si", "enqueue", "aenqueue", "direct"):
            self._check_arguments(site, pf)
        if task.migrated:
            return
        if method == "delay":
            self.add(
                "TS301", f"{task.name}.delay() becomes {task.name}.enqueue()", pf, call.func, task=name, fixable=True
            )
        elif method == "apply_async":
            self._check_apply_async(site, pf, task)
        elif method in CANVAS_METHODS:
            self.add(
                "TS304",
                f"{task.name}.{method}() builds a Celery signature; django.tasks has no canvas",
                pf,
                call.func,
                task=name,
            )
        elif method == "apply":
            self.add(
                "TS307",
                f"{task.name}.apply() runs the task locally; use {task.name}.call() and adapt code that reads the EagerResult",
                pf,
                call.func,
                severity=W,
                task=name,
            )
        elif method == "direct" and task.bound:
            self.add(
                "TS307",
                f"{task.name}(...) calls a bound task directly; under takes_context=True, {task.name}.call(...) "
                "passes no context, so call the function body some other way",
                pf,
                call.func,
                severity=W,
                task=name,
            )
        elif method == "direct":
            self.add(
                "TS307",
                f"{task.name}(...) calls the task directly; a django.tasks Task is not callable, use {task.name}.call(...)",
                pf,
                call.func,
                task=name,
                fixable=True,
            )
        if site.in_on_commit and method in ("delay", "apply_async"):
            self.add(
                "TS308",
                f"{task.name} is enqueued inside transaction.on_commit; the wrapper is kept",
                pf,
                call.func,
                task=name,
            )

    def _check_apply_async(self, site: CallSite, pf: ParsedFile, task: TaskDef) -> None:
        call = site.call
        name = site.task
        positional = [a for a in call.args if a.keyword is None]
        keywords = {a.keyword.value: a for a in call.args if a.keyword is not None}
        problems: list[str] = []
        if any(a.star for a in call.args):
            problems.append("*args/**kwargs passed to apply_async")
        if len(positional) > 2:
            problems.append("more than two positional arguments")
        queue_findings: list[cst.Arg] = []
        for key, arg in keywords.items():
            if key == "queue":
                literal = _literal_str(arg.value)
                if literal is None:
                    problems.append("queue= that is not a string literal")
                elif literal != "default":
                    queue_findings.append(arg)
                continue
            if key in APPLY_ASYNC_FIXABLE:
                continue
            if key in APPLY_ASYNC_CALLBACKS:
                self.add(
                    "TS304",
                    f"{key}= callback on {task.name}.apply_async(): django.tasks has no callbacks",
                    pf,
                    arg,
                    task=name,
                )
                problems.append(f"{key}=")
            elif key == "priority":
                if self.target.supports_priority:
                    self.add(
                        "TS302",
                        f"priority= in {task.name}.apply_async(): priority scales differ; set .using(priority=...) by hand",
                        pf,
                        arg,
                        severity=W,
                        task=name,
                    )
                else:
                    self.add(
                        "TS302",
                        f"priority= in {task.name}.apply_async(): the {self.target.name} target does not support priorities",
                        pf,
                        arg,
                        severity=B,
                        task=name,
                    )
                problems.append("priority=")
            else:
                self.add(
                    "TS302",
                    f"{key}= in {task.name}.apply_async() has no django.tasks equivalent",
                    pf,
                    arg,
                    severity=W,
                    task=name,
                )
                problems.append(f"{key}=")
        for key in ("countdown", "eta"):
            if key in keywords:
                arg = keywords[key]
                if not self.target.supports_defer:
                    self.add(
                        "TS303",
                        f"{key}= in {task.name}.apply_async(): the {self.target.name} target cannot defer tasks",
                        pf,
                        arg,
                        severity=B,
                        task=name,
                    )
                else:
                    self.add(
                        "TS303",
                        f"{key}= becomes run_after= (an aware datetime)",
                        pf,
                        arg,
                        task=name,
                        fixable=not problems,
                    )
        fixable = not problems
        summary = self.add(
            "TS302",
            f"{task.name}.apply_async() becomes {task.name}.using(...).enqueue(...)"
            if fixable
            else f"{task.name}.apply_async() needs a person: {', '.join(dict.fromkeys(problems))}",
            pf,
            call.func,
            severity=I if fixable else W,
            task=name,
            fixable=fixable,
        )
        if fixable and queue_findings:
            self._queue_findings.append(summary)

    def _check_arguments(self, site: CallSite, pf: ParsedFile) -> None:
        inf = self.inferrer(pf)
        task = self.a.tasks[site.task]
        values: list[cst.BaseExpression] = []
        call = site.call
        if site.method == "apply_async":
            positional = [a for a in call.args if a.keyword is None and not a.star]
            keywords = {a.keyword.value: a.value for a in call.args if a.keyword is not None}
            args_expr = keywords.get("args", positional[0].value if positional else None)
            kwargs_expr = keywords.get("kwargs", positional[1].value if len(positional) > 1 else None)
            if isinstance(args_expr, cst.Tuple | cst.List):
                values.extend(e.value for e in args_expr.elements if not isinstance(e, cst.StarredElement))
            elif args_expr is not None and not isinstance(args_expr, cst.Name):
                values.append(args_expr)
            if isinstance(kwargs_expr, cst.Dict):
                values.extend(e.value for e in kwargs_expr.elements if isinstance(e, cst.DictElement))
        else:
            values.extend(a.value for a in call.args if not a.star)
        if site.method == "direct":
            return  # a direct call runs in-process and serialises nothing
        for value in values:
            tag = inf.infer(value)
            if is_problem(tag):
                self.add(
                    CODE_FOR_TAG[tag],
                    f"{describe(tag)} passed to {task.name}: {pf.code(value)}",
                    pf,
                    value,
                    severity=self._severity_for(tag),
                    task=site.task,
                    suggestion=SUGGESTION_FOR_TAG[tag],
                )
            elif tag == UNKNOWN and self.strict:
                self.add(
                    "TS208",
                    f"could not tell whether {pf.code(value)} passed to {task.name} is JSON",
                    pf,
                    value,
                    task=site.task,
                )

    # -- other usage ----------------------------------------------------------

    def check_usages(self) -> None:
        for use in self.a.usages:
            self.check_usage(use)
        self.check_apps()

    def check_usage(self, use: Usage) -> None:
        pf = use.pf
        if use.kind == "canvas":
            self.add("TS304", f"Celery {use.detail}() has no django.tasks equivalent", pf, use.node)
        elif use.kind == "send_task":
            detail = f" {use.detail!r}" if use.detail else ""
            self.add(
                "TS306",
                f"send_task{detail} dispatches by name; import the task and enqueue it",
                pf,
                use.node,
                task=self.task_by_celery_name(use.detail),
            )
        elif use.kind in ("async_result", "result_use"):
            sev = W if self.target.supports_get_result else B
            if use.kind == "async_result":
                msg = f"Celery {use.detail} becomes TaskResult / task.get_result(id)"
            elif use.detail == "get":
                msg = "result.get() blocks for the result; django.tasks has no blocking get: poll result.refresh() and result.status"
            else:
                msg = f"result.{use.detail} is Celery's AsyncResult API; django.tasks' TaskResult has status, return_value, errors, refresh()"
            if not self.target.supports_get_result:
                msg += f" (the {self.target.name} target cannot look results up)"
            self.add("TS305", msg, pf, use.node, severity=sev, task=use.task)
        elif use.kind == "signal":
            mapped = SIGNAL_MAP.get(use.detail)
            suggestion = f"use django.tasks.signals.{mapped}" if mapped else None
            msg = f"Celery signal {use.detail} does not fire for django.tasks"
            msg += f"; nearest: {mapped}" if mapped else "; no equivalent"
            self.add("TS403", msg, pf, use.node, suggestion=suggestion)
        elif use.kind == "periodic":
            what = f" for {self.a.tasks[use.task].name}" if use.task else ""
            self.add(
                "TS402",
                f"add_periodic_task(){what} schedules with Celery beat; django.tasks has no scheduler",
                pf,
                use.node,
                task=use.task,
            )
        elif use.kind == "class_task":
            self.add(
                "TS108",
                f"class {use.detail} derives from celery.Task; django.tasks has no task classes",
                pf,
                use.node,
            )
        elif use.kind == "patch":
            self.add(
                "TS502",
                f"mock of {use.detail}: Task objects are frozen, so patching enqueue fails; use DummyBackend",
                pf,
                use.node,
                task=use.task,
            )

    def check_apps(self) -> None:
        for app in sorted(self.a.apps):
            module, _, var = app.rpartition(".")
            app_file = next((f for f in self.a.project.files if f.source.module == module), None)
            if app_file is None:
                continue
            node = _find_assign(app_file.tree, var)
            if node is not None:
                self.add("TS405", f"Celery app {var} in {module}: remove it once no task uses Celery", app_file, node)

    # -- settings ---------------------------------------------------------------

    def check_settings(self) -> None:
        for use in self.a.settings:
            self.check_setting(use)
        for pf, node, app in self.a.installed_apps:
            if app.startswith("django_celery_beat"):
                self.add(
                    "TS402", "django_celery_beat is installed: its periodic tasks need another scheduler", pf, node
                )
            else:
                self.add("TS405", f"{app} is installed: remove it with its tables once Celery is gone", pf, node)
        self._tasks_setting(bool(self.a.tasks))

    def check_setting(self, use: SettingUse) -> None:
        name = use.name
        if name in EAGER_NAMES:
            self._eager(use)
        elif name in ("CELERY_BEAT_SCHEDULE", "CELERYBEAT_SCHEDULE", "beat_schedule"):
            self._beat(use)
        else:
            self.add(
                "TS404",
                f"{name}: routing moves to queue_name= on each task and the backend's QUEUES",
                use.pf,
                use.node,
            )

    def _eager(self, use: SettingUse) -> None:
        pf = use.pf
        fixable = False
        if use.form == "keyword":
            already = use.call is not None and any(
                a.keyword is not None and a.keyword.value == "TASKS" for a in use.call.args
            )
            fixable = (
                use.name in ("CELERY_TASK_ALWAYS_EAGER", "CELERY_ALWAYS_EAGER") and _is_true(use.value) and not already
            )
        elif use.form == "module" and pf.source.is_test_settings:
            has_tasks = any(s.pf is pf for s in self.a.tasks_settings)
            fixable = (
                use.name in ("CELERY_TASK_ALWAYS_EAGER", "CELERY_ALWAYS_EAGER")
                and _is_true(use.value)
                and not has_tasks
            )
        elif use.name in (
            "CELERY_TASK_EAGER_PROPAGATES",
            "CELERY_EAGER_PROPAGATES_EXCEPTIONS",
            "task_eager_propagates",
        ) and use.form in ("module", "keyword"):
            fixable = False
        self.add(
            "TS501",
            f"{use.name} does nothing for django.tasks; use TASKS with ImmediateBackend (or DummyBackend) in tests",
            pf,
            use.node,
            fixable=fixable,
        )

    def _beat(self, use: SettingUse) -> None:
        value = use.value
        entries = []
        if isinstance(value, cst.Dict):
            for el in value.elements:
                if not isinstance(el, cst.DictElement):
                    continue
                raw = el.key.evaluated_value if isinstance(el.key, cst.SimpleString) else None
                key = raw if isinstance(raw, str) else use.pf.code(el.key)
                task_name: str | None = None
                if isinstance(el.value, cst.Dict):
                    for inner in el.value.elements:
                        if (
                            isinstance(inner, cst.DictElement)
                            and isinstance(inner.key, cst.SimpleString)
                            and inner.key.evaluated_value == "task"
                            and isinstance(inner.value, cst.SimpleString)
                            and isinstance(inner.value.evaluated_value, str)
                        ):
                            task_name = inner.value.evaluated_value
                entries.append((el, key, task_name))
        if not entries:
            self.add("TS402", f"{use.name}: periodic tasks need another scheduler", use.pf, use.node)
            return
        for el, key, task_name in entries:
            what = f" ({task_name})" if task_name else ""
            self.add(
                "TS402",
                f"periodic task {key!r}{what} runs from Celery beat; it needs another scheduler",
                use.pf,
                el,
                task=self.task_by_celery_name(task_name),
            )

    def _tasks_setting(self, has_tasks: bool) -> None:
        if not has_tasks:
            return
        dev_backends = ("ImmediateBackend", "DummyBackend")
        configured = False
        for use in self.a.tasks_settings:
            configured = True
            code = use.pf.code(use.value) if use.value is not None else ""
            if any(b in code for b in dev_backends) and not use.pf.source.is_test_settings:
                self.add(
                    "TS401",
                    "TASKS uses a development backend in a non-test settings module; tasks would run inline or not at all",
                    use.pf,
                    use.node,
                )
        if configured:
            return
        main = main_settings_file(self.a)
        if main is not None:
            self.add(
                "TS401",
                f"no TASKS setting: django.tasks would run every task inline in the request; add one for the {self.target.name} backend",
                main,
                None,
                fixable=True,
                span=Span(1, 1, 1, 1),
            )
        else:
            first = next(iter(self.a.tasks.values()))
            self.add(
                "TS401",
                "no TASKS setting found in any settings module",
                None,
                None,
                path=first.path,
                span=Span(1, 1, 1, 1),
            )

    # -- tests --------------------------------------------------------------------

    def check_test_fixtures(self) -> None:
        for pf in self.a.project.files:
            self.check_fixtures(pf)

    def check_fixtures(self, pf: ParsedFile) -> None:
        if not pf.source.is_test:
            return
        for node, what in _celery_fixtures(pf):
            self.add("TS503", f"{what} starts a Celery worker or app in tests", pf, node)

    # -- streaming ------------------------------------------------------------------

    def consume(self, pf: ParsedFile, calls: list[CallSite], usages: list[Usage], settings: list[SettingUse]) -> None:
        """Check one file's call sites and usages now, so the file can be released.

        Used for files that define no task and hold no settings: everything a
        finding needs from them is turned into findings (plain data) here.
        """
        for use in usages:
            if use.kind == "send_task":
                self._sent_names.add(use.detail)
        for site in calls:
            self.check_call(site)
        for use in usages:
            self.check_usage(use)
        for setting in settings:
            self.check_setting(setting)
        self.check_fixtures(pf)
        self._inferrers.pop(id(pf), None)  # it holds the file; let it go


def main_settings_file(analysis: Analysis) -> ParsedFile | None:
    """The settings module a TASKS block should go into."""
    candidates = [pf for pf in analysis.settings_files if not pf.source.is_test_settings]
    if not candidates:
        return None

    def rank(pf: ParsedFile) -> tuple[int, int, str]:
        name = pf.source.relpath.rsplit("/", 1)[-1]
        order = {"base.py": 0, "common.py": 1, "settings.py": 2, "__init__.py": 3, "defaults.py": 4}
        has_apps = 0 if "INSTALLED_APPS" in pf.source.text else 1
        return (has_apps, order.get(name, 5), pf.source.relpath)

    return sorted(candidates, key=rank)[0]


def _literal_str(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.SimpleString | cst.ConcatenatedString):
        value = node.evaluated_value
        return value if isinstance(value, str) else None
    return None


def _is_true(node: cst.BaseExpression | None) -> bool:
    return isinstance(node, cst.Name) and node.value == "True"


def _returns(func: cst.FunctionDef) -> list[cst.Return]:
    found: list[cst.Return] = []

    class V(cst.CSTVisitor):
        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            return node is func

        def visit_Lambda(self, node: cst.Lambda) -> bool:
            return False

        def visit_ClassDef(self, node: cst.ClassDef) -> bool:
            return False

        def visit_Return(self, node: cst.Return) -> None:
            found.append(node)

    func.visit(V())
    return found


def _find_assign(tree: cst.Module, var: str) -> cst.CSTNode | None:
    for stmt in tree.body:
        if isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                if isinstance(small, cst.Assign):
                    for t in small.targets:
                        if isinstance(t.target, cst.Name) and t.target.value == var:
                            return small
    return None


def _celery_fixtures(pf: ParsedFile) -> list[tuple[cst.CSTNode, str]]:
    found: list[tuple[cst.CSTNode, str]] = []

    class V(cst.CSTVisitor):
        def visit_Param(self, node: cst.Param) -> None:
            if node.name.value in CELERY_FIXTURES:
                found.append((node, f"fixture {node.name.value}"))

        def visit_SimpleString(self, node: cst.SimpleString) -> None:
            value = node.evaluated_value
            if value == "celery.contrib.pytest":
                found.append((node, "the celery.contrib.pytest plugin"))

        def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
            module = pf.code(node.module) if node.module else ""
            if module.startswith("celery.contrib.testing"):
                found.append((node, f"{module}"))

    pf.tree.visit(V())
    return found


def check(analysis: Analysis, target: Target, strict: bool = False) -> list[Finding]:
    return Checker(analysis, target, strict).run()
