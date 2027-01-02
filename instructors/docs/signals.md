## See Also
- [README (App Overview)](README.md)
- [Management Commands](management.md)
- [Models](models.md)
- [Utilities](utils.md)
- [Views](views.md)
- [Decorators](decorators.md)
# Signals Reference

This document describes the Django signal handlers defined in **instructors/signals.py** that keep the `StudentProgressSnapshot` model in sync with instructional data.

---

## Overview

Receivers on `InstructionReport`, `GroundInstruction`, `LessonScore` and `GroundLessonScore` note which students a save or a delete affects. After the transaction that made the change commits, each noted student's progress snapshot is recomputed once via the `update_student_progress_snapshot()` utility (Issue #1335). Outside a transaction the recompute runs straight away.

The same file also holds the notification receivers, which are described in its module docstring. One of them keeps the consolidated SPR reminder notice current and is described under "SPR reminder notice" below; the others are not covered here.

---

## Signal Handlers

| Signal | Receiver | What it does |
| --- | --- | --- |
| `pre_save` | `remember_prior_snapshot_owner` | On an update, reads the stored row's owner (one query): the student of a report or session, the report or session of a score. This is how a record that is given to another student, or a score that is moved to another report, refreshes the old student as well. Skipped for new rows and for fixture loads. |
| `post_save` | `training_record_saved` | Notes the new owner and the prior one, and registers the recompute with `transaction.on_commit`. |
| `pre_delete` | `load_snapshot_owner_before_delete` | Loads the owner id while the row still exists, if the instance was fetched without it (`only()` / `defer()`); one query in that case, none otherwise. |
| `post_delete` | `training_record_deleted` | Notes the owner from the ids on the deleted instance, and registers the recompute. Logs a warning and does nothing else if the id is not on the instance. |

All four are connected to each of the four models, and all four return early when `is_safe_to_run_signals()` is false.

**Key points:**

* **When the recompute runs:** After the commit of the outermost transaction, not when the row is saved. A transaction that saves a report and then its scores (the Django admin change page, the instruction forms, one report of `import_legacy_instruction`) recomputes each affected student once, after all of those rows are stored. A transaction that is rolled back recomputes nothing.
* **What it does:** Calls `update_student_progress_snapshot()` which:

  1. Counts total sessions (flight reports + ground sessions)
  2. Aggregates lesson scores to compute solo and checkride progress
  3. Updates or creates a `StudentProgressSnapshot` record
* **Why:** Avoids expensive dashboard queries by precomputing progress in a single table.
* **Locking:** `update_student_progress_snapshot()` locks the student's snapshot row. Because the recompute runs after the commit, it holds no other lock at that point, and each student is recomputed in a transaction of its own. Code that locks the snapshot row itself and then a report row (`fill_instruction_report`, `log_ground_instruction`, the written-test submission in `knowledgetest`) keeps that order: snapshot row first.
* **Scores are noted by their parent:** A score row is recorded by its report or session id and turned into a student when the recompute runs. If the parent is gone by then, it was deleted, and its own `post_delete` has noted the student.
* **Failures:** The write is already committed when the recompute runs. An exception in it is logged by the `instructors.signals` logger and not raised; the snapshot stays as it was until the next recompute for that student. A failure for one student does not stop the others. If the affected students cannot be worked out at all, the log entry lists the pending student, report and ground-session ids.
* **The instruction forms:** `fill_instruction_report` and `log_ground_instruction` also call `update_student_progress_snapshot()` inside their own transaction, after writing the scores (Issue #1257), so a failure there leaves nothing saved. The receivers then recompute once more after the commit, to the same values.
* **Limit:** Django sends no model signals for `QuerySet.update()`, `bulk_create`, `bulk_update` or raw SQL, so those do not refresh the snapshot. Nor does adding a `TrainingLesson` that has a requirement field set, or changing a lesson's `far_requirement` or `pts_reference`, which changes the totals the fractions are measured against. Deleting a `TrainingLesson` cascades to its scores, so the students who had a score on it are refreshed, but the other students, whose totals changed as well, are not. The `backfill_student_progress_snapshot` command recomputes the snapshots of all active members. `QuerySet.delete()` does send the signals.

---

## SPR reminder notice

| Signal | Receiver | What it does |
| --- | --- | --- |
| `post_save` on `InstructionReport` | `refresh_spr_notice_on_report` | Two independent steps. First it brings the instructor's consolidated SPR notice up to date (`instructors.spr_reminders.refresh_spr_notice`, 30-day look-back): the filed report leaves the text, and the notice is dismissed when nothing is outstanding. It never writes a notice for an instructor who has none. Then, for a report dated 7 or more days before the club's date, it dismisses the text-based overdue-SPR notifications once the instructor has nothing overdue. The refresh in the first step also dismisses the instructor's text-based reminders whenever it leaves them with a current notice. |

* **Failures:** Each step runs in an `atomic` block of its own. An error in one is logged by the `instructors.signals` logger with the instructor's and the report's primary keys and is not raised: the report is saved, what that step would have changed stays as it was, and the other step still runs.
* **Not run for:** `QuerySet.update()`, `bulk_create` and raw SQL, which send no signals. The reminder commands refresh every current notice at the start of each run, so the notice catches up then.

See [notifications.md](notifications.md) for the notice itself.

---

## Registration

Ensure that **instructors/signals.py** is imported in the app’s `ready()` method, e.g., in **instructors/apps.py**:

```python
# instructors/apps.py
from django.apps import AppConfig

class InstructorsConfig(AppConfig):
    name = 'instructors'

    def ready(self):
        import instructors.signals  # noqa
```

This guarantees the signal handlers are connected when Django starts.
