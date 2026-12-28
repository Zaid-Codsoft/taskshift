"""The scan pipeline shared by the CLI and the Python API."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from taskshift.analyze import Analysis, SettingUse, Usage, analyze
from taskshift.config import Config
from taskshift.filters import (
    apply_baseline,
    apply_per_file_ignores,
    apply_select,
    apply_suppressions,
    load_baseline,
)
from taskshift.models import CallSite, Finding
from taskshift.project import ParsedFile, load_project
from taskshift.rules import Checker
from taskshift.targets import Target, resolve_target


@dataclass
class ScanResult:
    config: Config
    target: Target
    analysis: Analysis
    all_findings: list[Finding]  # before any filtering: what the fixer must respect
    findings: list[Finding]  # after select/ignore, suppressions and baseline
    suppressed: int = 0
    baselined: int = 0
    load_errors: list[str] = field(default_factory=list)


def scan(
    config: Config,
    paths: Sequence[Path] | None = None,
    *,
    target_name: str | None = None,
    select: Sequence[str] = (),
    ignore: Sequence[str] = (),
    strict: bool | None = None,
    baseline: Path | None = None,
    keep_files: bool = True,
) -> ScanResult:
    target = resolve_target(target_name or config.target, config.targets)
    project = load_project(config.root, list(paths) if paths else None, config.exclude)
    strict_mode = config.strict if strict is None else strict
    checker: Checker | None = None

    def listener(
        analysis: Analysis, pf: ParsedFile, calls: list[CallSite], usages: list[Usage], settings: list[SettingUse]
    ) -> None:
        nonlocal checker
        if checker is None:
            checker = Checker(analysis, target, strict_mode)
        checker.consume(pf, calls, usages, settings)

    # The fixer needs every file's syntax tree; checking alone does not, so
    # files are released as soon as their findings exist.
    analysis = analyze(project, None if keep_files else listener)
    if checker is None:
        checker = Checker(analysis, target, strict_mode)
    all_findings = checker.run()
    findings = apply_select(all_findings, list(select) or config.select, [*config.ignore, *ignore])
    findings = apply_per_file_ignores(findings, config.per_file_ignores)
    texts = {pf.source.relpath: pf.source.text for pf in project.files}
    findings, suppressed = apply_suppressions(findings, texts)
    baselined = 0
    baseline_path = baseline or (config.root / config.baseline if config.baseline else None)
    if baseline_path is not None and (baseline is not None or baseline_path.exists()):
        findings, baselined = apply_baseline(findings, load_baseline(baseline_path))
    errors = [f"{s.relpath}: {s.error}" for s in project.errors]
    return ScanResult(
        config=config,
        target=target,
        analysis=analysis,
        all_findings=all_findings,
        findings=findings,
        suppressed=suppressed,
        baselined=baselined,
        load_errors=errors,
    )
