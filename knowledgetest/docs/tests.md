# Knowledge Test Testing Documentation

This document describes the test suite for the `knowledgetest` Django app, including all test classes, their purpose, and what functionality they cover.

---

## Test Files

### `test_quiz_flow.py`

The main test file containing comprehensive tests for written test functionality, including the core quiz flow, notifications, instruction report integration, and administrative features.

### `test_attempt_lifecycle.py` (issue #1193, PR 1)

Covers the explicit attempt lifecycle and historical-integrity guarantees:
snapshot capture at start, attempt binding on submit, snapshot-based
grading/validation, payload disclosure, historical rendering, history
filtering, deletion guards, and media integrity.

- **AttemptLifecycleTests**: GET start never creates an attempt; POST start
  creates an in-progress attempt with snapshot (incl. category metadata);
  repeated start reuses the in-progress attempt; a second in-progress attempt
  violates the DB-level unique constraint; duplicate submission rejected after
  completion; retake after completion; result URL 404s while in progress;
  submit without/with a bogus attempt pk warns and never grades live
  content; another student's or wrong-template attempt is forbidden.
- **SnapshotGradingTests**: grading uses the snapshot's correct answer, not
  the live bank; score uses the snapshot's count and threshold; qnum outside
  the snapshot rejected; choice not populated in the snapshot rejected;
  invalid-payload re-render preserves answers and uses the snapshot.
- **PayloadDisclosureTests**: start-mode, quiz-mode, and invalid re-render
  payloads contain no `correct_answer` or `explanation`.
- **HistoricalRenderingTests**: unanswered questions still render; legacy
  NULL-snapshot attempts render live content with a banner.
- **HistoryFilteringTests**: member history and instructor recent tests
  exclude in-progress attempts.
- **DeletionGuardTests**: assignment delete blocked while an attempt is
  in progress; assignment not deletable once attempted; template delete
  protected while an attempt exists.
- **MediaIntegrityTests**: replacing an attachment leaves the snapshot's
  media path untouched; upload filename entropy is unique per upload.
- **AdminStampingTests**: `last_updated` is a DateTimeField; admin
  `save_model` stamps now + editor.

### `test_question_bank.py` (issue #1193, PR 2)

Covers the instructor question-bank management UI, capability, and
retirement-aware generation.

- **QuestionBankAccessHelperTests**: capability without `is_staff` grants
  access; superuser and webmaster-compat grant access; `is_staff` without
  capability denied; ordinary members, CFI role-preview (and the real CFI
  preview group), disabled/inactive/anonymous users denied.
- **QuestionBankCrossGrantIsolationTests**: bank capability confers no preset
  access and vice versa.
- **QuestionBankViewAccessTests**: capability holder gets full access
  without `is_staff`; ordinary members/staff-without-capability/CFI-preview
  get 403 on every endpoint (direct URL and forged POST); anonymous
  redirects to login.
- **QuestionCreateViewTests**: qnum allocated + audit fields stamped;
  invalid data returns 400 with JSON errors; the correct option must be
  populated; member HTML is sanitized.
- **QnumAllocationTests**: retry after IntegrityError allocates a distinct
  qnum (insert-only semantics under concurrency); high-water mark survives
  deletion; snapshot-retained qnums are never reused; the seed migration
  backfills the counter from questions and snapshots; the legacy import
  advances the sequence and locks it before touching question rows
  (lock-order parity with the allocator); `sync_to` never moves the mark
  backwards; snapshot writes fold their highest qnum into the sequence;
  `QuestionAdmin.save_model` advances the mark so a staff-assigned qnum is
  never reallocated.
- **QuestionEditViewTests**: GET fragment carries the revision token; fresh
  token save succeeds and stamps audit fields; concurrent saves — exactly one
  wins the stale-edit check (atomic).
- **QuestionRetireToggleTests**: POST toggles retirement and back; plain POST
  redirects with message; GET not allowed.
- **QuestionBankListFilterTests**: default view hides retired; status and
  category filters; numeric search highlights the matching row, text search
  does not (`highlight_qnum` is None for word queries).
- **TestBuilderFormRetirementTests**: available counts/choices exclude
  retired; preset above availability is clamped; weight above availability
  fails validation.
- **RetirementAwareGenerationTests / InstructorCreateWrittenTestRetirementTests**:
  random pools exclude retired questions; must-include with a retired qnum
  is handled through the existing error paths (dropped or zero-question
  guard) in both create views.

