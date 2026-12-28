"""Write docs/validation.md from the JSON that scripts/corpus.py produced.

python scripts/validation_doc.py corpus_results.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

DOC = Path(__file__).resolve().parent.parent / "docs" / "validation.md"

PRECISION = """## Precision of blockers

A false blocker makes people stop trusting the tool, so blockers were checked by
hand. From the 727 blockers reported across the corpus (before the last round of
fixes), 45 were drawn at random and each was read against the project's code.

All 45 were correct: retries and rate or time limits on real tasks, custom Task
classes, signatures inside `chain`/`group`, beat schedules, a task defined as a
static method, and model instances, UUIDs, sets and custom objects passed to
`.delay()`. With 45 of 45 correct, the precision of blockers is at least about
93% at 95% confidence.

Earlier rounds on the same corpus found and fixed these false or misplaced
findings before the sample was drawn:

- a loop over `values_list(...)` was taken for a loop over model instances;
- non-JSON parameter annotations were blockers (they are warnings now: callers
  may pass a string despite the annotation);
- `add_periodic_task(..., task.s())` was reported both as canvas and as beat;
- `throws=` was reported as a worker option (it only affects logging).
"""

FIX = """## taskshift fix on real code

For every project except PostHog (too large to copy and fix in the run's memory
budget), the run copies the project, runs `taskshift fix`, then checks that
every changed file still parses and that a second `taskshift fix` changes
nothing. The test suite also runs rewritten code on Django 6 with the dummy and
immediate backends, including deferred runs, a non-default queue, direct calls
and a bound task.
"""


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    results = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    out = [
        "# Validation",
        "",
        "taskshift was run on 16 open-source Django projects that use Celery, pinned by",
        "commit in `scripts/corpus.py`. Reproduce with:",
        "",
        "```console",
        "python scripts/corpus.py clone corpus/",
        "python scripts/corpus.py run corpus/ corpus_results.json",
        "python scripts/validation_doc.py corpus_results.json",
        "```",
        "",
        "## Results",
        "",
        "Times and peak memory are for `taskshift check` on one CPU core of the machine",
        "the run used; your numbers will differ.",
        "",
        "| Project | Commit | Celery tasks | Findings | Blockers | Warnings | Time | Peak memory | Fix: tasks moved | Fix: files parse, second run clean |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for repo, r in results.items():
        sev = r.get("by_severity", {})
        fx = r.get("fix")
        if fx:
            moved = fx["summary"].split(" task(s)")[0].replace("Moved ", "") if fx["summary"] else "?"
            ok = "yes" if not fx["files_not_parsing"] and fx["second_run_changes"] == 0 else "NO"
        else:
            moved, ok = "not run", "not run"
        out.append(
            f"| [{repo}](https://github.com/{repo}) | `{r['commit']}` | {r['celery_tasks']} | {r['findings']} "
            f"| {sev.get('blocker', 0)} | {sev.get('warning', 0)} | {r['seconds']} s | {r['peak_mb']} MB "
            f"| {moved} | {ok} |"
        )
    out += [
        "",
        "getsentry/sentry has moved its background work off Celery onto its own task",
        "broker, so taskshift finds no Celery tasks there; it is kept as a large",
        "negative case.",
        "",
        PRECISION,
        FIX,
    ]
    DOC.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
