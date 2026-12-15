# Knowledge Test Question Management - User Guide

This guide is for instructors who manage the written-test **question bank**:
creating questions, fixing poorly-worded ones, retiring obsolete ones, and
editing questions directly from a student's completed test report.

Students who just want to take a written test can skip to
[How Students Take a Test](#how-students-take-a-test).

---

## Who Can Manage the Question Bank?

Question-bank management is a club permission (`can_manage_question_bank`),
granted to the **Instructor Admins** group. You do **not** need to be a
Django staff member or site admin.

If you can't see the menu link or get "403 Forbidden", your account doesn't
have the permission — ask a webmaster about your role. Note that previewing
a test as a Chief Flight Instructor is **read-only**; it does not grant
question-bank access.

---

## Accessing the Question Bank

### 1. **Instructor Tools Menu**
1. Click **Instructor Tools** in the top navigation
2. Click **Knowledge Test Management**

### 2. **Direct URL**
You can also bookmark it: `/question-bank/`

---

## Browsing and Finding Questions

The bank lists questions 25 per page with:

- **Search**: type a question number (e.g. `3001`) or words from the question
  text, then click **Filter**. A question-number search also highlights the
  matching row — this is how notification deep links (`?q=<qnum>`) work.
- **Category filter**: narrow to one question category.
- **Status filter**:
  - **Active** (default) — only questions available for new tests
  - **Retired** — only retired questions
  - **All** — everything

Each row shows the question number, category, a text snippet, the correct
answer, an Active/Retired badge, and **who last edited it and when**.

💡 When a member edits a question, instructors who created tests using it get
a notification whose link opens the bank **with that question highlighted**
(`?q=3001`).

---

## Creating a Question

### Step 1: Open the Editor
1. Click **New Question** on the bank page
2. A modal editor opens with a rich-text (TinyMCE) editor. There is no live
   preview while you type: when **editing** an existing question, a read-only
   pane at the bottom shows the currently *saved* version for reference, and
   it does not reflect your unsaved changes

### Step 2: Fill in the Form
- **Category**: required
- **Question text**: required (bold text, images, etc. are allowed)
- **Options A–D**: at least the one you mark correct must be filled in
- **Correct answer**: A, B, C, or D
- **Explanation**: shown to students after submission (optional but encouraged)
- **Attachment**: optional image/file (e.g. a diagram)

### Step 3: Save
Click **Save question**. If something is missing, the modal re-opens with the
errors marked inline and your text preserved. Question numbers are assigned
automatically and are **never reused**, so old notifications and reports keep
pointing at the right question.

---

## Editing a Question

1. Find the question in the bank (search or filter)
2. Click the **✏️ Edit** button on its row — the same modal editor opens,
   pre-filled with the current content. A read-only pane below the form shows
   the saved version as students see it; it stays on the old content until you
   save
3. Change what you need and **Save**

### "This question was modified by another instructor"
The editor remembers the version you loaded it with. If someone else saved
their changes first, your save is rejected with this message instead of
silently overwriting their work — reload the editor, re-apply your changes,
and save again.

### Edits never rewrite history
Changing a question changes **future tests only**. Every completed attempt
keeps the exact wording, options, and correct answer the student was shown —
see [What Happens When a Question Changes](#what-happens-when-a-question-changes).

---

## Retiring and Reactivating Questions

Some questions shouldn't appear in new tests but must not be deleted (old
tests, reports, and in-progress attempts still reference them).

### Retire
1. Click the **🗄️ Retire** button on the question's row
2. Confirm the dialog

The question:
- disappears from the default **Active** view (find it via the
  **Retired** or **All** status filter)
- is excluded from new test generation, must-include lists, and category
  counts
- remains fully intact in every existing test and report

### Reactivate
1. Filter to **Retired** (or **All**)
2. Click **♻️ Reactivate** and confirm

The question returns to the default view and to new-test generation.

⚠️ The question-bank interface has **no delete button, by design**. If a
question truly must be removed from the database, that's a webmaster job.

---

## How Students Take a Test

The test-taking flow changed to protect historical results:

1. The student opens their assigned test and clicks **Start test**
2. At that moment the system takes an immutable **snapshot** of every
   question — wording, options, correct answer, explanation, attachment, and
   order
3. The student answers and submits; grading uses the **snapshot**, not the
   live bank
4. If the student closes the tab and returns, the in-progress test resumes
   from its snapshot — same questions, same order — but **unsubmitted
   selections are not saved**: the student must re-enter their answers
   before submitting
5. A student may **retake** a test after completing one; each attempt is kept
   separately

### For students: "Please start the test again"
If a test was opened before a site update (or the session went stale),
submitting may ask you to start the test again. Nothing is lost — just click
**Start test** once more and re-enter your answers.

---

## Fixing a Question from a Student's Report

This is the fastest way to correct a question you spotted in a real result:

1. Open the student's **completed test report** (from their history or your
   notification)
2. If you manage the question bank, each question has an **Edit Question**
   action
3. Click it — the editor modal opens with the **current bank version** of
   that question (plus the student preview)
4. Fix the wording or answer and **Save**

You stay on the same report page. The student's answers, score, and pass/fail
are **never changed** — the report still shows exactly what the student saw.

---

## What Happens When a Question Changes

Because reports render from the attempt's snapshot, a report can legitimately
disagree with the current bank. The system says so explicitly:

- A **warning banner at the top** of the report: question content has changed
  since this attempt
- A **per-question marker** identifying exactly which questions were modified
  and which parts changed

This is informational: it tells you (and anyone reviewing the result) that
the report reflects the wording the student actually saw. The student's grade
is unaffected.

Reports from before snapshots existed (legacy attempts) show a banner saying
the displayed content is the **current** bank version and may have changed
since the attempt.

---

## Troubleshooting

### I can't see "Knowledge Test Management" in Instructor Tools
- Your account needs the question-bank permission (Instructor Admins role)
- Membership must be active

### "This question was modified by another instructor"
- Someone saved a newer version first. Reload the editor and re-apply your
  changes.

### The retired question isn't in the list
- The default view shows **Active** only. Switch the status filter to
  **Retired** or **All**.

### The student's report shows different wording than the bank
- Working as intended: the report shows the snapshot from when the test was
  started. The warning banner lists what changed since.

### A test I'm building asks for more questions than exist
- Retired questions don't count toward availability. Un-retire a question,
  add a new one, or lower the category weight.

---

## Best Practices

### For Editors
- **Fix forward**: edit the question, don't worry about old reports — they
  are protected snapshots
- **Retire, don't ask for deletion**: retired questions stay out of new
  tests without breaking history
- **Review the editor fields** before saving — the modal has no live preview
  of unsaved changes (the pane in the edit modal shows the previously saved
  version, not your edits)
- **Write good explanations**: they're part of the snapshot students see
  after submitting

### For Instructors Building Tests
- Retired questions are excluded automatically; you don't need to avoid them
  by hand
- Retired or unknown must-include question numbers are dropped; if nothing
  usable remains and no category weights are set, the builder shows a
  "No questions selected" error rather than creating an empty test

### For Everyone
- When a student flags a badly-worded question, fix it from their report —
  it takes one modal and one save

---

## Also See
- [Knowledgetest App Documentation](../knowledgetest/docs/README.md)
- [Data Model](../knowledgetest/docs/models.md)
- [Views](../knowledgetest/docs/views.md)
