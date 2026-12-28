"""Command line interface: taskshift check | report | fix | explain."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from taskshift import __version__, output, report
from taskshift.config import FAIL_ON, Config, ConfigError, find_root, load_config
from taskshift.engine import ScanResult, scan
from taskshift.filters import BaselineError, write_baseline
from taskshift.fixer import fix, write_changes
from taskshift.models import Severity
from taskshift.rules import RULES
from taskshift.targets import BUILTIN_TARGETS, TargetError

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2


def _codes(value: str) -> list[str]:
    return [c.strip().upper() for c in value.split(",") if c.strip()]


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("paths", nargs="*", type=Path, help="files or directories (default: the project root)")
    p.add_argument("--target", help=f"backend profile: {', '.join(BUILTIN_TARGETS)} or one from config (default: db)")
    p.add_argument("--strict", action="store_true", default=None, help="also report arguments whose type is unknown")
    p.add_argument("--config", type=Path, help="config file (default: pyproject.toml in the project root)")
    p.add_argument("--no-config", action="store_true", help="ignore pyproject.toml")
    p.add_argument("--exclude", action="append", default=[], help="glob of paths to skip (repeatable)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taskshift",
        description="Find what breaks when a Django project moves from Celery to django.tasks, and fix what can be fixed.",
    )
    parser.add_argument("--version", action="version", version=f"taskshift {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    c = sub.add_parser("check", help="report findings")
    _common(c)
    c.add_argument("--select", type=_codes, default=[], help="only these codes or prefixes, e.g. TS2,TS304")
    c.add_argument("--ignore", type=_codes, default=[], help="skip these codes or prefixes")
    c.add_argument("--format", choices=["text", "json", "sarif", "github"], default="text")
    c.add_argument("--output", "-o", type=Path, help="write the report to a file")
    c.add_argument("--fail-on", choices=FAIL_ON, help="lowest severity that makes the exit code 1 (default: blocker)")
    c.add_argument("--baseline", type=Path, help="hide findings recorded in this baseline file")
    c.add_argument("--write-baseline", type=Path, metavar="FILE", help="record the current findings and exit 0")
    c.add_argument("--statistics", action="store_true", help="count findings per code")
    c.add_argument("--quiet", "-q", action="store_true", help="print findings only, no summary")
    c.add_argument("--color", choices=["auto", "always", "never"], default="auto")

    r = sub.add_parser("report", help="per-task readiness report")
    _common(r)
    r.add_argument("--format", choices=["markdown", "html", "json", "badge"], default="markdown")
    r.add_argument("--output", "-o", type=Path, help="write the report to a file")
    r.add_argument("--fail-under", type=int, metavar="PERCENT", help="exit 1 if readiness is below this")

    f = sub.add_parser("fix", help="rewrite the tasks that can move without a person")
    _common(f)
    f.add_argument("--diff", action="store_true", help="show the changes instead of writing them (exit 1 if any)")
    f.add_argument("--verbose", "-v", action="store_true", help="say why each skipped task was skipped")

    e = sub.add_parser("explain", help="explain a rule")
    e.add_argument("code", nargs="?", help="rule code, e.g. TS304")
    e.add_argument("--list", action="store_true", help="list every rule")

    sub.add_parser("targets", help="list backend target profiles")
    return parser


def _load(args: argparse.Namespace) -> Config:
    start = args.paths[0] if args.paths else Path.cwd()
    root = find_root(start)
    config = load_config(root, args.config, use_file=not args.no_config)
    config.exclude = [*config.exclude, *args.exclude]
    return config


def _emit(text: str, dest: Path | None) -> None:
    if dest is None:
        sys.stdout.write(text)
    else:
        dest.write_text(text, encoding="utf-8")


def _warn_errors(result: ScanResult) -> None:
    for err in result.load_errors:
        print(f"taskshift: skipped {err}", file=sys.stderr)


def cmd_check(args: argparse.Namespace) -> int:
    config = _load(args)
    if args.fail_on:
        config.fail_on = args.fail_on
    baseline = None if args.write_baseline else args.baseline
    if args.write_baseline:
        config.baseline = None
    result = scan(
        config,
        args.paths or None,
        target_name=args.target,
        select=args.select,
        ignore=args.ignore,
        strict=args.strict,
        baseline=baseline,
        keep_files=False,
    )
    _warn_errors(result)
    if args.write_baseline:
        write_baseline(args.write_baseline, result.findings)
        print(f"Wrote {len(result.findings)} finding(s) to {args.write_baseline}.", file=sys.stderr)
        return EXIT_OK
    findings = result.findings
    if args.format == "text":
        color = args.color == "always" or (
            args.color == "auto" and args.output is None and sys.stdout.isatty() and "NO_COLOR" not in os.environ
        )
        text = output.to_text(findings, color=color)
        if args.statistics:
            text = output.statistics(findings)
        if not args.quiet:
            tasks = [t for t in result.analysis.tasks.values()]
            sites = len(result.analysis.calls) + sum(result.analysis.call_counts.values())
            text += (
                f"{output.summary(findings, result.suppressed, result.baselined)}\n"
                f"Scanned {len(tasks)} task(s) and {sites} call site(s); target: {result.target.name}.\n"
            )
        _emit(text, args.output)
    elif args.format == "json":
        _emit(output.to_json(findings), args.output)
    elif args.format == "sarif":
        _emit(output.to_sarif(findings), args.output)
    else:
        _emit(output.to_github(findings), args.output)
    fail = config.fail_severity
    if fail is not None and any(f.severity.rank >= fail.rank for f in findings):
        return EXIT_FINDINGS
    return EXIT_OK


def cmd_report(args: argparse.Namespace) -> int:
    config = _load(args)
    result = scan(config, args.paths or None, target_name=args.target, strict=args.strict, keep_files=False)
    _warn_errors(result)
    r = report.readiness(result.analysis, result.findings, result.target)
    render = {
        "markdown": report.to_markdown,
        "html": report.to_html,
        "json": report.to_json,
        "badge": report.badge,
    }[args.format]
    _emit(render(r), args.output)
    if args.fail_under is not None and r.score < args.fail_under:
        print(f"taskshift: readiness {r.score}% is below {args.fail_under}%", file=sys.stderr)
        return EXIT_FINDINGS
    return EXIT_OK


def cmd_fix(args: argparse.Namespace) -> int:
    config = _load(args)
    # Always analyse the whole project, so a task is only moved together with
    # every call site; write only inside the paths that were asked for.
    result = scan(config, None, target_name=args.target, strict=args.strict)
    _warn_errors(result)
    writable: set[str] | None = None
    if args.paths:
        roots = [p.resolve() for p in args.paths]
        writable = {
            pf.source.relpath
            for pf in result.analysis.project.files
            if any(pf.source.path == r or r in pf.source.path.parents for r in roots)
        }
    outcome = fix(result.analysis, result.all_findings, result.target, writable)
    for err in outcome.errors:
        print(f"taskshift: {err}", file=sys.stderr)
    if args.diff:
        for change in outcome.changes:
            sys.stdout.write(change.diff())
    else:
        write_changes(outcome)
    verb = "Would move" if args.diff else "Moved"
    print(
        f"{verb} {len(outcome.migrated)} task(s) to django.tasks in {len(outcome.changes)} file(s); "
        f"{len(outcome.skipped)} task(s) need a person.",
        file=sys.stderr,
    )
    if outcome.changes and not args.diff:
        print("Run your formatter and import sorter on the changed files.", file=sys.stderr)
    if args.verbose:
        for task in sorted(outcome.skipped):
            print(f"  {task}:", file=sys.stderr)
            for reason in outcome.skipped[task]:
                print(f"    {reason}", file=sys.stderr)
    if outcome.errors:
        return EXIT_ERROR
    if args.diff and outcome.changes:
        return EXIT_FINDINGS
    return EXIT_OK


def cmd_explain(args: argparse.Namespace) -> int:
    if args.list or not args.code:
        for code, rule in RULES.items():
            print(f"{code}  {rule.severity!s:8s} fix:{rule.fixable:9s} {rule.summary}")
        return EXIT_OK
    code = args.code.upper()
    found = RULES.get(code)
    if found is None:
        print(f"taskshift: unknown rule {args.code!r}; see `taskshift explain --list`", file=sys.stderr)
        return EXIT_ERROR
    rule = found
    print(f"{rule.code} {rule.name}")
    print(f"Severity: {rule.severity}    Auto-fix: {rule.fixable}")
    print()
    print(rule.summary + ".")
    print()
    print(rule.explanation)
    print()
    print("Before:")
    print(_indent(rule.before))
    print()
    print("After:")
    print(_indent(rule.after))
    return EXIT_OK


def cmd_targets(args: argparse.Namespace) -> int:
    for t in BUILTIN_TARGETS.values():
        flags = [
            f"defer={'yes' if t.supports_defer else 'no'}",
            f"priority={'yes' if t.supports_priority else 'no'}",
            f"get_result={'yes' if t.supports_get_result else 'no'}",
            f"async={'yes' if t.supports_async_task else 'no'}",
        ]
        print(f"{t.name:10s} {t.backend_path}")
        print(f"{'':10s} {t.description}; {' '.join(flags)}")
    return EXIT_OK


def _indent(text: str) -> str:
    return "\n".join(f"    {line}" if line else "" for line in text.splitlines())


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_ERROR
    handlers = {
        "check": cmd_check,
        "report": cmd_report,
        "fix": cmd_fix,
        "explain": cmd_explain,
        "targets": cmd_targets,
    }
    try:
        return handlers[args.command](args)
    except (ConfigError, TargetError, BaselineError) as exc:
        print(f"taskshift: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    except BrokenPipeError:  # pragma: no cover - e.g. piped into head
        return EXIT_OK


__all__ = ["Severity", "main"]
