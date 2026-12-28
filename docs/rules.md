# Rules

Every rule taskshift reports. Severity is the usual one; some findings are raised or
lowered depending on the target backend (see `taskshift targets`).

- **blocker**: the task cannot move without a design change.
- **warning**: the task can move, but a person must check or change something.
- **info**: a mechanical change, usually one `taskshift fix` makes.

| Code | Name | Severity | Auto-fix | Summary |
|---|---|---|---|---|
| [TS101](#ts101) | celery-task-decorator | info | yes | Celery task decorator that can become @task |
| [TS102](#ts102) | queue-and-priority-options | info | sometimes | queue= or priority= on the task decorator |
| [TS103](#ts103) | bound-task | info | sometimes | bind=True task |
| [TS104](#ts104) | retries | blocker | no | Celery retries (autoretry_for, max_retries, self.retry) |
| [TS105](#ts105) | rate-and-time-limits | blocker | no | rate_limit, time_limit or soft_time_limit |
| [TS106](#ts106) | worker-options | warning | sometimes | Celery worker options with no django.tasks meaning |
| [TS107](#ts107) | not-module-level | blocker | no | Task not defined at module level |
| [TS108](#ts108) | custom-task-class | blocker | no | Custom Celery Task class |
| [TS109](#ts109) | explicit-task-name | info | sometimes | Explicit name= on the task |
| [TS201](#ts201) | decimal-argument | blocker | no | Decimal passed to or returned from a task |
| [TS202](#ts202) | datetime-argument | blocker | no | datetime, date, time or timedelta passed to or returned from a task |
| [TS203](#ts203) | model-argument | blocker | no | Model instance or QuerySet passed to or returned from a task |
| [TS204](#ts204) | other-non-json-argument | blocker | no | UUID, set, generator or other non-JSON value |
| [TS205](#ts205) | type-changing-argument | warning | no | Tuple or bytes that comes back as another type |
| [TS206](#ts206) | non-string-dict-keys | warning | no | Dict with non-string keys |
| [TS207](#ts207) | non-json-return | blocker | no | Task returns a value that is not JSON |
| [TS208](#ts208) | unknown-argument-type | info | no | Argument type could not be worked out (strict mode only) |
| [TS301](#ts301) | delay-call | info | yes | .delay(...) call |
| [TS302](#ts302) | apply-async-call | info | sometimes | .apply_async(...) call |
| [TS303](#ts303) | deferred-run | info | sometimes | countdown= or eta= (deferred run) |
| [TS304](#ts304) | canvas | blocker | no | Celery canvas: signatures, chain, group, chord, link |
| [TS305](#ts305) | async-result | warning | no | AsyncResult, result.get(), result.state |
| [TS306](#ts306) | send-task | blocker | no | app.send_task("name") string dispatch |
| [TS307](#ts307) | direct-call | info | yes | Task called like a function |
| [TS308](#ts308) | enqueue-in-on-commit | info | no | Task enqueued inside transaction.on_commit |
| [TS401](#ts401) | tasks-setting | warning | sometimes | TASKS setting missing or pointing at a development backend |
| [TS402](#ts402) | periodic-tasks | blocker | no | Celery beat schedule or django-celery-beat |
| [TS403](#ts403) | celery-signals | warning | no | Celery signal receiver |
| [TS404](#ts404) | task-routes | warning | no | task_routes / CELERY_TASK_ROUTES |
| [TS405](#ts405) | celery-leftovers | info | no | Celery app, results app or beat app left in the project |
| [TS501](#ts501) | eager-mode | warning | sometimes | Celery eager mode in tests |
| [TS502](#ts502) | mocked-task-method | warning | no | Mock of task.delay / task.apply_async |
| [TS503](#ts503) | celery-test-fixtures | info | no | Celery pytest fixtures or test helpers |

## Task definitions

### TS101

**celery-task-decorator**: Celery task decorator that can become @task. Severity: info. Auto-fix: yes.

A function decorated with @shared_task, @app.task or @celery.task. Under django.tasks it is decorated with @task from django.tasks. taskshift fix makes the change when nothing else on the task needs a person.

Before:

```python
from celery import shared_task

@shared_task
def send_welcome(user_id):
    ...
```

After:

```python
from django.tasks import task

@task
def send_welcome(user_id):
    ...
```

### TS102

**queue-and-priority-options**: queue= or priority= on the task decorator. Severity: info. Auto-fix: sometimes.

queue= becomes queue_name=. django.tasks only accepts queues listed in the backend's QUEUES option (["default"] when unset) and raises InvalidTask when the task is defined otherwise, so the fixer also adds each queue to TASKS["default"]["QUEUES"]. When TASKS is not a plain dict literal, or the queue is not a string literal, this needs a person and is reported as a warning.  priority= is not changed automatically. Celery priorities run 0 to 9 (Redis, where 0 is the highest by default) or 0 to 255 (RabbitMQ, where higher is sooner). django.tasks priorities run -100 to 100 and larger runs sooner, and the backend must support priorities at all. Pick the new value by hand.

Before:

```python
@shared_task(queue="emails")
def send_welcome(user_id): ...
```

After:

```python
@task(queue_name="emails")
def send_welcome(user_id): ...
```

### TS103

**bound-task**: bind=True task. Severity: info. Auto-fix: sometimes.

A bound Celery task receives the task object as self. django.tasks has takes_context=True instead: the first parameter must be named context and is a TaskContext with task_result and attempt.  When the task only reads self.request.id or self.request.retries, the fixer rewrites it: context.task_result.id and context.attempt - 1. Any other use of self (self.update_state, self.request.hostname, passing self along) needs a person and is reported as a warning.

Before:

```python
@shared_task(bind=True)
def export(self, report_id):
    log.info("job %s", self.request.id)
```

After:

```python
@task(takes_context=True)
def export(context, report_id):
    log.info("job %s", context.task_result.id)
```

### TS104

**retries**: Celery retries (autoretry_for, max_retries, self.retry). Severity: blocker. Auto-fix: no.

django.tasks has no retries in core. A task that relies on autoretry_for, retry_backoff, max_retries or self.retry() will run once and fail. Either keep retries in the task body (a loop with a limit), re-enqueue with run_after from the task, or use a backend that provides retries.

Before:

```python
@shared_task(autoretry_for=(ConnectionError,), max_retries=5)
def sync(account_id): ...
```

After:

```python
@task
def sync(account_id):
    for attempt in range(5):
        try:
            return _sync(account_id)
        except ConnectionError:
            time.sleep(2 ** attempt)
    raise
```

### TS105

**rate-and-time-limits**: rate_limit, time_limit or soft_time_limit. Severity: blocker. Auto-fix: no.

Rate limits and time limits are Celery worker features. django.tasks has no equivalent, so the limit silently disappears. expires= is reported as a warning: an expired task is no longer dropped.

Before:

```python
@shared_task(rate_limit="10/m", time_limit=60)
def call_api(item_id): ...
```

After:

```python
# enforce the limit yourself, or keep this task on Celery
```

### TS106

**worker-options**: Celery worker options with no django.tasks meaning. Severity: warning. Auto-fix: sometimes.

Options such as ignore_result, track_started or typing mean nothing to django.tasks and are dropped by the fixer. Options that change delivery or encoding (acks_late, reject_on_worker_lost, serializer, compression) need a person to decide whether the new backend gives the same guarantee.

Before:

```python
@shared_task(ignore_result=True, acks_late=True)
def charge(order_id): ...
```

After:

```python
@task  # check: does the backend give at-least-once delivery?
def charge(order_id): ...
```

### TS107

**not-module-level**: Task not defined at module level. Severity: blocker. Auto-fix: no.

django.tasks raises InvalidTask("Task function must be defined at a module level.") for tasks defined inside a function, a class or a method. Move the function to module level.

Before:

```python
def make_task():
    @shared_task
    def inner(): ...
```

After:

```python
@task
def inner(): ...
```

### TS108

**custom-task-class**: Custom Celery Task class. Severity: blocker. Auto-fix: no.

A base= option or a class derived from celery.Task brings hooks such as on_failure, on_success, after_return or before_start. django.tasks has no task classes. Move the hook logic into the task body or a task_finished receiver.

Before:

```python
@shared_task(base=LoggedTask)
def import_feed(feed_id): ...
```

After:

```python
@task
def import_feed(feed_id):
    try:
        ...
    except Exception:
        log_failure(feed_id)
        raise
```

### TS109

**explicit-task-name**: Explicit name= on the task. Severity: info. Auto-fix: sometimes.

django.tasks identifies a task by its import path, not by a registered name. The fixer drops name=. Anything outside this code base that sends the task by its old name (another service, a beat entry, send_task) stops reaching it; that case is reported as a blocker when taskshift can see it.

Before:

```python
@shared_task(name="billing.charge")
def charge(order_id): ...
```

After:

```python
@task
def charge(order_id): ...
```

## Arguments and return values

### TS201

**decimal-argument**: Decimal passed to or returned from a task. Severity: blocker. Auto-fix: no.

django.tasks passes arguments and return values through JSON. A Decimal raises TypeError when the task is enqueued; as a return value, the task runs and is then marked FAILED. Pass str(value) and rebuild the Decimal inside the task.

Before:

```python
charge.delay(order.id, Decimal("19.99"))
```

After:

```python
charge.enqueue(order.id, "19.99")  # Decimal(amount) inside the task
```

### TS202

**datetime-argument**: datetime, date, time or timedelta passed to or returned from a task. Severity: blocker. Auto-fix: no.

Date and time objects are not JSON. Pass value.isoformat() (or seconds for a timedelta) and rebuild the value inside the task.

Before:

```python
remind.delay(user.id, timezone.now())
```

After:

```python
remind.enqueue(user.id, timezone.now().isoformat())
```

### TS203

**model-argument**: Model instance or QuerySet passed to or returned from a task. Severity: blocker. Auto-fix: no.

Model instances and QuerySets are not JSON. Pass the primary key (or a list of them) and load the objects inside the task. This also avoids acting on stale data.

Before:

```python
send_receipt.delay(order)
```

After:

```python
send_receipt.enqueue(order.pk)
```

### TS204

**other-non-json-argument**: UUID, set, generator or other non-JSON value. Severity: blocker. Auto-fix: no.

UUIDs, sets, frozensets, generators, complex numbers and instances of your own classes raise TypeError in django.tasks' JSON handling.

Before:

```python
rebuild.delay(uuid4(), {1, 2, 3})
```

After:

```python
rebuild.enqueue(str(uuid4()), [1, 2, 3])
```

### TS205

**type-changing-argument**: Tuple or bytes that comes back as another type. Severity: warning. Auto-fix: no.

After the JSON round trip a tuple becomes a list and bytes become str. Code that uses the value as a dict key, compares it with a tuple or calls bytes-only methods breaks inside the task.

Before:

```python
resize.delay(image_id, (800, 600))
```

After:

```python
resize.enqueue(image_id, [800, 600])  # width, height = size inside the task
```

### TS206

**non-string-dict-keys**: Dict with non-string keys. Severity: warning. Auto-fix: no.

JSON object keys are strings. {1: "a"} comes back as {"1": "a"} from a backend that stores the payload as JSON, so lookups by int key fail.

Before:

```python
tally.delay({1: 10, 2: 20})
```

After:

```python
tally.enqueue({"1": 10, "2": 20})
```

### TS207

**non-json-return**: Task returns a value that is not JSON. Severity: blocker. Auto-fix: no.

django.tasks stores the return value as JSON. A non-JSON return value makes the task FAILED after its work has already been done. Return plain data or nothing. Tuples are reported as warnings: they come back as lists.

Before:

```python
@shared_task
def create_invoice(order_id):
    return Invoice.objects.create(order_id=order_id)
```

After:

```python
@task
def create_invoice(order_id):
    return Invoice.objects.create(order_id=order_id).pk
```

### TS208

**unknown-argument-type**: Argument type could not be worked out (strict mode only). Severity: info. Auto-fix: no.

Reported only with --strict. taskshift could not tell whether the value is JSON. Check it by hand or make it explicit (an annotation, str(), .pk).

Before:

```python
notify.delay(payload)
```

After:

```python
notify.enqueue(payload)  # payload: dict[str, str]
```

## Call sites

### TS301

**delay-call**: .delay(...) call. Severity: info. Auto-fix: yes.

task.delay(*args, **kwargs) becomes task.enqueue(*args, **kwargs).

Before:

```python
send_welcome.delay(user.pk)
```

After:

```python
send_welcome.enqueue(user.pk)
```

### TS302

**apply-async-call**: .apply_async(...) call. Severity: info. Auto-fix: sometimes.

apply_async(args=..., kwargs=..., queue=..., countdown=..., eta=...) becomes using(queue_name=..., run_after=...).enqueue(*args, **kwargs). Options with no equivalent (expires, retry, retry_policy, headers, serializer, routing_key, task_id, priority...) need a person and are reported as warnings.

Before:

```python
send_report.apply_async(args=(report.pk,), queue="reports", countdown=60)
```

After:

```python
send_report.using(
    queue_name="reports", run_after=timezone.now() + timedelta(seconds=60)
).enqueue(report.pk)
```

### TS303

**deferred-run**: countdown= or eta= (deferred run). Severity: info. Auto-fix: sometimes.

countdown= and eta= become run_after=, which must be an aware datetime when USE_TZ is on. The target backend must support deferred runs (supports_defer); if it does not, this is a blocker.

Before:

```python
remind.apply_async((user.pk,), eta=tomorrow_9am)
```

After:

```python
remind.using(run_after=tomorrow_9am).enqueue(user.pk)
```

### TS304

**canvas**: Celery canvas: signatures, chain, group, chord, link. Severity: blocker. Auto-fix: no.

.s(), .si(), chain, group, chord, map, starmap, chunks and link= callbacks have no django.tasks equivalent. Replace the workflow by having each task enqueue the next one, or keep the workflow on Celery.

Before:

```python
chain(fetch.s(url), parse.s(), store.s()).delay()
```

After:

```python
@task
def fetch(url):
    parse.enqueue(download(url))
```

### TS305

**async-result**: AsyncResult, result.get(), result.state. Severity: warning. Auto-fix: no.

Celery's AsyncResult becomes django.tasks' TaskResult: refresh(), status, return_value, and task.get_result(id) to look one up later. There is no blocking .get(). If the target backend cannot look results up (supports_get_result), this is a blocker.

Before:

```python
result = export.delay(report.pk)
return result.get(timeout=30)
```

After:

```python
result = export.enqueue(report.pk)
# poll: result.refresh(); result.status; result.return_value
```

### TS306

**send-task**: app.send_task("name") string dispatch. Severity: blocker. Auto-fix: no.

send_task dispatches a task by registered name, often one defined in another service. django.tasks has no name registry. Import the task and enqueue it, or keep this path on Celery.

Before:

```python
app.send_task("billing.charge", args=[order.pk])
```

After:

```python
from billing.tasks import charge
charge.enqueue(order.pk)
```

### TS307

**direct-call**: Task called like a function. Severity: info. Auto-fix: yes.

A Celery task can be called directly and runs in the current process. A django.tasks Task object is not callable: calling it raises TypeError. The fixer changes task(...) to task.call(...). For .apply(), use .call() and adapt the code that read the EagerResult. A bound task called directly is a warning: .call() passes no context to a takes_context=True task.

Before:

```python
send_welcome(user.pk)  # runs now, in this process
```

After:

```python
send_welcome.call(user.pk)
```

### TS308

**enqueue-in-on-commit**: Task enqueued inside transaction.on_commit. Severity: info. Auto-fix: no.

Informational. The call keeps its on_commit wrapper, which is still the right way to make sure the task does not run before the transaction commits.

Before:

```python
transaction.on_commit(lambda: send_receipt.delay(order.pk))
```

After:

```python
transaction.on_commit(lambda: send_receipt.enqueue(order.pk))
```

## Project setup

### TS401

**tasks-setting**: TASKS setting missing or pointing at a development backend. Severity: warning. Auto-fix: sometimes.

Without a TASKS setting django.tasks uses ImmediateBackend, which runs every task inline, inside the web request, with no worker. The fixer adds a TASKS block for the chosen target to the main settings module. A non-test settings module that sets ImmediateBackend or DummyBackend is also reported.

Before:

```python
# settings.py has no TASKS
```

After:

```python
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
```

### TS402

**periodic-tasks**: Celery beat schedule or django-celery-beat. Severity: blocker. Auto-fix: no.

django.tasks has no scheduler. Each periodic task listed here needs another trigger: cron or a systemd timer calling a management command, or a scheduler package for django.tasks.

Before:

```python
CELERY_BEAT_SCHEDULE = {"nightly": {"task": "reports.tasks.nightly", "schedule": crontab(hour=2)}}
```

After:

```python
# 0 2 * * * python manage.py run_nightly_report
```

### TS403

**celery-signals**: Celery signal receiver. Severity: warning. Auto-fix: no.

Celery signals do not fire for django.tasks. django.tasks sends task_enqueued, task_started and task_finished (django.tasks.signals). Worker and beat signals have no equivalent.

Before:

```python
@task_failure.connect
def report(sender=None, exception=None, **kw): ...
```

After:

```python
from django.tasks.signals import task_finished

@receiver(task_finished)
def report(sender, task_result, **kw):
    if task_result.status == "FAILED": ...
```

### TS404

**task-routes**: task_routes / CELERY_TASK_ROUTES. Severity: warning. Auto-fix: no.

Routing moves onto the task: give each task queue_name= on @task (or .using(queue_name=...) per call) and list the queues in the backend's QUEUES.

Before:

```python
CELERY_TASK_ROUTES = {"reports.tasks.*": {"queue": "reports"}}
```

After:

```python
@task(queue_name="reports")
def nightly(): ...
```

### TS405

**celery-leftovers**: Celery app, results app or beat app left in the project. Severity: info. Auto-fix: no.

Informational. Once no task uses Celery, remove the Celery app module, the CELERY_* settings, django_celery_results / django_celery_beat and their tables, and the worker and beat processes.

Before:

```python
app = Celery("proj")
```

After:

```python
# deleted once nothing imports it
```

## Tests

### TS501

**eager-mode**: Celery eager mode in tests. Severity: warning. Auto-fix: sometimes.

CELERY_TASK_ALWAYS_EAGER does nothing for django.tasks. Tests that relied on it need TASKS pointing at ImmediateBackend (run tasks inline) or DummyBackend (record them without running). When it moves tasks, the fixer adds such a TASKS setting next to the eager one, in test settings modules and in override_settings(...), and keeps the eager setting for any task still on Celery.

Before:

```python
@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
def test_signup(self): ...
```

After:

```python
@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}},
)
def test_signup(self): ...
```

### TS502

**mocked-task-method**: Mock of task.delay / task.apply_async. Severity: warning. Auto-fix: no.

django.tasks Task objects are frozen dataclasses, so patch("app.tasks.send.enqueue") fails. Use DummyBackend in the test and assert on the recorded results, or patch the task name where the code under test looks it up.

Before:

```python
@patch("shop.tasks.send_receipt.delay")
def test_checkout(self, delay): ...
```

After:

```python
@override_settings(TASKS={"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}})
def test_checkout(self):
    ...
    assert default_task_backend.results
```

### TS503

**celery-test-fixtures**: Celery pytest fixtures or test helpers. Severity: info. Auto-fix: no.

Informational. celery_app, celery_worker and celery.contrib.testing helpers start a Celery worker; tests for django.tasks use ImmediateBackend or DummyBackend instead.

Before:

```python
def test_export(celery_worker): ...
```

After:

```python
@override_settings(TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}})
def test_export(): ...
```
