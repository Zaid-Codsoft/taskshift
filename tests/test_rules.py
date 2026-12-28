from __future__ import annotations

import pytest

from conftest import by_code, codes
from taskshift.models import Severity
from taskshift.rules import RULES


def task_module(body: str, header: str = "") -> dict[str, str]:
    return {
        "a/tasks.py": "from celery import shared_task\n" + header + body,
        "proj/settings.py": 'TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}\n',
    }


def test_every_rule_has_docs():
    for code, rule in RULES.items():
        assert rule.code == code
        assert rule.summary and rule.explanation and rule.before and rule.after
        assert rule.fixable in ("yes", "no", "sometimes")


def test_plain_task_is_info_and_fixable(project):
    r = project(task_module("@shared_task\ndef t(x):\n    return x\n"))
    (f,) = r.findings
    assert f.code == "TS101" and f.severity is Severity.INFO and f.fixable


@pytest.mark.parametrize(
    ("options", "code", "severity", "fixable"),
    [
        ('queue="q"', "TS102", Severity.INFO, True),
        ("priority=5", "TS102", Severity.WARNING, False),
        ("autoretry_for=(Exception,)", "TS104", Severity.BLOCKER, False),
        ("max_retries=3", "TS104", Severity.BLOCKER, False),
        ('rate_limit="1/s"', "TS105", Severity.BLOCKER, False),
        ("time_limit=10", "TS105", Severity.BLOCKER, False),
        ("expires=60", "TS105", Severity.WARNING, False),
        ("ignore_result=True", "TS106", Severity.INFO, True),
        ("acks_late=True", "TS106", Severity.WARNING, False),
        ("whatever=1", "TS106", Severity.WARNING, False),
        ("base=MyTask", "TS108", Severity.BLOCKER, False),
        ('name="x.y"', "TS109", Severity.INFO, True),
    ],
)
def test_decorator_options(project, options, code, severity, fixable):
    r = project(task_module(f"@shared_task({options})\ndef t(x): ...\n"))
    (f,) = by_code(r.findings, code)
    assert f.severity is severity
    assert f.fixable is fixable


def test_priority_blocks_on_target_without_priorities(project):
    r = project(task_module("@shared_task(priority=5)\ndef t(x): ...\n"), target="rq")
    assert by_code(r.findings, "TS102")[0].severity is Severity.BLOCKER


def test_explicit_name_used_by_send_task_is_blocker(project):
    files = task_module('@shared_task(name="billing.charge")\ndef charge(x): ...\n')
    files["proj/celery.py"] = 'from celery import Celery\napp = Celery("p")\n'
    files["a/views.py"] = 'from proj.celery import app\n\ndef v():\n    app.send_task("billing.charge", args=[1])\n'
    r = project(files)
    assert by_code(r.findings, "TS109")[0].severity is Severity.BLOCKER
    (send,) = by_code(r.findings, "TS306")
    assert send.task == "a.tasks.charge"


def test_bound_task_simple_and_retry(project):
    r = project(
        task_module(
            "@shared_task(bind=True)\ndef a(self):\n    return self.request.id\n\n"
            "@shared_task(bind=True)\ndef b(self):\n    raise self.retry()\n"
        )
    )
    ts103 = by_code(r.findings, "TS103")
    assert [(f.task, f.fixable) for f in ts103] == [("a.tasks.a", True)]
    assert [f.task for f in by_code(r.findings, "TS104")] == ["a.tasks.b"]


CALLS = """
from decimal import Decimal
import datetime
import uuid
from django.utils import timezone
from django.shortcuts import get_object_or_404
from .models import Order
from .tasks import t


def view(request, pk):
    order = Order.objects.get(pk=pk)
    t.delay(order)                                  # TS203
    t.delay(order.pk)                               # ok
    t.delay(Decimal("1.5"))                         # TS201
    t.delay(order.total)                            # unknown, ok
    t.delay(timezone.now())                         # TS202
    t.delay(datetime.date.today())                  # TS202
    t.delay(uuid.uuid4())                           # TS204
    t.delay({1, 2})                                 # TS204
    t.delay((1, 2))                                 # TS205
    t.delay({1: "a"})                               # TS206
    t.delay(request.user)                           # TS203
    t.delay(Order.objects.filter(x=1))              # TS203
    t.delay(get_object_or_404(Order, pk=pk))        # TS203
    t.delay(str(uuid.uuid4()))                      # ok
    t.delay(timezone.now().isoformat())             # ok
    t.delay(b"raw")                                 # TS205
    t.delay(x for x in range(3))                    # TS204
    for o in Order.objects.all():
        t.delay(o)                                  # TS203
    for v in Order.objects.values_list("pk", flat=True):
        t.delay(v)                                  # ok (values)
    when = timezone.now() + datetime.timedelta(days=1)
    t.apply_async(args=(when,))                     # TS202
    t.apply_async(kwargs={"amount": Decimal(1)})    # TS201
"""


