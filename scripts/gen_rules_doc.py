"""Write docs/rules.md from the rule catalogue. Run with --check in CI."""

from __future__ import annotations

import sys
from pathlib import Path

from taskshift.rules import RULES

DOC = Path(__file__).resolve().parent.parent / "docs" / "rules.md"

GROUPS = [
    ("TS1", "Task definitions"),
    ("TS2", "Arguments and return values"),
    ("TS3", "Call sites"),
    ("TS4", "Project setup"),
    ("TS5", "Tests"),
]


def render() -> str:
    out = [
        "# Rules",
        "",
        "Every rule taskshift reports. Severity is the usual one; some findings are raised or",
        "lowered depending on the target backend (see `taskshift targets`).",
        "",
        "- **blocker**: the task cannot move without a design change.",
        "- **warning**: the task can move, but a person must check or change something.",
        "- **info**: a mechanical change, usually one `taskshift fix` makes.",
        "",
        "| Code | Name | Severity | Auto-fix | Summary |",
        "|---|---|---|---|---|",
    ]
    for code, rule in RULES.items():
        out.append(f"| [{code}](#{code.lower()}) | {rule.name} | {rule.severity} | {rule.fixable} | {rule.summary} |")
    for prefix, title in GROUPS:
        out += ["", f"## {title}"]
        for code, rule in RULES.items():
            if not code.startswith(prefix):
                continue
            out += [
                "",
                f"### {code}",
                "",
                f"**{rule.name}**: {rule.summary}. Severity: {rule.severity}. Auto-fix: {rule.fixable}.",
                "",
                rule.explanation.replace("\n", " "),
                "",
                "Before:",
                "",
                "```python",
                rule.before,
                "```",
                "",
                "After:",
                "",
                "```python",
                rule.after,
                "```",
            ]
    return "\n".join(out) + "\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        if not DOC.exists() or DOC.read_text(encoding="utf-8") != text:
            print("docs/rules.md is out of date; run python scripts/gen_rules_doc.py", file=sys.stderr)
            return 1
        return 0
    DOC.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
