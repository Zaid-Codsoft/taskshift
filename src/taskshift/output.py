"""Finding output formats: text, JSON, SARIF 2.1.0, GitHub annotations."""

from __future__ import annotations

import json
from collections import Counter

from taskshift import __version__
from taskshift.models import Finding, Severity
from taskshift.rules import RULES

DOCS_URL = "https://github.com/Zaid-Codsoft/taskshift/blob/main/docs/rules.md"


def to_text(findings: list[Finding], *, color: bool = False, show_fixes: bool = True) -> str:
    def paint(s: str, code: str) -> str:
        return f"\033[{code}m{s}\033[0m" if color else s

    sev_color = {Severity.BLOCKER: "1;31", Severity.WARNING: "33", Severity.INFO: "36"}
    lines = []
    for f in findings:
        loc = paint(f"{f.path}:{f.span.line}:{f.span.column}:", "1")
        sev = paint(str(f.severity), sev_color[f.severity])
        fix = " [fix]" if f.fixable and show_fixes else ""
        line = f"{loc} {paint(f.code, '1')} {sev}{fix} {f.message}"
        if f.suggestion:
            line += f"\n    hint: {f.suggestion}"
        lines.append(line)
    return "\n".join(lines) + ("\n" if lines else "")


def summary(findings: list[Finding], suppressed: int = 0, baselined: int = 0) -> str:
    if not findings:
        text = "No findings."
    else:
        c = Counter(f.severity for f in findings)
        fixable = sum(1 for f in findings if f.fixable)
        parts = [
            f"{c.get(Severity.BLOCKER, 0)} blocker(s)",
            f"{c.get(Severity.WARNING, 0)} warning(s)",
            f"{c.get(Severity.INFO, 0)} info",
        ]
        text = f"Found {len(findings)} finding(s): {', '.join(parts)}. {fixable} can be fixed with `taskshift fix`."
    extra = []
    if suppressed:
        extra.append(f"{suppressed} suppressed inline")
    if baselined:
        extra.append(f"{baselined} in the baseline")
    if extra:
        text += f" ({', '.join(extra)})"
    return text


def statistics(findings: list[Finding]) -> str:
    c = Counter(f.code for f in findings)
    rows = [f"{n:5d}  {code}  {RULES[code].summary}" for code, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))]
    return "\n".join(rows) + ("\n" if rows else "")


def _finding_dict(f: Finding) -> dict[str, object]:
    return {
        "code": f.code,
        "severity": str(f.severity),
        "message": f.message,
        "path": f.path,
        "line": f.span.line,
        "column": f.span.column,
        "end_line": f.span.end_line,
        "end_column": f.span.end_column,
        "task": f.task,
        "fixable": f.fixable,
        "suggestion": f.suggestion,
    }


def to_json(findings: list[Finding]) -> str:
    return (
        json.dumps(
            {"tool": "taskshift", "version": __version__, "findings": [_finding_dict(f) for f in findings]},
            indent=2,
        )
        + "\n"
    )


_SARIF_LEVEL = {Severity.BLOCKER: "error", Severity.WARNING: "warning", Severity.INFO: "note"}


def to_sarif(findings: list[Finding]) -> str:
    used = sorted({f.code for f in findings})
    rules = []
    for code in used:
        rule = RULES[code]
        rules.append(
            {
                "id": code,
                "name": rule.name,
                "shortDescription": {"text": rule.summary},
                "fullDescription": {"text": rule.explanation},
                "helpUri": f"{DOCS_URL}#{code.lower()}",
                "defaultConfiguration": {"level": _SARIF_LEVEL[rule.severity]},
            }
        )
    index = {code: i for i, code in enumerate(used)}
    results = []
    for f in findings:
        result: dict[str, object] = {
            "ruleId": f.code,
            "ruleIndex": index[f.code],
            "level": _SARIF_LEVEL[f.severity],
            "message": {"text": f.message + (f" Hint: {f.suggestion}." if f.suggestion else "")},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": f.path, "uriBaseId": "%SRCROOT%"},
                        "region": {
                            "startLine": f.span.line,
                            "startColumn": f.span.column,
                            "endLine": f.span.end_line,
                            "endColumn": f.span.end_column,
                        },
                    }
                }
            ],
            "properties": {"severity": str(f.severity), "fixable": f.fixable},
        }
        if f.task:
            result["properties"]["task"] = f.task  # type: ignore[index]
        results.append(result)
    doc = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "taskshift",
                        "version": __version__,
                        "informationUri": "https://github.com/Zaid-Codsoft/taskshift",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(doc, indent=2) + "\n"


def _gh_escape(text: str, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def to_github(findings: list[Finding]) -> str:
    level = {Severity.BLOCKER: "error", Severity.WARNING: "warning", Severity.INFO: "notice"}
    lines = []
    for f in findings:
        props = (
            f"file={_gh_escape(f.path, True)},line={f.span.line},col={f.span.column},"
            f"endLine={f.span.end_line},title={_gh_escape(f.code + ' ' + RULES[f.code].name, True)}"
        )
        msg = f.message + (f" Hint: {f.suggestion}." if f.suggestion else "")
        lines.append(f"::{level[f.severity]} {props}::{_gh_escape(msg)}")
    return "\n".join(lines) + ("\n" if lines else "")
