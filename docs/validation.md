# Validation

taskshift was run on 16 open-source Django projects that use Celery, pinned by
commit in `scripts/corpus.py`. Reproduce with:

```console
python scripts/corpus.py clone corpus/
python scripts/corpus.py run corpus/ corpus_results.json
python scripts/validation_doc.py corpus_results.json
```

## Results

Times and peak memory are for `taskshift check` on one CPU core of the machine
the run used; your numbers will differ.

| Project | Commit | Celery tasks | Findings | Blockers | Warnings | Time | Peak memory | Fix: tasks moved | Fix: files parse, second run clean |
|---|---|---|---|---|---|---|---|---|---|
| [cookiecutter/cookiecutter-django](https://github.com/cookiecutter/cookiecutter-django) | `23f1fb8c3613` | 1 | 4 | 0 | 2 | 1.1 s | 50 MB | 0 | yes |
| [openwisp/openwisp-controller](https://github.com/openwisp/openwisp-controller) | `227fc06c3ca4` | 28 | 224 | 33 | 60 | 15.5 s | 94 MB | 0 | yes |
| [paperless-ngx/paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) | `63f3258b67a5` | 27 | 484 | 70 | 245 | 39.3 s | 135 MB | 5 | yes |
| [wger-project/wger](https://github.com/wger-project/wger) | `d4ce46b9e8ea` | 22 | 106 | 25 | 6 | 7.5 s | 69 MB | 7 | yes |
| [kaleidos-ventures/taiga-back](https://github.com/kaleidos-ventures/taiga-back) | `105f952885cf` | 18 | 56 | 6 | 2 | 10.1 s | 92 MB | 14 | yes |
| [makeplane/plane](https://github.com/makeplane/plane) | `e20ae6edc0ac` | 47 | 333 | 21 | 57 | 25.9 s | 109 MB | 27 | yes |
| [readthedocs/readthedocs.org](https://github.com/readthedocs/readthedocs.org) | `6c0aa69f8082` | 50 | 313 | 26 | 61 | 21.6 s | 108 MB | 0 | yes |
| [mozilla/kitsune](https://github.com/mozilla/kitsune) | `b17e2457a9e6` | 78 | 354 | 10 | 64 | 25.4 s | 111 MB | 59 | yes |
| [pretalx/pretalx](https://github.com/pretalx/pretalx) | `4df507af0960` | 15 | 148 | 0 | 71 | 16.5 s | 83 MB | 7 | yes |
| [pretix/pretix](https://github.com/pretix/pretix) | `8dcb625506a1` | 42 | 431 | 89 | 198 | 66.1 s | 259 MB | 4 | yes |
| [WeblateOrg/weblate](https://github.com/WeblateOrg/weblate) | `e61cf592ac03` | 129 | 1224 | 113 | 332 | 191.3 s | 392 MB | 22 | yes |
| [mozilla/addons-server](https://github.com/mozilla/addons-server) | `9274e9453490` | 95 | 613 | 87 | 102 | 70.5 s | 182 MB | 49 | yes |
| [saleor/saleor](https://github.com/saleor/saleor) | `30e96205b5ec` | 89 | 1030 | 52 | 571 | 77.0 s | 152 MB | 19 | yes |
| [openedx/edx-platform](https://github.com/openedx/edx-platform) | `30670604b22d` | 125 | 873 | 149 | 202 | 62.4 s | 176 MB | 0 | yes |
| [getsentry/sentry](https://github.com/getsentry/sentry) | `448f17c53d6c` | 0 | 0 | 0 | 0 | 32.0 s | 161 MB | 0 | yes |
| [PostHog/posthog](https://github.com/PostHog/posthog) | `91bf421c3992` | 525 | 4641 | 909 | 1439 | 611.2 s | 747 MB | not run | not run |

getsentry/sentry has moved its background work off Celery onto its own task
broker, so taskshift finds no Celery tasks there; it is kept as a large
negative case.

## Precision of blockers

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

## taskshift fix on real code

For every project except PostHog (too large to copy and fix in the run's memory
budget), the run copies the project, runs `taskshift fix`, then checks that
every changed file still parses and that a second `taskshift fix` changes
nothing. The test suite also runs rewritten code on Django 6 with the dummy and
immediate backends, including deferred runs, a non-default queue, direct calls
and a bound task.
