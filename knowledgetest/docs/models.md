# Models in knowledgetest/models.py

This document describes all models in `knowledgetest/models.py` and includes the database schema for this app.

---

## Database Schema

```mermaid
erDiagram
    Member ||--o{ WrittenTestTemplate : created_by
    Member ||--o{ WrittenTestAttempt : student
    Member ||--o{ WrittenTestAttempt : instructor
    Member ||--o{ WrittenTestAssignment : student
    Member ||--o{ WrittenTestAssignment : instructor
    Member ||--o{ Question : updated_by

    QuestionCategory {
        string code PK
        string description
    }

    Question {
        int qnum PK
        string code FK
        html question_text
        html option_a
        html option_b
        html option_c
        html option_d
        string correct_answer
        html explanation
        file media
        datetime last_updated
        int updated_by_id FK
        boolean is_retired
    }

    WrittenTestTemplate {
        int id PK
        string name
        text description
        decimal pass_percentage
        duration time_limit
        int created_by_id FK
        datetime created_at
    }

    WrittenTestTemplateQuestion {
        int id PK
        int template_id FK
        int question_id FK
        int order
    }

    WrittenTestAttempt {
        int id PK
        int template_id FK
        int student_id FK
        int instructor_id FK
        datetime date_taken
        decimal score_percentage
        boolean passed
        duration time_taken
        string status
        json question_snapshot
    }

    WrittenTestAnswer {
        int id PK
        int attempt_id FK
        int question_id FK
        string selected_answer
        boolean is_correct
    }

    WrittenTestAssignment {
        int id PK
        int template_id FK
        int student_id FK
        int instructor_id FK
        datetime assigned_at
        boolean completed
        int attempt_id FK
    }

    TestPreset {
        int id PK
        string name UK
        text description
        json category_weights
        boolean is_active
        int sort_order
        datetime created_at
        datetime updated_at
    }

    QuestionCategory ||--o{ Question : categorizes
    WrittenTestTemplate ||--o{ WrittenTestTemplateQuestion : contains
    Question ||--o{ WrittenTestTemplateQuestion : used_in
    WrittenTestTemplate ||--o{ WrittenTestAttempt : attempts
    WrittenTestTemplate ||--o{ WrittenTestAssignment : assignments
    WrittenTestAttempt ||--o{ WrittenTestAnswer : answers
    Question ||--o{ WrittenTestAnswer : answered
    WrittenTestAttempt ||--o| WrittenTestAssignment : linked
```

## QuestionCategory
- **Purpose:** Groups questions by category code and description.
- **Fields:** `code` (CharField, **primary key**, max 10 chars — legacy qcodes), `description`.

## Question
- **Purpose:** A single question in the written-test question bank.
- **Fields:**
  - `qnum` (IntegerField, **primary key**) — allocated insert-only; never
    reused after deletion so historical references stay stable. Allocation
    is tracked by the `QuestionIdSequence` high-water mark (singleton row
    `id=1`, `select_for_update`-locked by the allocator). `Question.save()`
    advances it on **every** save via a conditional UPDATE guarded by
    `last_allocated_qnum__lt` (monotonic), covering non-UI paths such as
    admin primary-key edits and the legacy import.
  - `category` (FK to `QuestionCategory.code`), `question_text`,
    `option_a`..`option_d`, `explanation` (all TinyMCE `HTMLField`),
    `correct_answer` (single letter A–D).
  - `media` (FileField, optional image/file attachment; uploads go through
    `upload_written_test_media`, which produces unique filenames so
    replacing an attachment cannot invalidate retained snapshots).
  - `last_updated` (DateTimeField, nullable) and `updated_by` (FK to Member,
    SET_NULL) — stamped by `QuestionAdmin.save_model` and by the
    question-bank views (`QuestionCreateView` / `QuestionEditView` /
    `QuestionRetireToggleView`).
  - `is_retired` (BooleanField, default False) — issue #1193. Retired
    questions are excluded from new test generation and hidden from the
    default question-bank view, but are **never deleted** so existing
    templates, in-progress snapshots, and historical attempts stay intact.
