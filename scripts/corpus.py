"""Run taskshift over a corpus of real Django + Celery projects.

    python scripts/corpus.py clone DIR          # shallow clones at the pinned commits
    python scripts/corpus.py run DIR OUT.json   # check, time, memory and fix stats per project

The fix step works on a copy of each project and checks that every changed
file still parses and that a second `taskshift fix` changes nothing.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

CORPUS = [
    ("cookiecutter/cookiecutter-django", "23f1fb8c3613"),
    ("openwisp/openwisp-controller", "227fc06c3ca4"),
    ("paperless-ngx/paperless-ngx", "63f3258b67a5"),
    ("wger-project/wger", "d4ce46b9e8ea"),
    ("kaleidos-ventures/taiga-back", "105f952885cf"),
    ("makeplane/plane", "e20ae6edc0ac"),
    ("readthedocs/readthedocs.org", "6c0aa69f8082"),
    ("mozilla/kitsune", "b17e2457a9e6"),
    ("pretalx/pretalx", "4df507af0960"),
    ("pretix/pretix", "8dcb625506a1"),
    ("WeblateOrg/weblate", "e61cf592ac03"),
    ("mozilla/addons-server", "9274e9453490"),
    ("saleor/saleor", "30e96205b5ec"),
    ("openedx/edx-platform", "30670604b22d"),
    ("getsentry/sentry", "448f17c53d6c"),
    ("PostHog/posthog", "91bf421c3992"),
]


# Too large to copy and fix in the corpus run's memory budget.
NO_FIX = {"PostHog/posthog"}


def name(repo: str) -> str:
    return repo.replace("/", "_")


def clone(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for repo, commit in CORPUS:
        dest = directory / name(repo)
        if dest.exists():
            continue
        subprocess.run(["git", "init", "-q", str(dest)], check=True)
        subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", f"https://github.com/{repo}"], check=True)
        # Short hashes cannot be fetched directly; fetch the default branch and check out.
        subprocess.run(["git", "-C", str(dest), "fetch", "-q", "--depth", "200", "origin"], check=True)
        subprocess.run(["git", "-C", str(dest), "checkout", "-q", commit], check=True)


def _taskshift(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "taskshift", *args], capture_output=True, text=True)


# Runs one command and prints its peak memory, so each project is measured alone.
_MEASURE = (
    "import resource, subprocess, sys\n"
    "code = subprocess.call(sys.argv[1:])\n"
    "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, file=sys.stderr)\n"
    "sys.exit(code)\n"
)


def _check(project: Path) -> dict[str, object]:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as handle:
        out = Path(handle.name)
    start = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _MEASURE,
            sys.executable,
            "-m",
            "taskshift",
            "check",
            str(project),
            "--no-config",
            "--format",
            "json",
            "--fail-on",
            "never",
            "-o",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    seconds = time.monotonic() - start
    peak_kb = int(proc.stderr.strip().splitlines()[-1])
    findings = json.loads(out.read_text(encoding="utf-8"))["findings"]
    out.unlink()
    return {
        "seconds": round(seconds, 1),
        "peak_mb": peak_kb // 1024,
        "findings": len(findings),
        "by_severity": dict(Counter(f["severity"] for f in findings)),
        "by_code": dict(sorted(Counter(f["code"] for f in findings).items())),
        "celery_tasks": sum(1 for f in findings if f["code"] == "TS101"),
    }


def _fix(project: Path) -> dict[str, object]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / project.name
        shutil.copytree(project, copy, symlinks=True, ignore=shutil.ignore_patterns(".git", "node_modules"))
        before = {p: p.read_bytes() for p in copy.rglob("*.py")}
        proc = _taskshift("fix", str(copy), "--no-config")
        changed = [p for p, data in before.items() if p.exists() and p.read_bytes() != data]
        broken = []
        for path in changed:
            try:
                ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                broken.append(str(path.relative_to(copy)))
        again = _taskshift("fix", str(copy), "--no-config", "--diff")
        summary = proc.stderr.strip().splitlines()
        return {
            "summary": next((line for line in summary if line.startswith("Moved")), ""),
            "files_changed": len(changed),
            "files_not_parsing": broken,
            "second_run_changes": again.stdout.count("\n+++ "),
        }


def run(directory: Path, out: Path) -> None:
    # Resume: projects already in the output file are kept.
    results = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    for repo, commit in CORPUS:
        if repo in results:
            continue
        project = directory / name(repo)
        if not project.exists():
            print(f"skip {repo}: not cloned", file=sys.stderr)
            continue
        entry: dict[str, object] = {"commit": commit}
        entry.update(_check(project))
        if repo not in NO_FIX:
            entry["fix"] = _fix(project)
        results[repo] = entry
        print(repo, json.dumps(entry), file=sys.stderr)
        out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "clone":
        clone(Path(argv[1]))
        return 0
    if len(argv) >= 3 and argv[0] == "run":
        run(Path(argv[1]), Path(argv[2]))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
