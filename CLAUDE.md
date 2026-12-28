# Claude Code Rules

## Documentation and temporary files

Follow [the contributor guide](CONTRIBUTING.md#documentation). Update existing docs for lasting changes.
Unless explicitly requested, keep plans, handoffs, issue summaries, screenshots,
and validation logs in the response or ignored `.agent-notes/` at the repo root.
Never stage scratch files. Check `git status --short` and the staged diff before committing.

## Git Workflow — NEVER commit directly to main

- **Always create a feature branch** before making any changes. Never commit or push directly to `main`.
- Use a descriptive branch name: `feature/issue-NNN-description` or `bugfix/description`.
- Create a PR from your feature branch to `main`, then merge after approval.

### Why this matters
This repo has **git hooks and security checks** (bandit, black, isort, django-upgrade, etc.) that must run on every change. Committing directly to `main` bypasses these checks and could allow serious security flaws through. Always follow the PR workflow so the CI pipeline catches issues.

## General Rules

- Run tests before submitting changes
- Follow the project's existing code style (black, isort already configured)
- Ask before modifying sensitive files (settings, config, security-related)

## Command execution

- Prefer Claude Code's Read, Edit, and Write tools over shell redirection.
- Do not use `>` to create or edit project files when Write or Edit can do it.
- Do not claim that a command ran unless an actual tool result was returned.
- If a tool is denied, report the denial exactly.
- Never silently remove redirection, pipelines, arguments, or command portions.
- Verify every modification with Read or `git diff`.

## Python documentation conventions

- Use module, class, and function docstrings to document purpose and
  non-obvious behavior.
- For Django models, put the substantive description inside the class
  docstring, rather than in a comment banner above the class.
- Retain a three-line name-only banner above model classes for scanning,
  following the style introduced in PR #1256.
- Document important constraints, side effects, validation behavior,
  and exceptions to normal behavior when relevant.
- Do not repeat field definitions or narrate obvious code.
- Use inline comments to explain implementation decisions and rationale.
- When changing behavior, update the affected docstrings in the same change.
- Verify documentation against the implementation; do not invent guarantees.
- Apply this convention to new code and code materially changed by the task.
  Do not rewrite unrelated documentation unless explicitly requested.
