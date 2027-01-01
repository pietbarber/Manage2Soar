# Agent and contributor instructions

This file is the canonical source for repository setup, commands, testing policy,
and shared project conventions. Tool-specific files should link here and contain
only guidance unique to that tool.

## Local setup

Requirements are uv and Python 3.14 (uv can install Python), Node.js and npm for
frontend assets, and PostgreSQL 17+ for database-backed development and tests.
From a fresh clone:

```bash
uv sync
uv run pre-commit install
npm ci && npm run vendor
cp .env.example .env
```

Set `DJANGO_SECRET_KEY` and `DB_PASSWORD` in `.env`, create a local PostgreSQL
database and user as described in [README.md](README.md#local-development), then
run migrations. `.env` is local configuration and must not be committed.

## Command reference

There is no Makefile; run the commands below directly. Run project Python tools
through `uv run`. E2E tests are deliberately excluded
from the default pytest collection and must be requested explicitly.

| Task | Command |
| --- | --- |
| Install dependencies | `uv sync` |
| Install commit hooks | `uv run pre-commit install` |
| Apply database migrations | `uv run python manage.py migrate` |
| Start local server | `uv run python manage.py runserver 127.0.0.1:8001` |
| Run unit tests | `uv run pytest` |
| Run one test file, class, or test | `uv run pytest path/to/test.py::TestClass::test_name` |
| Run E2E tests sequentially | `uv run pytest e2e_tests/e2e/ -v` |
| Check Django configuration | `uv run python manage.py check` |
| Check for model migration changes | `uv run python manage.py makemigrations --check --dry-run` |
| Run all pre-commit hooks | `uv run pre-commit run --all-files` |
| Run Ruff lint | `uv run ruff check .` |
| Format Python files | `uv run ruff format .` |
| Create migrations for an app | `uv run python manage.py makemigrations app_name` |
| Update vendored frontend assets | `npm ci && npm run vendor` |
| Refresh the code knowledge graph | `graphify update .` |

The database tests need PostgreSQL and a test role allowed to create databases
(usually the `CREATEDB` attribute). Tests use the test database configured by
Django; provide connection settings through `.env` or the test environment.
Database setup, migrations, and the broad unit suite take time, so prefer the
narrowest test command that covers the change.

## Which checks to run

- During development, run the test file, class, or case that covers the change.
- For documentation, comments, or pure configuration edits, skip the full suite;
  check relevant command examples and run applicable lint or config checks.
- For behavior confined to one app, run that app's tests.
- For changes to shared models, settings, or cross-app behavior, run the full unit
  suite before commit or PR.
- Run E2E only for browser, JavaScript, offline, or PWA flow changes, or when
  requested. E2E is sequential and is never the default.
- For settings or migration changes, run `manage.py check` and
  `makemigrations --check --dry-run` under both settings modules:
  `manage2soar.settings` and `manage2soar.settings_single_host`.

## Git and pull requests

Work on a feature branch. Before committing, inspect `git status --short` and
the staged diff; never stage scratch files. Do not open a GitHub PR until the
user has checked the branch, diff, and target repository and explicitly
confirmed PR creation.

## Graphify

This project has a knowledge graph in `graphify-out/`. For codebase questions,
first run `graphify query "<question>"` when `graphify-out/graph.json` exists;
use `graphify path "<A>" "<B>"` for relationships and
`graphify explain "<concept>"` for focused concepts. If
`graphify-out/wiki/index.md` exists, use it for broad navigation. Read
`graphify-out/GRAPH_REPORT.md` only for broad architecture review or when query,
path, and explain do not provide enough context. Dirty graph output is expected
after hooks or incremental updates; skip Graphify only for stale graph output
work or when explicitly asked. After modifying code, run `graphify update .`.

## Deployment drift prevention

GKE is the default deployment path and uses `manage2soar/settings.py`.
Single-host is an explicit variant. When changing shared behavior, update
`manage2soar/settings.py` and `manage2soar/settings_single_host.py` together.
The m2s-app Ansible role renders
`infrastructure/ansible/roles/m2s-app/templates/settings_single_host.py.j2`
over the single-host module; update the template in the same change.
`infrastructure/ansible/roles/m2s-app/tests/test_settings_single_host_template.py`
checks that the rendered template and checked-in module agree.

For a new environment variable, add it to the relevant deployment template
(`infrastructure/ansible/roles/m2s-app/templates/env.j2` for single-host or
`infrastructure/ansible/roles/gke-deploy/templates/k8s-secrets.yml.j2` for GKE),
or give the settings module a safe default. `test_settings_contract.py` guards
the single-host side. Verify both settings modules with `manage.py check` and
`makemigrations --check --dry-run` before committing. Do not change the
deployment model as a drive-by; artifact pinning, Python runtime, scheduled jobs,
and CI topology are tracked separately.

## Documentation and temporary files

Follow [the contributor guide](CONTRIBUTING.md#documentation) and update
existing docs for lasting changes. Keep plans, handoffs, issue summaries,
screenshots, and validation logs in the response or ignored `.agent-notes/` at
the repository root unless explicitly requested. Do not commit scratch files.

## Local roles and permissions testing

If present, read `.agent-notes/roles-permissions-testing.md` before validating
the roles/permissions branch. Use
`docs/runbooks/roles-permissions-release.md` for shared release requirements.
Do not assume local notes exist in other clones or that synthetic-data results
establish tenant-data parity.

## App imports and email

Application modules should depend on `utils` and shared `siteconfig` services
where practical, and should avoid importing another app's implementation
details. Import-linter freezes the current set of direct app-to-app dependency
directions; adding a new direction fails, which prevents new app-level cycles.
It does not inspect new import paths inside an already-permitted app direction
or claim existing cycles are gone. Known mutual app dependencies remain Phase 3
follow-ups: `instructors` ↔ `knowledgetest`, `members` ↔ `instructors`,
`members` ↔ `logsheet`, `billing` ↔ `logsheet`, `logsheet` ↔ `duty_roster`,
and `cms` ↔ `newsletters`.

Use `utils.email` for mail classes and send functions so `EMAIL_DEV_MODE`
redirection applies. Its raw Django mail imports are the wrapper implementation.
Import-linter and Ruff's TID251 rule ban raw `django.core.mail` imports in
runtime code, except for `utils/email.py` and the two logsheet outbox modules'
`get_connection` imports. The outbox modules still send through
`utils.email.send_mail`. Email backend paths in settings are outside the
runtime ban. Import-linter exempts test packages, `tests.py` modules, and
explicitly listed standalone test modules. Run `uv run lint-imports` and
`uv run ruff check .` to check the architecture and mail contracts.
