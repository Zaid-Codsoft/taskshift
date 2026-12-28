from __future__ import annotations

from conftest import by_code, codes

CELERY_APP = """
from celery import Celery

app = Celery("proj")
"""


def test_finds_shared_task_app_task_and_celery_task(project):
    r = project(
        {
            "proj/celery.py": CELERY_APP,
            "proj/__init__.py": "from .celery import app as celery_app\n",
            "a/tasks.py": """
                import celery
                from celery import shared_task
                from proj.celery import app
                from proj import celery_app

                @shared_task
                def one(): ...

                @app.task
                def two(): ...

                @celery_app.task(name="x.three")
                def three(): ...

                @celery.shared_task()
                def four(): ...
            """,
        }
    )
    assert sorted(r.analysis.tasks) == ["a.tasks.four", "a.tasks.one", "a.tasks.three", "a.tasks.two"]
    assert {t.decorator_kind for t in r.analysis.tasks.values()} == {"shared_task", "app_task"}


def test_ignores_unrelated_task_decorators(project):
    r = project(
        {
            "a/jobs.py": """
                from invoke import task

                @task
                def build(c): ...

                def helper(): ...
            """,
        }
    )
    assert r.analysis.tasks == {}
    assert r.findings == []


def test_django_tasks_task_is_recorded_as_migrated(project):
    r = project(
        {
            "a/tasks.py": """
                from django.tasks import task

                @task
                def done(x): ...
            """,
            "a/views.py": """
                from .tasks import done

                def v():
                    done.enqueue(1)
            """,
            "proj/settings.py": 'TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}\n',
        }
    )
    assert r.analysis.tasks["a.tasks.done"].migrated
    assert r.findings == []


def test_call_sites_resolve_through_imports_and_reexports(project):
    r = project(
        {
            "shop/tasks/__init__.py": "from .email import send\n",
            "shop/tasks/email.py": """
                from celery import shared_task

                @shared_task
                def send(user_id): ...
            """,
            "shop/views.py": """
                from shop import tasks
                from shop.tasks import send
                import shop.tasks as t

                def v(user):
                    send.delay(user.pk)
                    tasks.send.delay(user.pk)
                    t.send.apply_async((user.pk,))
            """,
        }
    )
    sites = [(c.task, c.method) for c in r.analysis.calls]
    assert sites == [
        ("shop.tasks.email.send", "delay"),
        ("shop.tasks.email.send", "delay"),
        ("shop.tasks.email.send", "apply_async"),
    ]


def test_relative_imports(project):
    r = project(
        {
            "app/sub/tasks.py": """
                from celery import shared_task

                @shared_task
                def go(): ...
            """,
            "app/sub/views.py": """
                from .tasks import go
                from ..sub import tasks as tk

                def v():
                    go.delay()
                    tk.go.delay()
            """,
        }
    )
    assert [c.method for c in r.analysis.calls] == ["delay", "delay"]


def test_nested_task_is_not_module_level(project):
    r = project(
        {
            "a/tasks.py": """
                from celery import shared_task

                def factory():
                    @shared_task
                    def inner(): ...
                    return inner
            """,
        }
    )
    assert "TS107" in codes(r.findings)


def test_syntax_error_file_is_reported_not_fatal(project):
    r = project(
        {
            "a/tasks.py": """
                from celery import shared_task

                @shared_task
                def ok(): ...
            """,
            "a/broken.py": "from celery import shared_task\ndef (:\n",
        }
    )
    assert "a.tasks.ok" in r.analysis.tasks
    assert any("a/broken.py" in e for e in r.load_errors)


def test_deeply_nested_file_does_not_crash(project):
    deep = "x = " + "(" * 400 + "1" + ")" * 400 + "\n"
    r = project(
        {
            "a/deep.py": "import celery\n" + deep,
            "a/tasks.py": "from celery import shared_task\n@shared_task\ndef t(): ...\n",
        }
    )
    assert "a.tasks.t" in r.analysis.tasks


def test_bound_task_self_uses(project):
    r = project(
        {
            "a/tasks.py": """
                from celery import shared_task

                @shared_task(bind=True)
                def t(self, x):
                    print(self.request.id)
                    def inner():
                        return self.request.hostname
                    return inner()
            """,
        }
    )
    task = r.analysis.tasks["a.tasks.t"]
    assert task.self_uses == {"request.id", "request.hostname"}
    assert by_code(r.findings, "TS103")[0].severity.value == "warning"


def test_alias_cycles_do_not_recurse(project):
    r = project(
        {
            "a/__init__.py": "from .b import c as b\nfrom . import b as b2\n",
            "a/b.py": "c = 1\n",
            "a/tasks.py": "from celery import shared_task\nfrom a import b\n\n@shared_task\ndef t(): ...\n",
            "a/views.py": "from a import b\nfrom a.tasks import t\n\ndef v():\n    b.c.task\n    t.delay()\n",
        }
    )
    assert [c.method for c in r.analysis.calls] == ["delay"]
    assert r.analysis.resolve("a.b.x.y") == "a.b.x.y"