### `test_contextual_edit.py` (issue #1193, PR 3)

Covers contextual editing on the completed-result report and the
per-attempt snapshot comparison.

- **CompareSnapshotWithBankTests**: identical bank produces no changes;
  changed text/options/correct answer/explanation/media path/category
  detected; None vs empty-string compare equal; missing question flagged;
  malformed entries (non-dict items, missing or non-integer `qnum`) and
  null/non-dict snapshots are tolerated (`_snapshot_question_entries`
  guards mirror `max_qnum_in_snapshot`).
- **ResultPageChangeMarkerTests**: changed question gets a per-question
  marker and the top banner **for managers only**; snapshot content and
  score unaffected by a bank edit; students see no edit action or modal;
  managers get the edit URL and modal; unchanged attempts have no banner;
  a corrupted snapshot (malformed entries or a top-level non-dict) degrades
  to the legacy banner path instead of raising.
- **ContextualEditDoesNotMutateAttemptTests**: saving via the question-edit
  endpoint from the report leaves attempt status/score/pass/fail/snapshot
  intact.
- **PerAttemptComparisonTests**: only the older attempt is flagged —
  comparison is keyed per attempt, never on the template/student pair.
- **LegacyAttemptRenderingTests**: legacy attempt renders with the legacy
  banner; students see no edit action on legacy attempts.

### `e2e_tests/e2e/test_knowledgetest_question_bank.py` (issue #1193, PR 3)

Playwright browser tests (`DjangoPlaywrightTestCase`) covering the real
instructor and student flows: nav link opens the bank with search/filter,
create via the modal with a validation-error round trip, retire/reactivate
round trip through the active-only default view, contextual edit from a
completed student report (snapshot/score/pass unchanged; banner and marker
appear; same report URL), and the student negative path (no edit action,
403 on direct endpoints).

> Run without `-m e2e`: like the other knowledgetest e2e files, this file
> intentionally carries no `pytestmark` (repo convention).

---

## Test Classes

### QuizFlowTests

Tests the core written test submission and completion workflow.

#### Core Functionality Tests

- **`test_student_submission_records_attempt_and_scores`**
  - Simulates a complete student test submission
  - Verifies attempt recording, score calculation (50%), and pass/fail logic
  - Checks that individual answer records are created correctly

- **`test_start_view_renders_questions`**
  - Tests the quiz start view renders properly with question context
  - Verifies assignment permissions and question data structure

- **`test_submit_creates_attempt_and_answers`**
  - Tests the submission process creates WrittenTestAttempt and WrittenTestAnswer records
  - Validates score calculation and pass threshold logic

- **`test_invalid_payload_returns_error`**
  - Tests malformed JSON submission handling
  - Ensures proper error display without crashing

#### Integration Tests

- **`test_completion_creates_notifications_for_instructor`**
  - Tests notification creation for instructors when students complete tests
  - Verifies instructor and test creator notification logic
  - Validates notification message content

- **`test_completion_creates_instruction_report_with_persistent_link`** ⭐ *New*
  - Tests InstructionReport creation with embedded result links
  - Validates persistent access to test results even after notification dismissal
  - Verifies report content includes score, status, and clickable link
  - Ensures correct URL generation for test attempt results

### WrittenTestDeleteTests ⭐ *New Test Class*

Comprehensive test suite for the written test attempt deletion functionality, covering permission-based access control and data integrity.

#### Permission Tests

- **`test_staff_can_delete_attempt`**
  - Verifies staff users can delete any written test attempt
  - Tests proper redirect to student instruction record after deletion

- **`test_instructor_can_delete_own_attempt`**
  - Tests that grading instructors can delete attempts they graded
  - Validates instructor-specific permissions

- **`test_template_creator_can_delete_attempt`**
  - Verifies test creators/proctors can delete attempts from their templates
  - Tests scenario where template creator differs from grading instructor

#### Security Tests

- **`test_unauthorized_user_cannot_delete_attempt`**
  - Ensures users without proper permissions receive 403 Forbidden
  - Tests that unauthorized deletion attempts don't affect data

- **`test_student_cannot_delete_own_attempt`**
  - Verifies students cannot delete their own test attempts
  - Confirms student permission boundaries

#### HTTP Method & Error Handling Tests

- **`test_get_request_not_allowed`**
  - Ensures only POST requests are allowed for deletion
  - Tests proper 405 Method Not Allowed response

