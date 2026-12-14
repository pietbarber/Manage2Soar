# Forms in knowledgetest/forms.py

This document describes all forms in `knowledgetest/forms.py`.

---

## TestSubmissionForm
- **Type:** `forms.Form`
- **Purpose:** Handles user submission of written test answers.
- **Fields:** `answers` (hidden JSON payload), `attempt_pk` (optional — the
  in-progress attempt's primary key; optional so a quiz page opened before
  the attempt-binding change deploys reaches the view's "please start the
  test again" path instead of failing form validation).
- **Key Methods:**
  - `clean_answers(self)`: Parses the JSON payload; every key must be a qnum
    and every value one of A–D. Choice-level validation against the
    attempt's snapshot options happens in the view (snapshots are not form
    data).

## QuestionForm
- **Type:** `forms.ModelForm` on `Question` (issue #1193, instructor
  question-bank editor).
- **Purpose:** Create/edit questions from the question-bank UI and the
  contextual editor modal on completed-result reports — the same form in both
  places.
- **Fields:** `category`, `question_text`, `option_a`..`option_d`,
  `correct_answer`, `explanation`, `media`; plus `original_last_updated`
  (hidden, not a model field) carrying the value the form was loaded with so
  the view can perform an **atomic stale-edit check** (optimistic
  concurrency) before writing.
- **Excluded:** `qnum` (allocated insert-only at insert time, never reused),
  `is_retired`, `last_updated`, `updated_by` (managed by the views/admin).
- **Widgets:** TinyMCE on the HTML fields, supplied by the
  `tinymce.models.HTMLField` default widget (matching `QuestionAdmin`).
- **Key Methods:**
  - `clean(self)`: Sanitizes all member-supplied HTML fields with the
    club-wide `sanitize_member_html` bleach allowlist **before** validation
    (stored-XSS convention); requires non-empty question text (tag-stripped);
    requires the option marked correct to itself be populated.
- **Validation errors** are rendered inline by the editor modal's AJAX flow;
  the form is `novalidate` because native constraint bubbles would block that
  flow — server-side validation remains authoritative.

## TestBuilderForm
- **Type:** `forms.Form`
- **Purpose:** Used by instructors to build or edit written test templates.
- **Fields:** `student`, `pass_percentage`, `description`, `must_include`,
  plus one dynamic `weight_<category>` field per category.
- **Key Methods:**
  - `__init__(self, *args, **kwargs)`: Customizes form initialization for
    dynamic question sets. Per-category availability counts **exclude
    retired questions**, so presets cannot request more questions than remain
    usable: a preset weight above availability is clamped to the available
    count as the initial value, and selecting above it still fails
    `max_value` validation (issue #1193).

---

## Also See
- [README (App Overview)](README.md)
- [Models](models.md)
- [Views](views.md)
- [Management Commands](management.md)
