# taskshift

**Find what breaks when a Django project moves from Celery to `django.tasks`, and rewrite what can move safely.**

Django 6.0 ships a built-in Tasks framework (`django.tasks`). Moving a Celery
project to it looks like two line changes (`@shared_task` to `@task`, `.delay()`
to `.enqueue()`), but the real differences only show up at runtime:

- arguments and return values go through JSON, so a `Decimal`, a `datetime` or a
  model instance raises `TypeError`, and a tuple comes back as a list;
- there is no canvas (`chain`, `group`, `chord`, `.s()`), no retries, no rate or
  time limits and no beat scheduler;
- a `django.tasks` Task is not callable, so `send_email(user.pk)` raises;
- bound tasks become `takes_context=True` with a parameter that must be named `context`;
- without a `TASKS` setting every task runs inline, inside the web request.

taskshift reads your source (it never imports the project, so no Django, Celery,
database or broker is needed), tells you which tasks can move now and which ones
will break and why, and rewrites the ones that can move.

```console
$ pip install taskshift
$ taskshift check .
orders/views.py:16:32: TS203 blocker model instance passed to create_invoice: order
    hint: pass the primary key (obj.pk) and load the object inside the task
orders/views.py:22:5: TS304 blocker Celery chain() has no django.tasks equivalent
orders/tasks.py:25:40: TS104 blocker autoretry_for= on sync_payment: django.tasks has no retries
orders/views.py:13:5: TS301 info [fix] charge.delay() becomes charge.enqueue()
...
Found 44 finding(s): 13 blocker(s), 6 warning(s), 25 info. 24 can be fixed with `taskshift fix`.
```

## Commands

| Command | What it does |
|---|---|
| `taskshift check [PATH...]` | Report findings. Exit code 1 when a blocker is found (change with `--fail-on`). |
| `taskshift report [PATH...]` | Per-task readiness: Ready, Needs work, Blocked, Migrated, and a project score. Markdown, HTML, JSON or a badge. |
| `taskshift fix [PATH...]` | Rewrite every task that can move without a person. `--diff` shows the changes without writing. |
| `taskshift explain CODE` | Explain a rule with a before and after example. `--list` lists them all. |
| `taskshift targets` | List the backend profiles and what each supports. |

## What `taskshift fix` changes

A task is rewritten only together with every place that uses it. If one call site
needs a person, nothing about that task changes, so the code never ends up half
Celery, half `django.tasks`.

| Before | After |
|---|---|
| `@shared_task` / `@app.task` | `@task` (from `django.tasks`) |
| `@shared_task(queue="emails")` | `@task(queue_name="emails")`, and `"emails"` added to `TASKS["default"]["QUEUES"]` |
| `@shared_task(bind=True)` with `self.request.id` / `self.request.retries` | `@task(takes_context=True)` with `context.task_result.id` / `(context.attempt - 1)` |
| `t.delay(a, b=1)` | `t.enqueue(a, b=1)` |
| `t.apply_async((a,), {"b": 1}, queue="q", countdown=60)` | `t.using(queue_name="q", run_after=timezone.now() + timedelta(seconds=60)).enqueue(a, b=1)` |
| `t(a)` (direct call) | `t.call(a)` |
| no `TASKS` setting | a `TASKS` block for the target backend, and its app in `INSTALLED_APPS` |
| `override_settings(CELERY_TASK_ALWAYS_EAGER=True)` | the same, plus `TASKS={... ImmediateBackend ...}` (the eager setting stays for tasks still on Celery) |
| no `TASKS` setting and no settings module taskshift can write | nothing moves: without `TASKS`, django.tasks would run every task inline |

Imports are added and unused Celery imports removed. Existing names are never
shadowed (`from django.tasks import task as django_task` if `task` is taken).
The rewritten code was run on Django 6.0 with the immediate and dummy backends as
part of the test suite. Run your formatter and import sorter afterwards.

`check` and `report` read a large project without keeping it in memory: on
the 16-project test corpus the largest (PostHog, about 28,000 Python files)
takes about 10 minutes and under 1 GB. `fix` keeps the files it may rewrite.

## Tested on real projects