- **Meta permissions:** `can_manage_question_bank` ("Can create, edit, and
  retire question bank questions"), granted to the canonical **Instructor
  Admins** role via migrations 0012/0013. Test-preset permissions are
  untouched and stay a separate explicit delegation.

## QuestionIdSequence
- **Purpose:** Singleton, persistent, monotonic high-water mark for
  `Question.qnum` (row `id=1`). `MAX(qnum) + 1` alone would reuse
  identifiers whenever the highest-numbered question is deleted; this row
  makes allocated qnums permanent.
- **Fields:** `id` (PositiveIntegerField, **primary key**, default 1),
  `last_allocated_qnum` (PositiveIntegerField — highest qnum ever
  allocated; never decreases).
- **Maintenance:** seeded from the existing `MAX(qnum)` in migration 0014;
  advanced by `Question.save()` on every save path via a conditional UPDATE
  with a `last_allocated_qnum__lt` guard (monotonic, no read-modify-write
  race); the question-bank allocator additionally locks the row with
  `select_for_update()` and takes `max(last_allocated_qnum, MAX(qnum)) + 1`
  so pre-existing questions cannot collide with a lagging counter.

## WrittenTestTemplate
- **Purpose:** Defines a written test (an ordered set of bank questions).
- **Fields:** `name`, `description`, `questions` (M2M through
  `WrittenTestTemplateQuestion`), `pass_percentage` (Decimal, minimum score
  in % required to pass), `time_limit` (optional DurationField), `created_by`
  (SET_NULL), `created_at`.
- **Meta permissions:** `start_unassigned_written_test` — practice tests for
  unassigned members.

## WrittenTestTemplateQuestion
- **Purpose:** Associates questions with a template and defines display order.
- **Fields:** `template` (FK), `question` (FK), `order` (PositiveIntegerField,
  default 0). `unique_together = ("template", "question")`, ordered by `order`.

## WrittenTestAttempt
- **Purpose:** A member's attempt at a written test, with an explicit
  lifecycle (issue #1193).
- **Lifecycle:**
  - `status = "in_progress"` — created when the student **starts** the test
    (POST; a GET never mutates). Refreshes and extra tabs reuse the existing
    in-progress attempt.
  - `status = "completed"` — the student submitted and the attempt was
    finalized transactionally (answers + score + assignment completion +
    InstructionReport commit together).
  - Only completed attempts appear in histories and on result pages; an
    in-progress attempt's result URL is not accessible.
- **Fields:** `template` (FK, PROTECT), `student` (FK, PROTECT), `instructor`
  (FK, SET_NULL, null), `date_taken` (auto), `score_percentage` (nullable),
  `passed`, `time_taken` (nullable DurationField), `status`
  (choices `in_progress`/`completed`, default `in_progress`),
  `question_snapshot` (JSONField, null — immutable copy of the test's
  questions captured **at start time**). Snapshot-retained qnums are never
  reused even after the question row is deleted: `Question.save()` already
  folded each qnum into the `QuestionIdSequence` high-water mark when the
  question was saved.
- **Constraints:** partial unique constraint
  `uniq_in_progress_attempt_per_template_student`
  (`UniqueConstraint(fields=["template", "student"], condition=Q(status="in_progress"))`)
  — at most one in-progress attempt per student+template, enforced by the
  database. Retakes are additional *completed* attempts, so a
  template/student pair does **not** identify a unique historical attempt.
- **Properties:** `is_in_progress`, `is_completed`.
- **Legacy attempts:** pre-snapshot attempts were backfilled by a data
  migration to `status="completed"` with `question_snapshot=NULL`, scores,
  pass/fail, and dates preserved. Result pages render a visible banner for
  these, since their content is the live bank version and may have changed.
- **Meta permissions:** `delete_any_written_test_attempt`,
  `view_recent_written_tests`.

### question_snapshot shape

```json
{
  "created_at": "<ISO timestamp>",
  "template_name": "<template name at start>",
  "pass_percentage": 70.0,
  "questions": [
    {
      "qnum": 123,
      "order": 0,
      "category_code": "PRE",
      "category_description": "Pre-solo",
      "question_text": "<html>",
      "option_a": "<html>", "option_b": "<html>",
      "option_c": "<html>", "option_d": "<html>",
      "correct_answer": "A",
      "explanation": "<html>",
      "media_path": "<storage path or null>"
    }
  ]
}
```

Grading, submission validation, and historical result rendering all read
from the snapshot, never from the mutable bank: a question edited mid-test or
after completion cannot change what a student saw or how an attempt scored.

## WrittenTestAnswer
- **Purpose:** A member's answer to one question within an attempt.
- **Fields:** `attempt` (FK, CASCADE), `question` (FK, **PROTECT** — existing
  historical-reference protection, unchanged), `selected_answer` (single
  letter), `is_correct`. `unique_together = ("attempt", "question")`.
- Submitted choices are validated against the *snapshot's* populated options
  at submit time; `is_correct` is computed against the snapshot's
  `correct_answer`.

## WrittenTestAssignment
- **Purpose:** Assigns a written test to a member.
- **Fields:** `template` (FK, related_name `assignments`), `student` (FK),
  `instructor` (FK, SET_NULL, null), `assigned_at` (auto), `completed`
  (BooleanField), `attempt` (OneToOne to `WrittenTestAttempt`, SET_NULL,
  null — set when the assignment is completed). `unique_together =
  ("template", "student")`.
- **Meta permissions:** `delete_any_pending_written_test_assignment`.

## TestPreset
- **Purpose:** Configurable question-distribution presets used when building
  new tests.
- **Fields:** `name` (unique), `description`, `category_weights` (JSONField
  mapping category codes to counts), `is_active`, `sort_order`, `created_at`,
  `updated_at`.
- **Validation:** `clean_fields()` refuses `category_weights` that is not a
  JSON object, or that holds a count that is not a whole number of 0 or
  more. It runs from the admin's preset form and from `full_clean()`, not
  from the preset list's inline edits, which do not include the field. The
  readers (the test builder, `get_total_questions()`, the admin's question
  distribution) read stored weights that are not an object as no questions,
  and leave out only the affected category when a single count is not a
  whole number of 0 or more.
- **Meta permissions:** `can_manage_test_presets`, `can_delete_test_presets`
  — deliberately separate from question-bank management; granting one
  confers no access to the other.
- **Retirement-awareness:** preset-based generation excludes retired
  questions and surfaces the existing count-validation error when fewer than
  the requested number remain available (see [forms.md](forms.md)).
- **Class methods:** `get_active_presets()`, `get_presets_as_dict()`.
- **Instance method:** `get_total_questions()`.

---

## Also See
- [README (App Overview)](README.md)
- [Forms](forms.md)
- [Views](views.md)
- [Management Commands](management.md)
- [Question management user guide](../../docs/knowledge-test-question-management-guide.md)