- **`test_delete_nonexistent_attempt_returns_404`**
  - Tests 404 handling for attempts that don't exist
  - Validates proper error responses

#### Data Integrity Tests

- **`test_delete_removes_related_answers`**
  - Verifies cascade deletion of WrittenTestAnswer records
  - Tests database relationship integrity during deletion

#### UI/UX Tests ⭐ *New*

- **`test_result_page_shows_delete_button_with_confirmation`**
  - Verifies delete button is present for authorized users
  - Tests JavaScript confirmation dialog is properly configured
  - Validates button text and confirmation message content
  - Ensures form action points to correct delete URL

- **`test_result_page_shows_pass_threshold`**
  - Tests that result page displays both score and required pass percentage
  - Verifies students can see what percentage was needed to pass
  - Addresses UX issue where failed students didn't know the pass threshold

---

## Recent Additions (Issue #176 UX Improvements)

The test suite was expanded to support new UX improvements for written test results:

### Persistent Result Access
- **New Test**: `test_completion_creates_instruction_report_with_persistent_link`
- **Purpose**: Ensures test results remain accessible through InstructionReport even after notifications are dismissed
- **Implementation**: Validates that InstructionReport.report_text contains an HTML link to the test result

### Administrative Deletion Features
- **New Test Class**: `WrittenTestDeleteTests` (8 comprehensive tests)
- **Purpose**: Complete coverage of the new deletion functionality for instructors and staff
- **Security Model**:
  - Staff can delete any attempt
  - Grading instructors can delete attempts they graded
  - Template creators can delete attempts from their tests
  - Students and unauthorized users cannot delete attempts

### Enhanced Permission Testing
- **Multi-user Setup**: Tests create student, instructor, staff, and unauthorized user accounts
- **Role-based Access**: Each test validates specific permission boundaries
- **HTTP Security**: Tests validate proper HTTP methods and status codes

---

## Test Data Setup

### QuizFlowTests Setup
- Creates student with "Student Member" status
- Creates test category "PRE" (Pre-solo)
- Creates 2 questions with known correct answers
- Creates template with 50% pass threshold
- Sets up assignment relationship between student and test

### WrittenTestDeleteTests Setup
- Creates multiple user types (student, instructor, staff, other)
- Sets appropriate membership_status for each user
- Creates test content (category, question, template)
- Creates attempt with answer record for deletion testing
- Establishes proper relationship hierarchy for permission testing

---

## Running Tests

```bash
# Run all knowledgetest tests
python -m pytest knowledgetest/tests -v
python -m pytest knowledgetest/test_quiz_flow.py -v

# Run specific test class
python -m pytest knowledgetest/tests/test_attempt_lifecycle.py::SnapshotGradingTests -v
python -m pytest knowledgetest/tests/test_question_bank.py::QuestionBankViewAccessTests -v
python -m pytest knowledgetest/tests/test_contextual_edit.py::CompareSnapshotWithBankTests -v

# Run specific test
python -m pytest knowledgetest/tests/test_attempt_lifecycle.py::AttemptLifecycleTests::test_post_start_creates_in_progress_attempt_with_snapshot -v

# Run the question-bank browser (Playwright) tests — no -m e2e filter
python -m pytest e2e_tests/e2e/test_knowledgetest_question_bank.py -v
```

---

## Test Coverage Areas

### ✅ Covered Functionality
- Quiz submission and scoring
- Notification creation
- InstructionReport integration with persistent links
- Permission-based deletion with security boundaries
- HTTP method validation
- Error handling (404, 403, 405)
- Database integrity and cascade deletion

### 🔄 Integration Points Tested
- User authentication and membership status
- Cross-app model relationships (InstructionReport, Notification)
- URL routing and reverse URL generation
- Template and view integration

### 🛡️ Security Aspects Tested
- Authentication requirements
- Permission-based access control
- HTTP method restrictions
- Unauthorized access prevention
- Data integrity during operations

---

## Notes for Contributors

- All tests use proper Django TestCase patterns with database transactions
- Tests include type safety with `cast()` for mypy compliance
- Comprehensive assertion messages help with debugging failures
- Test data is isolated per test class to prevent interference
- Permission tests cover all user role combinations
- Error handling tests ensure graceful failure modes

The test suite provides robust coverage for both the core functionality and new administrative features, ensuring reliable operation across different user roles and scenarios.
