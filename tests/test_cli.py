from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import FIXTURES, write_project
from taskshift.cli import main
from taskshift.config import ConfigError, find_root, load_config
from taskshift.rules import RULES
from taskshift.targets import TargetError, resolve_target

SHOP = FIXTURES / "shop"


def test_check_text_and_exit_code(capsys):
    assert main(["check", str(SHOP), "--no-config"]) == 1
    out = capsys.readouterr().out
    assert "TS304 blocker" in out
    assert "Scanned" in out and "target: db" in out


def test_fail_on_never_and_info(capsys):
    assert main(["check", str(SHOP), "--no-config", "--fail-on", "never"]) == 0
    assert main(["check", str(SHOP), "--no-config", "--select", "TS101", "--fail-on", "info"]) == 1
    assert main(["check", str(SHOP), "--no-config", "--select", "TS101"]) == 0
    capsys.readouterr()


def test_json_sarif_github(tmp_path, capsys):
    out = tmp_path / "out.json"
    main(["check", str(SHOP), "--no-config", "--format", "json", "-o", str(out)])
    data = json.loads(out.read_text())
    assert data["tool"] == "taskshift" and data["findings"]
    assert {"code", "severity", "path", "line", "column", "task", "fixable"} <= set(data["findings"][0])

    sarif = tmp_path / "out.sarif"
    main(["check", str(SHOP), "--no-config", "--format", "sarif", "-o", str(sarif)])
    doc = json.loads(sarif.read_text())
    run = doc["runs"][0]
    assert doc["version"] == "2.1.0"
    ids = [r["id"] for r in run["tool"]["driver"]["rules"]]
    assert all(res["ruleId"] == ids[res["ruleIndex"]] for res in run["results"])
    assert {res["level"] for res in run["results"]} <= {"error", "warning", "note"}

    main(["check", str(SHOP), "--no-config", "--format", "github"])
    lines = capsys.readouterr().out.splitlines()
    assert lines and all(line.startswith(("::error ", "::warning ", "::notice ")) for line in lines)


def test_statistics(capsys):
    main(["check", str(SHOP), "--no-config", "--statistics", "-q"])
    out = capsys.readouterr().out
    assert "TS101" in out and "Celery task decorator" in out


def test_select_ignore_prefixes(capsys):
    main(["check", str(SHOP), "--no-config", "--select", "TS2", "-q", "--fail-on", "never"])
    out = capsys.readouterr().out
    codes = {line.split()[1] for line in out.splitlines() if line and not line.startswith(" ")}
    assert codes and all(c.startswith("TS2") for c in codes)


def test_report_formats(tmp_path, capsys):
    assert main(["report", str(SHOP), "--no-config"]) == 0
    md = capsys.readouterr().out
    assert "Readiness:" in md and "| `send_receipt`" in md
    main(["report", str(SHOP), "--no-config", "--format", "json"])
    data = json.loads(capsys.readouterr().out)
    assert set(data["counts"]) == {"ready", "needs work", "blocked", "migrated"}
    assert sum(data["counts"].values()) == len(data["tasks"]) == 10
    main(["report", str(SHOP), "--no-config", "--format", "html", "-o", str(tmp_path / "r.html")])
    assert "<table>" in (tmp_path / "r.html").read_text()
    main(["report", str(SHOP), "--no-config", "--format", "badge"])
    badge = json.loads(capsys.readouterr().out)
    assert badge["schemaVersion"] == 1 and badge["message"].endswith("%")
    assert main(["report", str(SHOP), "--no-config", "--fail-under", "100"]) == 1


