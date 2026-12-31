# Views in knowledgetest/views.py

This document summarizes all classes and functions in `knowledgetest/views.py`.

---

## Main Functions
- **_has_written_test_capability(user, permission)**: Helper checking a
  `knowledgetest.*` capability (active membership required).
- **_get_site_config()**: Site configuration lookup for mail templates.
- **_send_written_test_assignment_email(assignment)**: Assignment notification mail.
- **get_presets()**: Returns available test presets for use in test creation.
- **can_access_written_test(template, user)**: Eligibility rules for a test —
  assigned students plus the creator/practice flow for unassigned tests.
  Capability holders merely previewing via role preview do **not** get start
  access (preview is read-only).
- **restrict_question_fields(questions)**: Serializes only the student-safe
  subset (`qnum`, `question_text`, `option_a`..`option_d`) — never
  `correct_answer` or `explanation` — into the quiz payload (disclosure fix,
  issue #1193 PR 1).
- **build_question_snapshot(template)**: Captures the immutable snapshot
  (test name, pass percentage, per-question content incl. order, category
  code/description, media path) taken when an attempt starts.
- **compare_snapshot_with_bank(snapshot)**: Issue #1193 PR 3. Compares one
  attempt's snapshot against the **current** bank content per qnum (question
  text, options, correct answer, explanation, media, category). Returns
  `{qnum: [changed fields]}`, or `{qnum: ["missing"]}` for a question that no
  longer exists. Keyed on the attempt's own snapshot — never on the
  template/student pair, since retakes mean a pair can map to several
  historical attempts. Malformed entries (non-dict items, missing or
  non-integer `qnum`, a null `questions` list, or a non-dict snapshot) are
  skipped via `_snapshot_question_entries`; the result view likewise
  degrades a corrupted top-level snapshot to the legacy banner path instead
  of raising.
- **generate_test_subject_breakdown(attempt)**: Per-category score breakdown.

## Main Classes

### Test lifecycle (issue #1193 PR 1)
- **WrittenTestStartView (View)**: `POST` creates the `in_progress` attempt
  **with snapshot** in one transaction (idempotent — an existing in-progress
  attempt for the same student+template is reused). `GET` never mutates and
  renders the quiz from the student's in-progress attempt's snapshot.
- **WrittenTestSubmitView (View)**: Loads the named attempt with
  `select_for_update()` and enforces ownership (attempt.student ==
  requester), template association, and `status=in_progress`; stale or
  foreign submissions are rejected. Finalization is transactional (answers +
  score/passed/status + assignment completion + InstructionReport);
  notifications stay best-effort. Validation checks every submitted qnum and
  choice against the **snapshot**; scoring divides by the snapshot's question
  count and compares to the snapshot's pass percentage. Invalid payloads
  re-render the quiz **from the same snapshot**, preserving entered answers.
  A submission with no matching in-progress attempt (pre-deployment straddle)
  gets a friendly "please start the test again" response.
- **WrittenTestAttemptDeleteView (View)**: POST-only attempt deletion for
  authorized users (contextual checks unchanged).
- **WrittenTestAssignmentDeleteView (View)**: Assignment deletion; defined
  and tested behaviour when an in-progress attempt exists.

### Results and history
- **WrittenTestResultView (DetailView)**: Shows the results of a **completed**
  attempt only (in-progress attempt URLs are inaccessible). Renders snapshot
  content when present — iterating **every snapshot question** so unanswered
  questions still appear — and a visible "content may have changed" banner
  for legacy NULL-snapshot attempts. For viewers with question-bank
  management access it adds the PR 3 contextual-edit affordances: an
  **Edit Question** action per question opening the question-bank modal with
  the current bank version (AJAX, stays on the report), a top warning banner
  plus per-question markers when `compare_snapshot_with_bank` finds drift,
  and a notice that edits affect future tests only. The snapshot, answers,
  score, and pass/fail are never modified.
- **PendingTestsView (ListView)**: Lists pending assignments for a user.
- **MemberWrittenTestHistoryView (ListView)**: A member's **completed**
  attempts (in-progress excluded).
- **InstructorRecentTestsView (ListView)**: Recent attempts for instructors,
  completed only.

### Test creation
- **AssignmentPermissionMixin**: Mixin to check assignment permissions.
- **CreateWrittenTestView (FormView)**: Instructors create a written test for
  a student. Generation is retirement-aware (retired questions excluded from
  random pools, must-include normalization, and per-category max counts).

### Question bank management (issue #1193 PR 2 + 3)
- **QuestionBankAccessMixin**: Guards every bank endpoint with
  `has_question_bank_management_access`. Active members need
  `knowledgetest.can_manage_question_bank` or superuser authority. Applied to
  every GET and mutation.
- **QuestionBankListView (ListView)**: `/question-bank/`, paginate 25;
  search on qnum + question text (qnum searches highlight the matching
  row); filters: category and
  status (default **active** — retired questions only appear under
  `?status=retired` or `?status=all`); columns include last editor + update
  time. Supports a `?q=<qnum>` anchor used by question-update notifications.
- **QuestionCreateView (View)**: GET renders the editor modal fragment; POST
  creates via `QuestionForm`. qnums are allocated insert-only inside a
  transaction (persistent `QuestionIdSequence` high-water mark locked with
  `select_for_update` + bounded retry on IntegrityError); qnums are never
  reused after deletion, including qnums retained only in attempt snapshots
  (`Question.save()` folds every qnum into the sequence on insert).
- **QuestionEditView (View)**: GET renders the modal fragment (including the
  student-facing preview pane) with the current bank version; POST saves via
  `QuestionForm` with **atomic stale-edit detection** — the form carries the
  `last_updated` it was loaded with, and the save is a conditional check +
  write so two concurrent savers cannot both win; the loser gets
  "modified by another instructor" (HTTP 409). Also the target of the
  contextual **Edit Question** action on the completed-result report.
- **QuestionRetireToggleView (View)**: POST toggle of `is_retired`
  (retire/reactivate). No hard-delete exists in the instructor interface.

---

## Also See
- Written-test administrative actions use the registered `knowledgetest.*`
  capability permissions, granted to **Instructor Admins**. Assignment,
  instructor, template-creator, and active-member checks remain contextual.
  The migration grants the four former staff workflows to existing staff
  through **Written Test Administrators**. For later delegation, grant the
  permission for the specific workflow. Preset add and change use
  `knowledgetest.can_manage_test_presets`. Preset deletion requires
  `knowledgetest.can_delete_test_presets`. Existing Chief Flight Instructors
  receive the add/change grant.
- [README (App Overview)](README.md)
- [Models](models.md)
- [Forms](forms.md)
- [Management Commands](management.md)
- [Question management user guide](../../docs/knowledge-test-question-management-guide.md)