def test_argument_serialisation(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/models.py"] = "from django.db import models\n\nclass Order(models.Model):\n    pass\n"
    files["a/views.py"] = CALLS
    r = project(files)
    found = sorted((f.span.line, f.code) for f in r.findings if f.code.startswith("TS2"))
    lines = CALLS.strip("\n").splitlines()
    expected = []
    for i, line in enumerate(lines, start=1):
        if "# TS" in line:
            expected.append((i, line.split("# ")[1].strip()))
    assert found == sorted(expected)


def test_tuple_is_warning_decimal_is_blocker(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = (
        "from decimal import Decimal\nfrom .tasks import t\n\ndef v():\n    t.delay((1,))\n    t.delay(Decimal(1))\n"
    )
    r = project(files)
    sev = {f.code: f.severity for f in r.findings}
    assert sev["TS205"] is Severity.WARNING
    assert sev["TS201"] is Severity.BLOCKER


def test_annotated_parameters_and_returns(project):
    r = project(
        task_module(
            "@shared_task\ndef t(a: Decimal, b: datetime, c: Optional[UUID], d: str) -> tuple:\n    return (1, 2)\n\n"
            "@shared_task\ndef u(pk):\n    return Order.objects.get(pk=pk)\n",
            header="from decimal import Decimal\nfrom datetime import datetime\nfrom typing import Optional\nfrom uuid import UUID\nfrom .models import Order\n",
        )
        | {"a/models.py": "from django.db import models\nclass Order(models.Model):\n    pass\n"}
    )
    got = sorted((f.code, f.task, f.severity.value) for f in r.findings if f.code != "TS101")
    assert got == [
        ("TS201", "a.tasks.t", "warning"),
        ("TS202", "a.tasks.t", "warning"),
        ("TS204", "a.tasks.t", "warning"),
        ("TS207", "a.tasks.t", "warning"),
        ("TS207", "a.tasks.u", "blocker"),
    ]


def test_direct_calls_are_not_checked_for_json(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = "from decimal import Decimal\nfrom .tasks import t\n\ndef v():\n    t(Decimal(1))\n"
    r = project(files)
    assert codes(r.findings) == ["TS101", "TS307"]


def test_strict_reports_unknown(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = "from .tasks import t\n\ndef v(payload):\n    t.delay(payload)\n"
    assert "TS208" not in codes(project(files).findings)
    assert "TS208" in codes(project(files, strict=True).findings)


def test_apply_async_options(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = (
        "from .tasks import t\n\ndef v():\n"
        "    t.apply_async((1,), countdown=5, queue='q')\n"
        "    t.apply_async((1,), expires=10)\n"
        "    t.apply_async((1,), link=t.s())\n"
        "    t.apply_async((1,), priority=3)\n"
    )
    r = project(files)
    ts302 = by_code(r.findings, "TS302")
    by_line = {f.span.line: f for f in ts302 if f.message.startswith("t.apply_async")}
    assert by_line[4].fixable and by_line[4].severity is Severity.INFO
    assert not by_line[5].fixable and by_line[5].severity is Severity.WARNING
    assert not by_line[6].fixable
    assert "TS304" in codes(r.findings)
    assert any(f.span.line == 7 and "priority" in f.message for f in ts302)


def test_countdown_blocked_on_immediate_target(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = "from .tasks import t\n\ndef v():\n    t.apply_async((1,), countdown=5)\n"
    r = project(files, target="immediate")
    assert by_code(r.findings, "TS303")[0].severity is Severity.BLOCKER


def test_canvas(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = (
        "from celery import chain, group, chord\nfrom .tasks import t\n\ndef v():\n"
        "    chain(t.s(1), t.si(2))()\n    group(t.s(i) for i in range(3)).delay()\n"
        "    chord([t.s(1)])(t.s())\n    t.map([1, 2])\n"
    )
    r = project(files)
    canvas = by_code(r.findings, "TS304")
    assert len(canvas) == 9  # chain, group, chord + 6 signatures/map
    assert all(f.severity is Severity.BLOCKER for f in canvas)


def test_async_result_and_result_use(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["proj/celery.py"] = 'from celery import Celery\napp = Celery("p")\n'
    files["a/views.py"] = (
        "from celery.result import AsyncResult\nfrom proj.celery import app\nfrom .tasks import t\n\ndef v(i):\n"
        "    r = t.delay(1)\n    r.get()\n    AsyncResult(i).state\n    app.AsyncResult(i)\n    log(r.task_id)\n    return t.delay(2).get()\n"
    )
    r = project(files)
    assert len(by_code(r.findings, "TS305")) == 5
    blocked = project(files, target="immediate")
    assert all(f.severity is Severity.BLOCKER for f in by_code(blocked.findings, "TS305"))


def test_signals(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/signals.py"] = (
        "from celery.signals import task_failure, worker_ready\n"
        "@task_failure.connect\ndef on_fail(**kw): ...\n"
        "worker_ready.connect(lambda **kw: None)\n"
    )
    r = project(files)
    msgs = [f.message for f in by_code(r.findings, "TS403")]
    assert len(msgs) == 2
    assert "task_finished" in msgs[0] and "no equivalent" in msgs[1]


def test_beat_routes_and_installed_apps(project):
    r = project(
        {
            "a/tasks.py": "from celery import shared_task\n@shared_task\ndef nightly(): ...\n",
            "proj/settings.py": (
                "INSTALLED_APPS = ['django_celery_beat', 'django_celery_results', 'a']\n"
                "CELERY_BEAT_SCHEDULE = {'n': {'task': 'a.tasks.nightly', 'schedule': 60}}\n"
                "CELERY_TASK_ROUTES = {'a.*': {'queue': 'x'}}\n"
            ),
            "proj/celery.py": (
                "from celery import Celery\napp = Celery('p')\n"
                "app.conf.beat_schedule = {}\n"
                "app.conf.update(task_routes={})\n"
                "from a.tasks import nightly\n"
                "@app.on_after_configure.connect\ndef setup(sender, **kw):\n    sender.add_periodic_task(10.0, nightly.s())\n"
            ),
        }
    )
    beat = by_code(r.findings, "TS402")
    assert len(beat) == 4
    assert [f.task for f in beat if "'n'" in f.message] == ["a.tasks.nightly"]
    assert [f.task for f in beat if "add_periodic_task" in f.message] == ["a.tasks.nightly"]
    assert "TS304" not in codes(r.findings)
    assert len(by_code(r.findings, "TS404")) == 2
    assert {f.message.split(" ")[0] for f in by_code(r.findings, "TS405")} >= {"django_celery_results", "Celery"}


def test_tasks_setting_missing_and_dev_backend(project):
    files = {
        "a/tasks.py": "from celery import shared_task\n@shared_task\ndef t(): ...\n",
        "proj/settings.py": "INSTALLED_APPS = ['a']\n",
    }
    (f,) = by_code(project(files).findings, "TS401")
    assert f.fixable and f.path == "proj/settings.py"


def test_dev_backend_in_production_settings(project):
    files = {
        "a/tasks.py": "from django.tasks import task\n@task\ndef t(): ...\n",
        "proj/settings.py": "TASKS = {'default': {'BACKEND': 'django.tasks.backends.immediate.ImmediateBackend'}}\n",
        "proj/test_settings.py": "TASKS = {'default': {'BACKEND': 'django.tasks.backends.immediate.ImmediateBackend'}}\n",
    }
    found = by_code(project(files).findings, "TS401")
    assert [f.path for f in found] == ["proj/settings.py"]


def test_tests_eager_and_mocks_and_fixtures(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["proj/test_settings.py"] = "CELERY_TASK_ALWAYS_EAGER = True\n"
    files["a/tests/test_x.py"] = (
        "from unittest import mock\nfrom django.test import override_settings\nfrom a.tasks import t\n\n"
        "@override_settings(CELERY_TASK_ALWAYS_EAGER=True)\n"
        "@mock.patch('a.tasks.t.delay')\ndef test_a(delay): ...\n\n"
        "def test_b(settings, celery_worker):\n    settings.CELERY_TASK_ALWAYS_EAGER = True\n"
        "    with mock.patch.object(t, 'apply_async'):\n        pass\n"
    )
    r = project(files)
    eager = by_code(r.findings, "TS501")
    assert sorted((f.path, f.fixable) for f in eager) == [
        ("a/tests/test_x.py", False),
        ("a/tests/test_x.py", True),
        ("proj/test_settings.py", True),
    ]
    assert len(by_code(r.findings, "TS502")) == 2
    assert len(by_code(r.findings, "TS503")) == 1


def test_direct_call_and_apply(project):
    files = task_module("@shared_task\ndef t(x): ...\n")
    files["a/views.py"] = (
        "from . import tasks\nfrom .tasks import t\n\ndef v():\n    t(1)\n    tasks.t(2)\n    t.apply(args=(1,))\n"
    )
    r = project(files)
    ts307 = by_code(r.findings, "TS307")
    assert [(f.span.line, f.fixable) for f in ts307] == [(5, True), (6, True), (7, False)]


def test_class_based_task(project):
    r = project({"a/tasks.py": "import celery\n\nclass Base(celery.Task):\n    def on_failure(self, *a): ...\n"})
    assert codes(r.findings) == ["TS108"]


def test_async_task_on_target_without_async(project):
    r = project(task_module("@shared_task\nasync def t(x): ...\n"), target="db")
    assert "TS107" not in codes(r.findings)
    from taskshift.config import Config
    from taskshift.engine import scan

    cfg = Config(root=r.config.root, targets={"noasync": {"backend": "x.Y", "supports_defer": True}})
    r2 = scan(cfg, None, target_name="noasync")
    assert "TS107" in codes(r2.findings)


def test_direct_call_of_bound_task_needs_a_person(project):
    files = task_module("@shared_task(bind=True)\ndef t(self, x):\n    return self.request.id\n")
    files["a/views.py"] = "from .tasks import t\n\ndef v():\n    t(1)\n"
    r = project(files)
    (f,) = by_code(r.findings, "TS307")
    assert f.severity is Severity.WARNING and not f.fixable
