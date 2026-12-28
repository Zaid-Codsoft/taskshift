from __future__ import annotations

import textwrap
from pathlib import Path

import libcst as cst
import pytest

from conftest import write_project
from taskshift.cli import main
from taskshift.config import Config
from taskshift.engine import scan
from taskshift.fixer import fix, write_changes
from taskshift.targets import resolve_target

SETTINGS = 'INSTALLED_APPS = [\n    "a",\n]\nTASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}\n'


def run_fix(root: Path, files: dict[str, str], target: str = "db") -> dict[str, str]:
    write_project(root, files)
    result = scan(Config(root=root), None, target_name=target)
    outcome = fix(result.analysis, result.all_findings, resolve_target(target))
    assert not outcome.errors
    write_changes(outcome)
    return {rel: (root / rel).read_text(encoding="utf-8") for rel in files}


def d(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


def test_decorator_delay_and_imports(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": """
                from celery import shared_task


                @shared_task
                def send(user_id):
                    return user_id


                @shared_task(queue="emails", ignore_result=True, name="a.send2")
                def send2(user_id):
                    return user_id
            """,
            "a/views.py": """
                from .tasks import send, send2


                def v(user):
                    send.delay(user.pk)
                    send2.delay(user_id=user.pk)
            """,
        },
    )
    assert out["a/tasks.py"] == d(
        """
        from django.tasks import task


        @task
        def send(user_id):
            return user_id


        @task(queue_name="emails")
        def send2(user_id):
            return user_id
        """
    )
    assert "send.enqueue(user.pk)" in out["a/views.py"]
    assert "send2.enqueue(user_id=user.pk)" in out["a/views.py"]


def test_apply_async_rewrites(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(a, b=None): ...\n",
            "a/views.py": """
                from .tasks import t


                def v(args, kw, when):
                    t.apply_async(args=(1, 2))
                    t.apply_async((1,), {"b": 2}, queue="q")
                    t.apply_async(args, kw)
                    t.apply_async(kwargs={"b": 1}, countdown=30)
                    t.apply_async(args=[*args], eta=when)
                    t.apply_async()
            """,
        },
    )
    views = out["a/views.py"]
    assert "t.enqueue(1, 2)" in views
    assert 't.using(queue_name="q").enqueue(1, b=2)' in views
    assert "t.enqueue(*args, **kw)" in views
    assert "t.using(run_after=timezone.now() + timedelta(seconds=30)).enqueue(b=1)" in views
    assert "t.using(run_after=when).enqueue(*args)" in views
    assert "t.enqueue()" in views
    assert "from django.utils import timezone" in views
    assert "from datetime import timedelta" in views


def test_existing_names_are_not_clobbered(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": "from celery import shared_task\n\ntask = 'x'\n\n@shared_task\ndef t(): ...\n",
            "a/views.py": "from datetime import timezone\nfrom .tasks import t\n\ndef v():\n    t.apply_async(countdown=1)\n",
        },
    )
    assert "from django.tasks import task as django_task" in out["a/tasks.py"]
    assert "@django_task" in out["a/tasks.py"]
    assert "task = 'x'" in out["a/tasks.py"]
    assert "from django.utils import timezone as dj_timezone" in out["a/views.py"]
    assert "dj_timezone.now()" in out["a/views.py"]


def test_bound_task(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": """
                from proj.celery import app


                @app.task(bind=True)
                def export(self, report_id):
                    log(self.request.id, self.request.retries)
                    def inner():
                        return self.request.id
                    return inner()
            """,
            "proj/celery.py": "from celery import Celery\n\napp = Celery('p')\n",
        },
    )
    assert out["a/tasks.py"] == d(
        """
        from django.tasks import task


        @task(takes_context=True)
        def export(context, report_id):
            log(context.task_result.id, (context.attempt - 1))
            def inner():
                return context.task_result.id
            return inner()
        """
    )


def test_direct_call(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(x): ...\n",
            "a/views.py": "from . import tasks\nfrom .tasks import t\n\ndef v():\n    t(1)\n    tasks.t(2)\n",
        },
    )
    assert "t.call(1)" in out["a/views.py"]
    assert "tasks.t.call(2)" in out["a/views.py"]


def test_all_or_nothing_per_task(tmp_path):
    files = {
        "proj/settings.py": SETTINGS,
        "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef good(x): ...\n\n@shared_task\ndef bad(x): ...\n",
        "a/views.py": (
            "from decimal import Decimal\nfrom .tasks import bad, good\n\n"
            "def v():\n    good.delay(1)\n    bad.delay(1)\n    bad.delay(Decimal(1))\n"
        ),
    }
    out = run_fix(tmp_path, files)
    assert "@task\ndef good" in out["a/tasks.py"]
    assert "@shared_task\ndef bad" in out["a/tasks.py"]
    assert "good.enqueue(1)" in out["a/views.py"]
    assert "bad.delay(1)" in out["a/views.py"]
    # celery import stays because bad still uses it
    assert "from celery import shared_task" in out["a/tasks.py"]


def test_fix_is_idempotent_and_output_parses(tmp_path):
    files = {
        "proj/settings.py": "INSTALLED_APPS = ['a']\n",
        "a/tasks.py": "from celery import shared_task\n\n@shared_task(queue='q')\ndef t(x): ...\n",
        "a/views.py": "from .tasks import t\n\ndef v():\n    t.apply_async((1,), countdown=5)\n    t(1)\n",
        "a/tests/test_v.py": "from django.test import override_settings\n\n@override_settings(CELERY_TASK_ALWAYS_EAGER=True)\ndef test_x(): ...\n",
    }
    first = run_fix(tmp_path, files)
    for text in first.values():
        cst.parse_module(text)
    result = scan(Config(root=tmp_path), None)
    again = fix(result.analysis, result.all_findings, resolve_target("db"))
    assert again.changes == []
    assert "TASKS" in first["proj/settings.py"]
    assert "django_tasks_db" in first["proj/settings.py"]
    assert "ImmediateBackend" in first["a/tests/test_v.py"]


def test_tasks_setting_added_once_with_installed_app(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": "INSTALLED_APPS = (\n    'django.contrib.auth',\n    'a'\n)\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n",
        },
    )
    settings = out["proj/settings.py"]
    assert settings.count("TASKS = {") == 1
    assert "    'a',\n    \"django_tasks_db\"\n)" in settings


def test_settings_without_literal_installed_apps_get_a_comment(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": "from .base import *\nINSTALLED_APPS = BASE_APPS + ['a']\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n",
        },
        target="db",
    )
    assert '# Add "django_tasks_db" to INSTALLED_APPS' in out["proj/settings.py"]


def test_test_settings_eager_replaced(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "proj/test_settings.py": "from .settings import *\nCELERY_TASK_ALWAYS_EAGER = True\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n",
        },
    )
    # Kept for tasks still on Celery; TASKS added for the moved ones.
    assert "CELERY_TASK_ALWAYS_EAGER = True\nTASKS = {" in out["proj/test_settings.py"]
    assert "ImmediateBackend" in out["proj/test_settings.py"]


def test_crlf_line_endings_are_kept(tmp_path):
    write_project(tmp_path, {"proj/settings.py": SETTINGS})
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "__init__.py").write_text("")
    (tmp_path / "a" / "tasks.py").write_bytes(b"from celery import shared_task\r\n\r\n@shared_task\r\ndef t(): ...\r\n")
    result = scan(Config(root=tmp_path), None)
    write_changes(fix(result.analysis, result.all_findings, resolve_target("db")))
    data = (tmp_path / "a" / "tasks.py").read_bytes()
    assert b"@task\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")


def test_cli_fix_only_writes_inside_given_paths(tmp_path, capsys):
    write_project(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n",
            "b/views.py": "from a.tasks import t\n\ndef v():\n    t.delay()\n",
            "a/other.py": "from celery import shared_task\n\n@shared_task\ndef u(): ...\n",
        },
    )
    code = main(["fix", str(tmp_path / "a"), "-v"])
    assert code == 0
    assert "@shared_task\ndef t" in (tmp_path / "a/tasks.py").read_text()  # its caller is outside a/
    assert "@task\ndef u" in (tmp_path / "a/other.py").read_text()
    err = capsys.readouterr().err
    assert "outside the paths being fixed" in err


def test_cli_diff_does_not_write(tmp_path, capsys):
    write_project(
        tmp_path,
        {"proj/settings.py": SETTINGS, "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n"},
    )
    before = (tmp_path / "a/tasks.py").read_text()
    assert main(["fix", str(tmp_path), "--diff"]) == 1
    assert (tmp_path / "a/tasks.py").read_text() == before
    assert "+@task" in capsys.readouterr().out


@pytest.mark.parametrize("target", ["db", "celery", "rq", "immediate"])
def test_tasks_block_uses_target_backend(tmp_path, target):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": "INSTALLED_APPS = ['a']\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n",
        },
        target=target,
    )
    assert resolve_target(target).backend_path in out["proj/settings.py"]


def test_import_removal_keeps_comments_and_other_names(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": SETTINGS,
            "a/tasks.py": """
                # Python imports
                import logging

                # Third party imports
                from celery import shared_task, states

                # Module imports
                from .models import Thing


                @shared_task
                def t():
                    return states.SUCCESS
            """,
            "b/tasks.py": """
                # Third party imports
                from celery import shared_task

                # Module imports
                from a.models import Thing


                @shared_task
                def u(): ...
            """,
            "a/models.py": "class Thing: ...\n",
        },
    )
    a = out["a/tasks.py"]
    assert "# Third party imports\nfrom celery import states\n" in a
    b = out["b/tasks.py"]
    assert "# Third party imports\n" in b and "from celery" not in b
    assert "# Module imports\nfrom a.models import Thing" in b


def test_queues_are_added_to_new_tasks_setting(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": "INSTALLED_APPS = ['a']\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task(queue='emails')\ndef t(): ...\n",
            "a/views.py": "from .tasks import t\n\ndef v():\n    t.apply_async(queue='reports')\n",
        },
    )
    assert '"QUEUES": ["default", "emails", "reports"]' in out["proj/settings.py"]


def test_queues_are_added_to_existing_tasks_setting(tmp_path):
    out = run_fix(
        tmp_path,
        {
            "proj/settings.py": (
                "INSTALLED_APPS = ['a']\n"
                "TASKS = {\n    'default': {\n        'BACKEND': 'django_tasks_db.DatabaseBackend',\n    },\n}\n"
            ),
            "proj/test_settings.py": (
                "from .settings import *\n"
                "TASKS = {'default': {'BACKEND': 'django.tasks.backends.immediate.ImmediateBackend', 'QUEUES': ['default']}}\n"
            ),
            "a/tasks.py": "from celery import shared_task\n\n@shared_task(queue='emails')\ndef t(): ...\n",
        },
    )
    assert '"QUEUES": ["default", "emails"]' in out["proj/settings.py"]
    assert '\'QUEUES\': ["default", "emails"]' in out["proj/test_settings.py"]
    assert "@task(queue_name=" in out["a/tasks.py"]


def test_queue_not_fixable_when_tasks_is_not_a_literal(tmp_path):
    write_project(
        tmp_path,
        {
            "proj/settings.py": "INSTALLED_APPS = ['a']\nTASKS = build_tasks()\n",
            "a/tasks.py": "from celery import shared_task\n\n@shared_task(queue='emails')\ndef t(): ...\n",
        },
    )
    result = scan(Config(root=tmp_path), None)
    (f,) = [f for f in result.all_findings if f.code == "TS102"]
    assert not f.fixable and f.severity.value == "warning"
    outcome = fix(result.analysis, result.all_findings, resolve_target("db"))
    assert outcome.migrated == []


def test_nothing_moves_without_a_tasks_setting(tmp_path):
    write_project(tmp_path, {"a/tasks.py": "from celery import shared_task\n\n@shared_task\ndef t(): ...\n"})
    result = scan(Config(root=tmp_path), None)
    outcome = fix(result.analysis, result.all_findings, resolve_target("db"))
    assert outcome.migrated == [] and outcome.changes == []
    assert "no TASKS setting" in outcome.skipped["a.tasks.t"][0]
