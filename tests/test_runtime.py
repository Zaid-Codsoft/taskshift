"""Run code rewritten by taskshift fix on real Django 6.

Skipped when Django 6 is not installed (it needs Python 3.12 or newer).
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from conftest import write_project
from taskshift.config import Config
from taskshift.engine import scan
from taskshift.fixer import fix, write_changes

django = pytest.importorskip("django")
if int(django.VERSION[0]) < 6:  # pragma: no cover
    pytest.skip("needs Django 6", allow_module_level=True)

FILES = {
    "proj/settings.py": """
        SECRET_KEY = "x"
        USE_TZ = True
        INSTALLED_APPS = [
            "django.contrib.contenttypes",
            "app",
        ]
    """,
    "proj/celery.py": """
        from celery import Celery

        app = Celery("proj")
    """,
    "app/tasks.py": """
        from celery import shared_task

        from proj.celery import app

        CALLS = []


        @shared_task
        def add(a, b=0):
            CALLS.append(("add", a, b))
            return a + b


        @shared_task(queue="emails", ignore_result=True)
        def hello(name="x"):
            CALLS.append(("hello", name))


        @app.task(bind=True)
        def bound(self, x):
            CALLS.append(("bound", x, self.request.id is not None, self.request.retries))
            return x
    """,
    "app/views.py": """
        from . import tasks
        from .tasks import add, bound, hello


        def run(when):
            add.delay(1, b=2)
            add.apply_async((3,), {"b": 4})
            hello.apply_async(kwargs={"name": "sam"}, queue="emails")
            bound.delay(5)
            direct = add(10, 20)
            via_module = tasks.add(1, 1)
            add.apply_async(args=(7,), countdown=60)
            add.apply_async(args=(8,), eta=when)
            return direct, via_module
    """,
}

RUNNER = textwrap.dedent(
    """
    import datetime, json, os, sys
    sys.path.insert(0, sys.argv[1])
    os.environ["DJANGO_SETTINGS_MODULE"] = "proj.settings"
    import django
    django.setup()
    from django.test.utils import override_settings
    from django.utils import timezone

    from django.conf import settings
    configured = dict(settings.TASKS["default"])  # keeps the QUEUES taskshift wrote
    configured["BACKEND"] = sys.argv[2]
    with override_settings(TASKS={"default": configured}):
        from django.tasks import default_task_backend
        from app import tasks, views
        direct = views.run(timezone.now() + datetime.timedelta(hours=1))
        results = getattr(default_task_backend, "results", [])
        print(json.dumps({
            "direct": direct,
            "calls": tasks.CALLS,
            "results": [[r.task.name, r.status, r.task.run_after is not None, r.task.queue_name] for r in results],
        }))
    """
)


def _fixed_project(root: Path) -> Path:
    write_project(root, {k: textwrap.dedent(v) for k, v in FILES.items()})
    (root / "proj" / "celery.py").unlink()  # Celery is not needed once every task moved
    (root / "proj" / "celery.py").write_text("app = None\n", encoding="utf-8")
    # A target that needs no extra package, so the test only needs Django.
    dummy = {
        "backend": "django.tasks.backends.dummy.DummyBackend",
        "supports_defer": True,
        "supports_priority": True,
        "supports_get_result": False,
        "supports_async_task": True,
    }
    result = scan(Config(root=root, targets={"dummy": dummy}), None, target_name="dummy")
    outcome = fix(result.analysis, result.all_findings, result.target)
    assert sorted(outcome.migrated) == ["app.tasks.add", "app.tasks.bound", "app.tasks.hello"]
    write_changes(outcome)
    assert '"QUEUES": ["default", "emails"]' in (root / "proj" / "settings.py").read_text()
    return root


def _run(root: Path, backend: str) -> dict:
    import json

    proc = subprocess.run(
        [sys.executable, "-c", RUNNER, str(root), backend],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_rewritten_code_runs_on_dummy_backend(tmp_path):
    # The app.tasks module imports proj.celery only for app.task; after the fix
    # it must not need Celery at all.
    root = _fixed_project(tmp_path)
    tasks_src = (root / "app" / "tasks.py").read_text()
    assert "celery" not in tasks_src
    out = _run(root, "django.tasks.backends.dummy.DummyBackend")
    assert out["direct"] == [30, 2]
    names = [r[0] for r in out["results"]]
    assert names == ["add", "add", "hello", "bound", "add", "add"]
    assert out["results"][2][3] == "emails"
    assert [r[2] for r in out["results"]] == [False, False, False, False, True, True]


def test_rewritten_code_runs_on_immediate_backend(tmp_path):
    root = _fixed_project(tmp_path)
    views = root / "app" / "views.py"
    # ImmediateBackend cannot defer: drop the two deferred calls, as TS303 says.
    text = "\n".join(line for line in views.read_text().splitlines() if "run_after" not in line)
    views.write_text(text + "\n")
    out = _run(root, "django.tasks.backends.immediate.ImmediateBackend")
    assert out["direct"] == [30, 2]
    assert ["bound", 5, True, 0] in out["calls"]
    assert ["add", 1, 2] in out["calls"] and ["add", 3, 4] in out["calls"]
    assert ["hello", "sam"] in out["calls"]
