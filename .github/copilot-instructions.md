# Copilot Instructions for Manage2Soar

## Documentation and temporary files

Follow [the contributor guide](../CONTRIBUTING.md#documentation). Update existing docs for lasting changes.
Unless explicitly requested, keep plans, handoffs, issue summaries, screenshots,
and validation logs in the response or ignored `.agent-notes/` at the repo root.
Never stage scratch files. Check `git status --short` and the staged diff before committing.

## Project Overview
- **Manage2Soar** is a Django 5.2.11 web application for soaring club management: members, gliders, badges, operations, analytics, and instruction.
- Major apps: `members`, `logsheet`, `duty_roster`, `instructors`, `analytics`, `cms`, `knowledgetest`, `notifications`, `siteconfig`, `utils`.
- **Production deployment:** Kubernetes cluster with 2-pod deployment, PostgreSQL database, distributed CronJob system.

## Infrastructure as Code (IaC) First Philosophy 🏗️
- **CRITICAL PRINCIPLE**: This project operates as an "IaC first" shop. **Always prefer Infrastructure as Code solutions over manual commands.**
- **What this means**:
  - **Ansible playbooks** for infrastructure provisioning (databases, GKE clusters, storage buckets)
  - **Kubernetes manifests** for application deployment and configuration
  - **Versioned secrets** in Ansible Vault, never hardcoded or manually entered
  - **Reproducible deployments** - every change should be codified and replayable
- **When troubleshooting**:
  1. **First**: Identify the root cause in IaC (Ansible role, K8s manifest, Dockerfile)
  2. **Second**: Fix the IaC definition (playbook, template, manifest)
  3. **Third**: Apply the IaC to implement the fix
  4. **Last resort**: Manual commands only when IaC isn't feasible - but document for future automation
- **Key IaC locations**:
  - **Ansible playbooks**: `infrastructure/ansible/*.yml` (gcp-database, gke-deploy)
  - **Ansible roles**: `infrastructure/ansible/roles/*/` (gke-deploy, postgresql-setup)
  - **K8s manifests**: `k8s-*.yaml` files (deployment, cronjobs, ingress, gateway)
  - **Secrets management**: Ansible Vault (`vault_*` variables in inventory)
- **Examples of IaC-first approach**:
  - Database password changes → Update Ansible vault + run `community.postgresql.postgresql_user` module
  - Superuser creation → Use `gke-deploy` role with `gke_create_superuser: true` flag
  - Configuration changes → Update K8s ConfigMap/Secret via manifests, not `kubectl edit`
  - Infrastructure changes → Modify Ansible playbooks, commit, replay
- **Documentation**: See `infrastructure/ansible/docs/` for comprehensive deployment guides
  - `gke-gateway-ingress-guide.md` - Gateway API setup
  - `gke-post-deployment.md` - Post-deployment configuration and troubleshooting
  - Both guides emphasize IaC solutions over manual fixes

## Terminal & Virtual Environment
- **CRITICAL**: Every new terminal window requires virtual environment activation:
  ```bash
  source .venv/bin/activate
  ```
- **UNPREDICTABLE BEHAVIOR**: VS Code's `run_in_terminal` tool unpredictably creates new terminal windows vs reusing existing ones.
- **BEST PRACTICES**:
  1. **Always prefix Python commands**: Use `source .venv/bin/activate && your_command` when uncertain
  2. **Check environment first**: Run `which python` to verify virtual environment
  3. **When you see "command not found" errors**: Immediately run `source .venv/bin/activate` and retry
- **Commands requiring venv**: `pytest`, `python manage.py`, `pip`, `django-admin`, `black`, `isort`, `bandit`, and all Python tooling.

## Git Workflow - NEVER COMMIT TO MAIN ⚠️
- **CRITICAL**: ALL changes must go through feature branches and pull requests. NEVER commit directly to `main`.
- **Before committing**: Verify you're on a feature branch: `git branch --show-current` (must NOT be "main")
- **Branch naming**: `feature/issue-XXX-short-description`
- **Starting new work**:
  1. `git checkout main && git pull`
  2. `git checkout -b feature/issue-XXX-description`
  3. Make changes, commit, push: `git push -u origin feature/issue-XXX-description`
  4. Create PR via GitHub
- **If you accidentally committed to main**:
  1. Revert: `git revert HEAD && git push origin main`
  2. Create feature branch: `git checkout -b feature/issue-XXX-description`
  3. Cherry-pick: `git cherry-pick <hash-of-original-commit>`
  4. Push and create PR
- **NEVER use `git push --force`** - rewrites history, causes data loss

## Django Development Server Management
- **CRITICAL PORT**: Development server MUST run on port 8001 (not 8000) due to HSTS cache issues: `python manage.py runserver 127.0.0.1:8001`
- **CHECK FIRST**: Before starting, verify port 8001 is free: `lsof -i :8001 || echo "Port 8001 is free"`
- **AUTO-RESTART**: Server automatically restarts when Python files change. Only manually restart for:
  - New dependencies/packages installed
  - Settings changes (manage2soar/settings.py)
  - Template/static file changes (sometimes)
  - Migration changes affecting database schema

## Additional Context Resources
- **Conversation Archives**: Check `.github/conversations/` for saved debugging sessions with insights about architecture, problem-solving approaches, data migration patterns, and testing strategies.
- **IMPORTANT**: The `.github/conversations/` directory is gitignored - these files exist locally only.

## GitHub MCP Patterns

### Issue Lookup
- **When user references an issue by number** (e.g., "work on issue 70"):
  - **Method 1 (Preferred)**: `mcp_github_github_list_issues` with `owner="pietbarber"`, `repo="Manage2Soar"`, `state="OPEN"`, then filter
  - **Method 2 (Fallback)**: `mcp_github_github_search_issues` with `owner="pietbarber"`, `repo="Manage2Soar"`, `query="[issue_number]"`
- **DO NOT**: Use non-existent tools or GitHub search syntax like `"number:70"` or `"is:issue 70"`

### Pull Request Review Comments
- **When user mentions "N comments to address"** or references PR review comments:
  - **Method 1 (Preferred)**: `mcp_github_github_pull_request_read` with `method="get_review_comments"`, `owner="pietbarber"`, `repo="Manage2Soar"`, `pullNumber=XXX`, `perPage=100`
  - Parse the returned JSON directly to find unresolved, non-outdated comments: `select(.IsResolved == false and .IsOutdated == false)`
- **DO NOT**: Parse workspace storage files, use `jq` on cached tool output, or manually traverse VS Code temporary directories
- **Pattern**: Call MCP tool → Parse JSON response → Address comments → Commit with descriptive message

### Copilot PR Review Loop Automation (CRITICAL)
- **When the user is in the flow**: "comments from GitHub Copilot" → "fix comments".
- **Default behavior**: Run the full loop automatically without asking for extra confirmation between steps.
- **Required sequence**:
  1. Fetch unresolved, non-outdated PR review comments.
  2. Implement fixes for those comments.
  3. Run validation, including Pylance/editor diagnostics on touched files (`get_errors`) and targeted tests.
  4. Commit the changes with a descriptive message.
  5. Push the branch to update the open PR automatically (`git push`).
  6. Post replies on each addressed review comment summarizing what was fixed.
  7. Return a ready-to-paste prompt for the next review round.
- **Branch safety**:
  - Never commit directly to `main`.
  - If currently on `main`, create/switch to the PR feature branch before committing.
- **Reply quality**:
  - Include concrete file references and behavior changes in each comment reply.
  - If a comment is not fully addressed, state what remains and why.

## Security Scanning & CodeQL Alerts
- **CRITICAL**: When user mentions security vulnerabilities, CodeQL alerts, code scanning issues, or dependabot alerts, ALWAYS use the GitHub API to fetch alert details:
  ```bash
  gh api repos/pietbarber/Manage2Soar/code-scanning/alerts --jq '.[] | select(.state == "open") | {number: .number, rule_id: .rule.id, severity: .rule.severity, file: .most_recent_instance.location.path, line: .most_recent_instance.location.start_line, message: .most_recent_instance.message.text}'
  ```
- **DO NOT** ask the user to copy/paste alert details - fetch them directly with the `gh` command
- **Pattern**: Fetch alerts → Analyze code → Fix vulnerabilities → Commit with alert numbers in message
- **Workflow**: Create feature branch → Fix issues → Push → Create PR (avoid committing directly to main)
- **ALERT REFERENCES**: When referencing CodeQL alert numbers in PR descriptions or commit messages, use `# 64` (with space) instead of `#64` to avoid auto-linking to GitHub issues. Example: "Fixes alert # 64, # 65, and # 66" not "Fixes #64, #65, #66". This style preference does NOT apply when referencing the GitHub tracking issues. This is only for CodeQL alert numbers. Please note that there is no need to pad with a space between the number sign and the reference issue. When referencing GitHub issue `#455`, it's OK to write `#455`, and there's no need to reference the issue as `# 455`
## Testing & Coverage
- All Django apps must have comprehensive test coverage using pytest and pytest-django.
- Use `pytest --cov` or the VS Code "Run test with coverage" feature to ensure all code paths are tested.
- Tests for views must accurately reflect authentication and permission logic. For example, use the `active_member_required` decorator for member-only views, and ensure test users have a valid `membership_status`.
- Do not write tests for public endpoints that do not exist (e.g., `/siteconfig/edit/`); admin-only models should be tested via model logic or Django admin, not via public URLs.
- When updating models or URLs, always update or remove affected tests to prevent false failures.

### JavaScript & E2E Testing (CRITICAL)
- **STRONGLY RECOMMENDED**: When updating any HTML page or template that contains non-trivial JavaScript functionality (user interactions, dynamic content, AJAX, etc.), you should add or update a Playwright E2E test to verify that the JavaScript works correctly. Trivial changes (e.g., analytics/tracking-only scripts, simple show/hide toggles without business logic, copy-only/template text changes) may be exempt, but use judgment and prefer tests for anything user-visible or business-critical.
- **Location**: Add E2E tests to `e2e_tests/e2e/` directory
- **Framework**: Use `DjangoPlaywrightTestCase` from `e2e_tests.e2e.conftest` which combines Django's `StaticLiveServerTestCase` with Playwright
- **What to test**:
  - User interactions (button clicks, form submissions, AJAX calls)
  - DOM manipulation and dynamic content updates
  - JavaScript libraries (Bootstrap, Chart.js, TinyMCE, etc.)
  - Error handling and validation
  - Browser-specific functionality
- **Example pattern**:
  ```python
  from e2e_tests.e2e.conftest import DjangoPlaywrightTestCase

  class TestMyFeature(DjangoPlaywrightTestCase):
      def test_button_click_updates_content(self):
          admin = self.create_test_member(username="admin", is_superuser=True)
          self.login(username="admin")

          self.page.goto(f"{self.live_server_url}/my-page/")
          self.page.click("#my-button")

          # Verify JavaScript updated the DOM
          content = self.page.text_content("#result")
          assert "Expected Text" in content
  ```
- **Running E2E tests**: `pytest e2e_tests/e2e/test_my_feature.py -v`
- **Why**: JavaScript bugs are not caught by standard Django unit tests. E2E tests prevent regressions like Issue #422 (TinyMCE YouTube insertion) and Issue #377 (Bootstrap navbar toggle).
- **When to skip**: Only skip E2E tests for purely server-side rendered pages with no JavaScript interactivity.

## URL & View Patterns
- The homepage (`/`) dynamically serves either public or member content based on user status. Do not use redirects for this; render the correct content in-place.
- Use slugs like `"home"` for public content and `"member-home"` for member content in the CMS.
- Only include URLs in `urls.py` that are actually implemented; avoid stubs or placeholders.

## Decorators & Permissions
- Use `active_member_required` for views that require a valid, active member. This decorator checks both authentication and membership status.
- In tests, create users with a valid `membership_status` (e.g., `"Full Member"`) to pass this decorator.

## CSS & Static Files Management
- **CRITICAL**: Always run `python manage.py collectstatic --noinput` after CSS/JS changes. Changes are NOT visible until collected.
- **CSS Architecture**: Use external CSS files in `static/css/` (not inline `<style>` tags)
- **CSS Debugging**: If styling appears broken:
  1. Verify `collectstatic` was run
  2. Hard refresh browser (Ctrl+F5)
  3. Check CSS selectors match HTML elements
  4. Use browser dev tools to inspect for specificity conflicts with `static/css/baseline.css`

## Troubleshooting
- If you see `NoReverseMatch`, check that the URL name exists in your `urls.py`.
- If you see 404s in tests, verify that the URL is actually implemented and included.
- If content assertions fail, ensure the test data matches the view's query logic (e.g., correct slug and audience).
- **CSS Issues**: If styling appears broken, always check if `collectstatic` was run after CSS changes.
- **CRITICAL**: After any changes to `urls.py` (especially CMS routes), immediately run `pytest` to catch broken tests, reverse lookups, and template references.

## Maintenance
- Scaffold new tests for any new models, views, or permission logic.
- Remove or update tests if endpoints or model fields are removed or renamed.
- Use coverage reports to identify and fill gaps in test coverage.
- **URL Changes**: Always run full test suite after modifying `urls.py` - URL changes can break tests, reverse lookups, and CMS content rendering across multiple apps.
- Data flows between apps via Django ORM models and signals. Analytics is read-only, built on `logsheet` and `members` data.

## Key Workflows
- **Run locally:**
  ```bash
  python3 -m venv env && source env/bin/activate
  pip install -r requirements.txt
  python manage.py migrate
  python manage.py runserver 127.0.0.1:8001
  ```
- **Tests:**
  - Use `pytest` (preferred) or `python manage.py test`.
  - Test config: `pytest.ini`, per-app `tests.py`.
- **Static files:**
  - **ALWAYS** collect with `python manage.py collectstatic --noinput` after CSS/JS changes.
  - CSS changes are NOT visible until collected - this is the number one cause of "styling not working" issues.
- **Git commits:**
  - **CRITICAL**: Always run code formatting tools before `git add` to prevent pre-commit hook failures:
    ```bash
    isort .
    black .
    git add .
    git commit -m "Your commit message"
    ```
  - **Tool order matters**: Run `isort` first, then `black` - wrong order causes cascading file changes and commit failures.
  - Pre-commit hooks will automatically run bandit, trailing whitespace fixes, and other checks.
  - If pre-commit hooks modify files, re-add and commit again after the fixes are applied.
- **Database documentation:**
  - Database schemas are documented using Mermaid diagrams in each app's `docs/models.md` files.
  - Mermaid visualizations available as PNG exports (e.g., `erd.png` in project root).
  - See comprehensive workflow documentation at `docs/workflows/` - **essential reading for understanding business processes**.
- **Workflow Integration:**
  - Before making changes, consult `docs/workflows/` to understand how modifications fit into established business processes.
  - Workflows document member lifecycles, operational procedures, and cross-app integrations with detailed Mermaid diagrams.
- **CronJobs & Scheduled Tasks:**
  - Use `utils.management.commands.base_cronjob.BaseCronJobCommand` for all scheduled tasks.
  - Distributed locking prevents race conditions across multiple Kubernetes pods.
  - See `docs/cronjob-architecture.md` for complete implementation guide.

## Project Conventions
- **Authentication:** Google OAuth2 (default), fallback to Django login.
- **Role-based access:** Permissions via Django groups; see `members`, `duty_roster`.
- **Rich text:** Uses `django-tinymce` for bios, instruction, essays.
- **Analytics:** All charts are read-only, exportable (PNG/SVG/CSV), see `analytics/README.md`.
- **Operations:** Flight logs (`logsheet`), duty roster (`duty_roster`), and instruction (`instructors`) are tightly integrated.
- **Email notifications:** Automated for operations, reminders, and ad-hoc events via distributed CronJob system.
- **Distributed Systems:** PostgreSQL-backed locking for multi-pod coordination, production Kubernetes deployment.

## TinyMCE Content Rendering (CRITICAL)
- **ALWAYS** wrap TinyMCE HTML content in a `<div class="cms-content">` container when rendering with `|safe`.
- **WHY**: Tables and other elements in TinyMCE can overflow their container without the `cms-content` CSS wrapper.
- **CSS**: `static/css/cms-responsive.css` enforces `table-layout: fixed`, `max-width: 100%`, and word-wrap constraints.
- **Pattern**: Use `<div class="cms-content">{{ content|safe }}</div>` NOT `<div>{{ content|safe }}</div>`.
- **Affected templates**: CMS pages, biography, syllabus, instruction reports, closeouts, badge descriptions, footer, homepage, membership terms.
- **Issue #322**: This was a recurring problem - tables would "drip to the right" and overflow the page.

## Django Template Comments (issue #1409)
- **Inline comments `{# ... #}` must stay on ONE line.** Django's inline comment syntax does not span newlines: a multiline `{# ... #}` renders into the page HTML verbatim, exposing developer comments to readers.
- **Use the block form** `{% comment %} ... {% endcomment %}` for comments that span lines. Do not use HTML comments (`<!-- -->`) for developer comments — they stay visible in page source.
- **Enforced:** the `check-template-comments` pre-commit hook runs `utils/template_comment_lint.py`, which scans all git-tracked `*.html` templates.

## Patterns & Structure
- **App structure:** Each app has `models.py`, `views.py`, `admin.py`, `urls.py`, and `tests.py`.
- **Templates:** Per-app in `templates/`; global in `templates/` root.
- **Docs:** See per-app `docs/` folders and main `README.md`.
- **Business Process Documentation:** `docs/workflows/` contains detailed Mermaid diagrams showing member lifecycles, operational procedures, and cross-app integrations. **Always consult relevant workflows before implementing changes.**
- **Data import/export:** Use Django admin or custom scripts in `loaddata/`.
- **Custom logic:** See `duty_roster/roster_generator.py`, `analytics/queries.py`, `instructors/utils.py`.
- **Scheduled Tasks:** CronJob commands in `*/management/commands/` using `BaseCronJobCommand` framework.

## Integration & Dependencies
- **External:** Google OAuth2, Chart.js (frontend), Pillow, qrcode, vobject, django-reversion, django-htmx.
- **Internal:** Cross-app model relations, signals, and shared templates.

---
For more, see `README.md` and per-app `README.md`/`docs/` folders. When in doubt, follow Django best practices unless project docs specify otherwise.
