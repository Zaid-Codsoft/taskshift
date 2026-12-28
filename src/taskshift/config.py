"""``[tool.taskshift]`` configuration in pyproject.toml."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on 3.10 only
    import tomli as tomllib  # type: ignore[import-not-found,unused-ignore]

from taskshift.models import Severity

FAIL_ON = ("blocker", "warning", "info", "never")
ROOT_MARKERS = ("pyproject.toml", "manage.py", "setup.cfg", "setup.py", ".git")


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    root: Path
    target: str = "db"
    select: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)
    per_file_ignores: dict[str, list[str]] = field(default_factory=dict)
    exclude: list[str] = field(default_factory=list)
    strict: bool = False
    fail_on: str = "blocker"
    baseline: str | None = None
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    source: Path | None = None

    @property
    def fail_severity(self) -> Severity | None:
        if self.fail_on == "never":
            return None
        return Severity(self.fail_on)


def find_root(start: Path) -> Path:
    start = start.resolve()
    directory = start if start.is_dir() else start.parent
    # The nearest directory with a project marker: a Django project's
    # manage.py usually sits next to (or is) the source root.
    for candidate in (directory, *directory.parents):
        if any((candidate / marker).exists() for marker in ROOT_MARKERS):
            return candidate
    return directory


def _str_list(value: Any, key: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"[tool.taskshift] {key} must be a list of strings")
    return list(value)


KNOWN_KEYS = {
    "target",
    "select",
    "ignore",
    "extend-ignore",
    "per-file-ignores",
    "exclude",
    "strict",
    "fail-on",
    "baseline",
    "targets",
}


def load_config(root: Path, path: Path | None = None, use_file: bool = True) -> Config:
    config = Config(root=root)
    if not use_file:
        return config
    file = path or root / "pyproject.toml"
    if not file.is_file():
        if path is not None:
            raise ConfigError(f"config file not found: {path}")
        return config
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{file}: {exc}") from exc
    if file.name == "pyproject.toml":
        section = data.get("tool", {}).get("taskshift", {})
    else:  # taskshift.toml: top level, or a [tool.taskshift] table
        section = data.get("tool", {}).get("taskshift", data)
    if not isinstance(section, dict):
        raise ConfigError("[tool.taskshift] must be a table")
    config.source = file
    unknown = sorted(set(section) - KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"[tool.taskshift] unknown key(s): {', '.join(unknown)}")
    if "target" in section:
        if not isinstance(section["target"], str):
            raise ConfigError("[tool.taskshift] target must be a string")
        config.target = section["target"]
    if "select" in section:
        config.select = _str_list(section["select"], "select")
    for key in ("ignore", "extend-ignore"):
        if key in section:
            config.ignore += _str_list(section[key], key)
    if "exclude" in section:
        config.exclude = _str_list(section["exclude"], "exclude")
    if "per-file-ignores" in section:
        pfi = section["per-file-ignores"]
        if not isinstance(pfi, dict):
            raise ConfigError("[tool.taskshift] per-file-ignores must be a table of glob = [codes]")
        config.per_file_ignores = {str(k): _str_list(v, f"per-file-ignores.{k}") for k, v in pfi.items()}
    if "strict" in section:
        if not isinstance(section["strict"], bool):
            raise ConfigError("[tool.taskshift] strict must be true or false")
        config.strict = section["strict"]
    if "fail-on" in section:
        value = section["fail-on"]
        if value not in FAIL_ON:
            raise ConfigError(f"[tool.taskshift] fail-on must be one of {', '.join(FAIL_ON)}")
        config.fail_on = value
    if "baseline" in section:
        if not isinstance(section["baseline"], str):
            raise ConfigError("[tool.taskshift] baseline must be a path string")
        config.baseline = section["baseline"]
    if "targets" in section:
        targets = section["targets"]
        if not isinstance(targets, dict):
            raise ConfigError("[tool.taskshift.targets] must be a table")
        config.targets = targets
    return config
