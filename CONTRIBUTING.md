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
2. **Run the setup script** for automatic environment setup:
   ```bash
   ./infrastructure/scripts/setup-dev.sh
   ```
   Or manually:
   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   pip install pre-commit && pre-commit install
   python manage.py migrate
   ```

### Development Requirements

🔒 **Security Tools Required**: This project uses automated security scanning:
- **Pre-commit hooks**: Run `pre-commit install` (required for development)
- **Security scans**: Run automatically on every commit (Bandit, Safety, secret detection)
- **Code formatting**: Automatic formatting with Black, isort, django-upgrade

#### App import directions

Import Linter checks direct imports between the apps listed in
[pyproject.toml](pyproject.toml). The contract allows the existing directions
and blocks new ones. It covers package roots and submodules and skips imports
guarded by `TYPE_CHECKING`. Keep new dependencies within existing directions
or route shared behavior through `utils` where practical.

To run the same check as CI from the repository root:

```bash
.venv/bin/python -m pip install import-linter==2.18
.venv/bin/lint-imports --no-cache
```

### Contribution Process

1. **Create an issue** for major changes to discuss approach
2. **Fork the repository** and create a feature branch
3. **Make your changes** - pre-commit hooks will run security scans automatically
4. **Write tests** - maintain comprehensive test coverage
5. **Submit a pull request** - GitHub Actions will run additional security checks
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

### For Forkers

This project is designed to be fork-friendly for other soaring clubs:
- ✅ No external dependencies or secrets required
- ✅ GitHub Actions work automatically
- ✅ Comprehensive documentation and setup scripts
- ✅ Modular architecture for customization

For questions or support, please create an issue or contact the maintainers.
