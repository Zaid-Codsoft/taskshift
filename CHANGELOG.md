# Changelog

## 1.0.0

First release.

- `taskshift check`: 32 rules across task definitions (TS1xx), argument and return
  serialisation (TS2xx), call sites (TS3xx), project setup (TS4xx) and tests (TS5xx).
- `taskshift fix`: rewrites tasks that can move without a person, all or nothing per
  task: decorators, `queue=`, simple bound tasks, `.delay()`, `.apply_async()`
  (args, kwargs, queue, countdown, eta), direct calls, the `TASKS` setting and eager
  mode in tests. `--diff` previews.
- `taskshift report`: per-task readiness in Markdown, HTML, JSON or as a badge.
- Backend targets `db`, `celery`, `rq`, `immediate` and custom ones from config.
- Text, JSON, SARIF 2.1.0 and GitHub annotation output; baselines; inline and
  per-file suppression; `[tool.taskshift]` config.
- GitHub Action and pre-commit hook.
- Fully static: never imports the project. A cheap `ast` pass picks the files worth a
  full libcst parse, so large code bases stay fast and small in memory.
- Tested on 16 open-source Django projects (1,291 Celery tasks); see
  `docs/validation.md`.