taskshift was run on 16 open-source Django projects that use Celery, from
cookiecutter-django to Saleor, edx-platform, Weblate and PostHog: 1,291 Celery
tasks in all. `taskshift fix` moved 213 of them. On every project it ran on,
each rewritten file still parses and a second run changes nothing. In a hand
check of 45 randomly drawn blockers, all 45 were real. Per-project numbers and
how they were measured are in [docs/validation.md](https://github.com/Zaid-Codsoft/taskshift/blob/main/docs/validation.md).

## Rules

| Group | Codes | Examples |
|---|---|---|
| Task definitions | TS101 to TS109 | retries, rate and time limits, custom Task classes, bound tasks, tasks not at module level |
| Arguments and return values | TS201 to TS208 | `Decimal`, `datetime`, model instances and QuerySets, UUIDs, sets, tuples, non-string dict keys |
| Call sites | TS301 to TS308 | `.delay`, `.apply_async`, canvas, `AsyncResult` and `.get()`, `send_task`, direct calls |
| Project setup | TS401 to TS405 | missing `TASKS`, beat schedules, signals, task routes, leftover Celery apps |
| Tests | TS501 to TS503 | eager mode, mocks of `.delay`, Celery pytest fixtures |

The full reference with examples is in [docs/rules.md](https://github.com/Zaid-Codsoft/taskshift/blob/main/docs/rules.md).

## Targets

Which findings block depends on the backend the tasks will run on. Pick one with
`--target` or in config:

| Target | Backend | Deferred runs | Priority | Result lookup | Async tasks |
|---|---|---|---|---|---|
| `db` (default) | `django_tasks_db.DatabaseBackend` | yes | yes | yes | yes |
| `celery` | `django_tasks_celery.CeleryBackend` | yes | yes | yes | yes |
| `rq` | `django_tasks_rq.RQBackend` | yes | no | yes | yes |
| `immediate` | `django.tasks.backends.immediate.ImmediateBackend` | no | yes | no | yes |

On `rq`, a task with `priority=` is a blocker; on `immediate`, `countdown=` is.
Define your own in `[tool.taskshift.targets.<name>]`.

## Configuration

```toml
[tool.taskshift]
target = "db"
exclude = ["legacy/*"]
ignore = ["TS405"]
per-file-ignores = { "*/tests/*" = ["TS205"] }
strict = false          # also report arguments whose type is unknown (TS208)
fail-on = "blocker"     # blocker, warning, info or never
baseline = ".taskshift-baseline.json"

[tool.taskshift.targets.mybackend]
backend = "myapp.backends.MyBackend"
supports_defer = true
supports_priority = false
supports_get_result = true
supports_async_task = false
```

Silence one line with `# taskshift: ignore[TS304]` (or a whole file with
`# taskshift: ignore-file`). On a large project, record today's findings with
`taskshift check --write-baseline .taskshift-baseline.json` and fail only on new
ones.

## CI

GitHub Action, with results in code scanning:

```yaml
- uses: Zaid-Codsoft/taskshift@v1
  with:
    target: db
```

pre-commit:

```yaml
- repo: https://github.com/Zaid-Codsoft/taskshift
  rev: v1.0.0
  hooks:
    - id: taskshift
```

Output formats: `--format text|json|sarif|github`. `taskshift report --format badge`
writes a shields.io endpoint file for a readiness badge.

## How it works

1. A cheap pass with Python's `ast` over every file collects imports, class
   bases, Celery apps and task names, and picks the files that matter.
2. Those files are parsed with libcst, with qualified-name and scope metadata.
   Parsing runs on a thread with a large stack, so a deeply nested file is
   reported instead of crashing.
3. Tasks and call sites are matched through imports, aliases and re-exports.
4. Light, conservative type inference works out argument types from literals,
   annotations, assignments, loops over QuerySets and common Django calls. When
   it cannot tell, nothing is reported (or TS208 with `--strict`).
5. Rules turn that into findings; the fixer rewrites with libcst, keeping
   formatting and comments.

## Limits

- Static analysis: tasks dispatched dynamically (`getattr`, task registries,
  string names from config) are not followed.
- Type inference is deliberately conservative and will miss some non-JSON values.
- Only Celery is read as a source today; Dramatiq, Huey and RQ-native code are not.

## License

MIT
