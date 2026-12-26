# Unit Tests in the Members App

This document describes the unit tests for the `members` app.

## Overview
- Tests cover member creation, authentication, profile editing, badge assignment, and group logic.
- Tests are located in the `members/tests/` package.

## Test Coverage
- Member creation and profile logic
- Authentication (including Google OAuth2 pipeline)
- Badge assignment and display
- Biography editing and upload
- Group/role assignment and permissions
- Decorator logic (e.g., `active_member_required`)
- **Membership Application System (Issue #245):**
  - Application form submission and validation
  - International address and foreign pilot support
  - Status transitions and workflow management
  - Administrative review interface functionality
  - User-initiated withdrawal with notifications
  - Management command cleanup operations

## Redaction tests
- The retired full-contact redaction endpoint is covered by `test_toggle_redaction.py` and `test_notifications_on_toggle.py` in `members/tests/`, which verify that it no longer changes privacy preferences or creates notifications.

## Safety Officer Dashboard tests (Issue #622)
- Tests are located in `members/tests/test_safety_dashboard.py`.
- Coverage includes:
  - Access control (anonymous → redirect, regular member → 403, safety officer → 200, superuser → 200)
  - Suggestion box reports display and statistics
  - Ops report safety sections from logsheet closeouts
  - "Nothing to report" filtering logic (`_is_nothing_to_report` helper)
  - 12-month date range enforcement
  - Exclusion of unfinalized logsheets and empty safety_issues
  - Show/hide toggle for filtered entries
  - URL resolution

## Safety Report tests (Issue #554, #585)
- Tests are located in `members/tests/test_safety_reports.py`.
- Coverage includes model CRUD, form validation, view access, email notifications, and in-app notifications.


## Also See
- [README.md](README.md)
- [models.md](models.md)
- [decorators.md](decorators.md)
- [pipeline.md](pipeline.md)
- [views.md](views.md)
- [management.md](management.md)
- [forms.md](forms.md)
