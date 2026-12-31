## 🤝 Contributing

We welcome contributions! This project is designed for soaring clubs worldwide to fork and customize for their needs.

### Documentation

Update the existing guide, runbook, or app reference when behavior changes.
Add a page only when a lasting reader need has no suitable home. Link it from
the relevant guide and check affected links when moving or retiring a page.

Distinguish durable resolution records from disposable work artifacts:

- **Durable resolution summaries** — root cause, design rationale, and
  validation evidence for a fix or feature — belong in a comment on the issue
  or pull request that closed the work, where they stay discoverable next to
  the decision. Do not keep parallel copies of them under `docs/`.
- **Disposable work artifacts** — task plans, review work orders, screenshots,
  test logs, and intermediate findings — stay in the issue or pull request
  discussion, or locally under ignored `.agent-notes/`, and are safe to delete
  once the work merges.

Git history preserves retired documents. Avoid maintaining a second issue archive.

### Quick Start for Contributors

1. **Fork and clone** the repository
2. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run the setup script:
   ```bash
   ./infrastructure/scripts/setup-dev.sh
   ```
   Or install dependencies and hooks manually:
   ```bash
   uv sync
   uv run pre-commit install
   ```
3. Follow the [local development guide](README.md#local-development) to
   vendor frontend assets, configure `.env`, create a PostgreSQL database,
   and run migrations.

See [AGENTS.md](AGENTS.md#command-reference) for the canonical command table
and [testing policy](AGENTS.md#which-checks-to-run) for validation expectations.
E2E tests are opt-in; the default unit test command excludes them.

### Updating dependencies

Declare application dependencies in `pyproject.toml` and put contributor tools
in the `dev` dependency group. After editing the declarations, run:

```bash
uv lock
uv export --frozen --no-emit-project --no-dev --output-file requirements.txt
```

Commit `pyproject.toml`, `uv.lock`, and any changes to the generated
`requirements.txt` together. The goal is to use uv everywhere. Docker and
single-host Ansible installs currently use pip with the generated export.
For optional Ansible tooling on the control machine, see the
[Ansible guide](infrastructure/ansible/README.md).

### Contribution Process

1. **Create an issue** for major changes to discuss approach
2. **Fork the repository** and create a feature branch
3. **Make your changes** and run the relevant checks listed in [AGENTS.md](AGENTS.md)
4. **Add or update tests** when behavior changes
5. **Submit a pull request** after checking the branch, diff, and target repository
6. **Address feedback** from code review and security scans

### Security & Quality Standards

- All commits are scanned for security vulnerabilities
- High-severity security issues will block PR merges
- Code formatting is automatically applied and enforced
- Test coverage should be maintained or improved

### Required Pre-Submission Review

Before marking a pull request ready for maintainer review,
contributors must complete the following quality gates:

1. Run the relevant automated tests and pre-commit checks.
2. Perform an independent review of the complete change.
3. Address all confirmed actionable review findings.
4. Repeat the review process until no actionable findings
   remain, or explicitly document unresolved concerns.
5. Validate the final revision after remediation.

Contributors using Claude Code should execute:

    /pr-review-toolkit:review-pr
    /review-loop

The review toolkit should run all applicable review agents,
including test coverage and error-handling reviews where
appropriate.

For stacked pull requests, review each PR against its
intended predecessor, and validate the complete integrated
stack before requesting final maintainer approval.

Contributors using other development tools may use an
equivalent independent review and iterative remediation
workflow, provided that the actual review process and its
results are documented.

Pull request descriptions must identify:

- Review tools and agents used.
- Number of review iterations.
- Findings addressed.
- Tests executed and their results.
- Any remaining findings or validation limitations.
- The final reviewed commit SHA.

Do not claim that a review command or test has been executed
unless it actually ran successfully.

If a required review tool is unavailable, document the
limitation and request a maintainer exception.

These reviews supplement rather than replace maintainer
review, security scanning, and automated testing.

### App imports and email

Prefer imports through shared `utils` and `siteconfig` interfaces, and avoid
app-to-app dependencies where possible. Import-linter freezes the current
direct app dependency directions, so a new app-level direction and resulting
new app-level cycle fail. It does not inspect new module paths inside an
already-permitted direction. The five known mutual pairs documented in
[AGENTS.md](AGENTS.md#app-imports-and-email) remain Phase 3 follow-ups. Ruff
TID251 bans raw runtime `django.core.mail` imports; `utils/email.py` and the two
logsheet outbox modules' timeout-specific `get_connection` imports are the
documented exceptions. Tests and settings backend paths are outside that ban.

### For Forkers

This project is designed to be fork-friendly for other soaring clubs:
- ✅ No external dependencies or secrets required
- ✅ GitHub Actions work automatically
- ✅ Comprehensive documentation and setup scripts
- ✅ Modular architecture for customization

For questions or support, please create an issue or contact the maintainers.