def test_explain(capsys):
    assert main(["explain", "ts304"]) == 0
    out = capsys.readouterr().out
    assert "TS304 canvas" in out and "Before:" in out
    assert main(["explain", "--list"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == len(RULES)
    assert main(["explain", "TS999"]) == 2


def test_targets(capsys):
    assert main(["targets"]) == 0
    assert "django_tasks_db.DatabaseBackend" in capsys.readouterr().out


def test_unknown_target_is_an_error(capsys):
    assert main(["check", str(SHOP), "--no-config", "--target", "nope"]) == 2
    assert "unknown target" in capsys.readouterr().err


def test_baseline_roundtrip(tmp_path, capsys):
    base = tmp_path / "base.json"
    assert main(["check", str(SHOP), "--no-config", "--write-baseline", str(base)]) == 0
    assert main(["check", str(SHOP), "--no-config", "--baseline", str(base)]) == 0
    assert "No findings" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    assert main(["check", str(SHOP), "--no-config", "--baseline", str(bad)]) == 2


def test_inline_and_file_suppression(tmp_path, capsys):
    write_project(
        tmp_path,
        {
            "proj/settings.py": "TASKS = {'default': {'BACKEND': 'django_tasks_db.DatabaseBackend'}}\n",
            "a/tasks.py": (
                "from celery import shared_task\n\n"
                "@shared_task(rate_limit='1/s')  # taskshift: ignore[TS105]\ndef t(): ...\n\n"
                "@shared_task(max_retries=2)  # taskshift: ignore\ndef u(): ...\n"
            ),
            "b/tasks.py": "# taskshift: ignore-file\nfrom celery import shared_task\n\n@shared_task(max_retries=1)\ndef v(): ...\n",
        },
    )
    assert main(["check", str(tmp_path), "--no-config"]) == 0
    out = capsys.readouterr().out
    assert "TS105" not in out and "TS104" not in out
    assert "suppressed inline" in out


def test_config_file(tmp_path, capsys):
    write_project(
        tmp_path,
        {
            "a/tasks.py": "from celery import shared_task\n\n@shared_task(priority=3)\ndef t(): ...\n",
            "legacy/tasks.py": "from celery import shared_task\n\n@shared_task(max_retries=1)\ndef old(): ...\n",
        },
    )
    (tmp_path / "pyproject.toml").write_text(
        "[tool.taskshift]\n"
        'target = "nopriority"\n'
        'exclude = ["legacy"]\n'
        'ignore = ["TS401"]\n'
        'fail-on = "warning"\n'
        "[tool.taskshift.targets.nopriority]\n"
        'backend = "x.Backend"\n'
        "supports_priority = false\n"
    )
    assert main(["check", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "does not support priorities" in out
    assert "legacy" not in out and "TS401" not in out


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ("[tool.taskshift]\nbogus = 1\n", "unknown key"),
        ("[tool.taskshift]\nstrict = 'yes'\n", "strict"),
        ("[tool.taskshift]\nfail-on = 'sometimes'\n", "fail-on"),
        ("[tool.taskshift\n", "pyproject.toml"),
    ],
)
def test_bad_config(tmp_path, toml, message):
    (tmp_path / "pyproject.toml").write_text(toml)
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path)


def test_bad_target_override():
    with pytest.raises(TargetError):
        resolve_target("db", {"db": {"supports_defer": "yes"}})
    with pytest.raises(TargetError):
        resolve_target("db", {"db": {"colour": "red"}})
    assert resolve_target("db", {"db": {"supports_defer": False}}).supports_defer is False


def test_find_root_prefers_nearest_marker(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    inner = tmp_path / "backend"
    inner.mkdir()
    (inner / "manage.py").write_text("")
    assert find_root(inner / "x.py") == inner
    assert find_root(tmp_path / "other") == tmp_path


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert "taskshift 1.0.0" in capsys.readouterr().out


def test_no_command_prints_help(capsys):
    assert main([]) == 2


def test_rules_doc_is_current():
    import subprocess
    import sys

    script = Path(__file__).resolve().parent.parent / "scripts" / "gen_rules_doc.py"
    assert subprocess.run([sys.executable, str(script), "--check"]).returncode == 0


def test_streaming_scan_matches_full_scan():
    from taskshift.config import Config
    from taskshift.engine import scan

    def key(fs):
        return sorted((f.code, f.path, f.span.line, f.span.column, f.message, f.task) for f in fs)

    full = scan(Config(root=SHOP), None, keep_files=True)
    streamed = scan(Config(root=SHOP), None, keep_files=False)
    assert key(full.all_findings) == key(streamed.all_findings)
    assert len(streamed.analysis.project.files) < len(full.analysis.project.files)
