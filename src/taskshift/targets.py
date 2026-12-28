"""Backend target profiles.

Which findings block a migration depends on the backend the tasks will run on.
Each profile records the ``django.tasks`` backend feature flags
(``supports_defer``, ``supports_priority``, ``supports_get_result``,
``supports_async_task``). The values are defaults for the named backend and can
be overridden in ``[tool.taskshift.targets.<name>]``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class Target:
    name: str
    description: str
    backend_path: str
    supports_defer: bool
    supports_priority: bool
    supports_get_result: bool
    supports_async_task: bool
    # Extra INSTALLED_APPS entry the backend needs, if any.
    installed_app: str | None = None


BUILTIN_TARGETS: dict[str, Target] = {
    "db": Target(
        name="db",
        description="database backend (django-tasks-db)",
        backend_path="django_tasks_db.DatabaseBackend",
        supports_defer=True,
        supports_priority=True,
        supports_get_result=True,
        supports_async_task=True,
        installed_app="django_tasks_db",
    ),
    "celery": Target(
        name="celery",
        description="Celery workers behind the django.tasks API (django-tasks-celery)",
        backend_path="django_tasks_celery.CeleryBackend",
        supports_defer=True,
        supports_priority=True,
        supports_get_result=True,
        supports_async_task=True,
    ),
    "rq": Target(
        name="rq",
        description="RQ backend (django-tasks-rq)",
        backend_path="django_tasks_rq.RQBackend",
        supports_defer=True,
        supports_priority=False,
        supports_get_result=True,
        supports_async_task=True,
        installed_app="django_rq",
    ),
    "immediate": Target(
        name="immediate",
        description="ImmediateBackend (development and tests)",
        backend_path="django.tasks.backends.immediate.ImmediateBackend",
        supports_defer=False,
        supports_priority=True,
        supports_get_result=False,
        supports_async_task=True,
    ),
}

_FLAGS = ("supports_defer", "supports_priority", "supports_get_result", "supports_async_task")


class TargetError(ValueError):
    pass


def resolve_target(name: str, custom: dict[str, dict[str, Any]] | None = None) -> Target:
    """Return the named target, applying any ``[tool.taskshift.targets]`` overrides."""
    custom = custom or {}
    base = BUILTIN_TARGETS.get(name)
    override = custom.get(name)
    if base is None and override is None:
        known = ", ".join(sorted(set(BUILTIN_TARGETS) | set(custom)))
        raise TargetError(f"unknown target {name!r} (known: {known})")
    if override is None:
        assert base is not None
        return base
    if not isinstance(override, dict):
        raise TargetError(f"[tool.taskshift.targets.{name}] must be a table")
    if base is None:
        base = Target(
            name=name,
            description=f"custom target {name}",
            backend_path=str(override.get("backend", "")),
            supports_defer=False,
            supports_priority=False,
            supports_get_result=False,
            supports_async_task=False,
        )
    changes: dict[str, Any] = {}
    for key, value in override.items():
        if key in _FLAGS:
            if not isinstance(value, bool):
                raise TargetError(f"[tool.taskshift.targets.{name}] {key} must be true or false")
            changes[key] = value
        elif key == "backend":
            if not isinstance(value, str):
                raise TargetError(f"[tool.taskshift.targets.{name}] backend must be a string")
            changes["backend_path"] = value
        elif key == "description":
            changes["description"] = str(value)
        elif key == "installed_app":
            changes["installed_app"] = str(value) if value else None
        else:
            raise TargetError(f"[tool.taskshift.targets.{name}] unknown key {key!r}")
    return replace(base, **changes)
