"""Select/ignore, per-file ignores, inline suppressions and baselines."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from taskshift.models import Finding

SUPPRESS_RE = re.compile(r"#\s*taskshift:\s*ignore(?:\[(?P<codes>[A-Za-z0-9_,\s]+)\])?", re.IGNORECASE)
FILE_SUPPRESS_RE = re.compile(r"#\s*taskshift:\s*ignore-file\b", re.IGNORECASE)
BASELINE_VERSION = 1


def code_matches(code: str, patterns: Iterable[str]) -> bool:
    """``TS2`` matches TS201..TS208, ``TS304`` matches itself, ``ALL`` matches all."""
    for pattern in patterns:
        p = pattern.strip().upper()
        if p == "ALL" or code.startswith(p):
            return True
    return False


def apply_select(findings: list[Finding], select: list[str], ignore: list[str]) -> list[Finding]:
    out = findings
    if select:
        out = [f for f in out if code_matches(f.code, select)]
    if ignore:
        out = [f for f in out if not code_matches(f.code, ignore)]
    return out


def apply_per_file_ignores(findings: list[Finding], per_file: dict[str, list[str]]) -> list[Finding]:
    if not per_file:
        return findings
    out = []
    for f in findings:
        drop = False
        for glob, codes in per_file.items():
            if fnmatch.fnmatch(f.path, glob) and code_matches(f.code, codes):
                drop = True
                break
        if not drop:
            out.append(f)
    return out


def apply_suppressions(findings: list[Finding], texts: dict[str, str]) -> tuple[list[Finding], int]:
    """Drop findings on lines carrying ``# taskshift: ignore[...]``."""
    lines_cache: dict[str, list[str]] = {}
    kept: list[Finding] = []
    suppressed = 0
    for f in findings:
        text = texts.get(f.path)
        if text is None:
            kept.append(f)
            continue
        if FILE_SUPPRESS_RE.search(text):
            suppressed += 1
            continue
        lines = lines_cache.setdefault(f.path, text.splitlines())
        hit = False
        for lineno in {f.span.line, f.span.end_line}:
            if 1 <= lineno <= len(lines):
                m = SUPPRESS_RE.search(lines[lineno - 1])
                if m:
                    codes = m.group("codes")
                    if codes is None or code_matches(f.code, [c for c in re.split(r"[,\s]+", codes) if c]):
                        hit = True
                        break
        if hit:
            suppressed += 1
        else:
            kept.append(f)
    return kept, suppressed


def fingerprint(f: Finding) -> str:
    """Stable across line moves: code, file, task and message."""
    raw = "\x1f".join([f.code, f.path, f.task or "", f.message])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def write_baseline(path: Path, findings: list[Finding]) -> None:
    counts = Counter(fingerprint(f) for f in findings)
    data = {
        "version": BASELINE_VERSION,
        "tool": "taskshift",
        "findings": [{"fingerprint": fp, "count": n} for fp, n in sorted(counts.items())],
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class BaselineError(ValueError):
    pass


def load_baseline(path: Path) -> Counter[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BaselineError(f"baseline file not found: {path}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BaselineError(f"baseline file is not valid JSON: {path}") from exc
    if not isinstance(data, dict) or data.get("version") != BASELINE_VERSION:
        raise BaselineError(f"unsupported baseline format in {path}")
    counts: Counter[str] = Counter()
    for item in data.get("findings", []):
        if isinstance(item, dict) and isinstance(item.get("fingerprint"), str):
            counts[item["fingerprint"]] += int(item.get("count", 1))
    return counts


def apply_baseline(findings: list[Finding], baseline: Counter[str]) -> tuple[list[Finding], int]:
    remaining = Counter(baseline)
    kept = []
    matched = 0
    for f in findings:
        fp = fingerprint(f)
        if remaining[fp] > 0:
            remaining[fp] -= 1
            matched += 1
        else:
            kept.append(f)
    return kept, matched
