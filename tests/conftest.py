from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from taskshift.config import Config
from taskshift.engine import ScanResult, scan
from taskshift.models import Finding

FIXTURES = Path(__file__).parent / "fixtures"


def write_project(root: Path, files: dict[str, str]) -> Path:
    (root / "manage.py").write_text("# django project\n", encoding="utf-8")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        # Every directory under the root becomes a package unless it says otherwise.
        parent = path.parent
        while parent != root:
            init = parent / "__init__.py"
            if not init.exists():
                init.write_text("", encoding="utf-8")
            parent = parent.parent
    return root


@pytest.fixture
def project(tmp_path: Path) -> Callable[..., ScanResult]:
    def run(files: dict[str, str], target: str = "db", strict: bool = False, **kw: object) -> ScanResult:
        write_project(tmp_path, files)
        return scan(Config(root=tmp_path), None, target_name=target, strict=strict, **kw)  # type: ignore[arg-type]

    return run


def codes(findings: list[Finding]) -> list[str]:
    return [f.code for f in findings]


def by_code(findings: list[Finding], code: str) -> list[Finding]:
    return [f for f in findings if f.code == code]
