# E2E and Integration Tests

Run `uv run pytest` from the repository root for unit and integration tests.
This includes the integration tests directly under `e2e_tests/`. The Playwright
browser suite in `e2e_tests/e2e/` runs when you select it explicitly.

### Running E2E Tests

After setting up the project dependencies, install Playwright's Chromium browser:

```bash
uv run playwright install chromium
```

On Linux, use `uv run playwright install --with-deps chromium` if you also need
the browser's system libraries. If bundled Chromium is unavailable, the test
fixture tries system Chrome. Set `PLAYWRIGHT_BROWSER_CHANNEL` to select a
different installed Chromium channel for that fallback.

**Run E2E tests sequentially.** Avoid pytest-xdist options such as `-n auto`.
The `DjangoPlaywrightTestCase` base class temporarily sets the process-wide
`DJANGO_ALLOW_ASYNC_UNSAFE` variable for Django ORM access during browser tests.

```bash
uv run pytest e2e_tests/e2e/ -v
```

### Listing Tests

Use pytest collection to list test IDs and totals for each suite:

```bash
uv run pytest --collect-only -q
uv run pytest e2e_tests/e2e/ -v --collect-only
```

### Writing E2E Tests

Use `DjangoPlaywrightTestCase` as your base class:

```python
from e2e_tests.e2e.conftest import DjangoPlaywrightTestCase

class TestMyFeature(DjangoPlaywrightTestCase):
    def test_button_click(self):
        admin = self.create_test_member(username="test_admin", is_superuser=True)
        self.login(username="test_admin")

        self.page.goto(f"{self.live_server_url}/my-page/")
        self.page.click("#my-button")

        result = self.page.text_content("#result")
        assert "Expected" in result
```

### Best Practices

1. **Use smart waiting**: Prefer `wait_for_selector()`, `wait_for_function()`, or `wait_for(state="visible")` over `wait_for_timeout()`
2. **Unique usernames**: Create unique test users per test method to improve isolation
3. **Verify login**: The `login()` helper automatically verifies successful authentication
4. **Keep credentials consistent**: Ensure usernames and passwords used in tests match those created by your fixtures or helper methods

### Coverage

Run with coverage:

```bash
uv run pytest e2e_tests/e2e/ --cov=. --cov-report=term-missing -v
```

## Issue References

- Issue #389: Playwright-pytest integration
- Issue #422: TinyMCE YouTube embedding bug (regression test verifies the fix)
- Issue #547: Site Style Enhancements (navbar, banners)
- Issue #558: E2E tests for navbar active highlighting and banner brightness detection
- Issue #810: Duty swap cover auto-accept and pending swap workflow
- Issue #762: Logbook all-time glider time breakouts and rated dual/PIC behavior
