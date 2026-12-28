# Contributing

```console
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check src tests scripts && ruff format --check src tests scripts
mypy
python scripts/gen_rules_doc.py --check
```

The runtime tests (`tests/test_runtime.py`) run the rewritten code on Django 6.
They are skipped when Django 6 is not installed; on Python 3.12 or newer,
`pip install "django>=6.0,<6.1"` to run them.

## Adding a rule

1. Add it to `RULES` in `src/taskshift/rules.py` with an explanation and a before
   and after example.
2. Emit it from `Checker` and add tests in `tests/test_rules.py`.
3. If it can be fixed, add the rewrite to `src/taskshift/fixer.py`, mark the finding
   `fixable=True`, and add a test in `tests/test_fixer.py`.
4. Run `python scripts/gen_rules_doc.py`.

A finding with `fixable=False` and severity warning or blocker stops its task from
being rewritten, so only mark a finding fixable when the fixer really handles it.

## False positives

A false blocker is a bug. Please open an issue with the smallest code that shows it.
