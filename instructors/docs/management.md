# Management Commands Reference

This document covers the import and backfill commands in `instructors/management/commands/`. The scheduled commands `notify_pending_sprs`, `notify_late_sprs` and `send_instructor_summary_emails` are not covered here; see [notifications.md](notifications.md) for the first two.

---

## `backfill_student_progress_snapshot`

**Filename:** `backfill_student_progress_snapshot.py`
**Purpose:** Recomputes `StudentProgressSnapshot` for all active members.
**Usage:**

```bash
python manage.py backfill_student_progress_snapshot
```

* Iterates over members with active statuses from `siteconfig.MembershipStatus`.
* Calls `update_student_progress_snapshot(member)` for each.
* Prints progress (`[1/42] Updated snapshot for Alice Smith`).

---

## `import_legacy_instruction`

**Filename:** `import_legacy_instruction.py`
**Purpose:** Migrates legacy instructional records into the new models.
**Usage:**

```bash
python manage.py import_legacy_instruction [--date YYYY-MM-DD]
```

* Reads the legacy PostgreSQL database configured as `settings.DATABASES['legacy']`.
* Imports flight instruction reports (`InstructionReport` and associated `LessonScore` entries) and ground instruction sessions.
* Writes each flight report and its scores in one transaction. The `StudentProgressSnapshot` of the student is recomputed after each report or session is committed (see [signals.md](signals.md)), so `backfill_student_progress_snapshot` does not have to be run afterwards.
* Handles date parsing and duplicate avoidance.
* Options:

  * `--date`: Only import instruction records on or after this date.

---

## `import_member_qualifications`

**Filename:** `import_member_qualifications.py`
**Purpose:** Imports member qualification records from legacy data.
**Usage:**

```bash
python manage.py import_member_qualifications
```

* Reads the `quals` table of the legacy database configured as `settings.DATABASES['legacy']`.
* Creates or updates one `MemberQualification` per member and qualification, linking `Member` and `ClubQualificationType`.
* Flags imported records (`imported=True`) and skips rows whose member or qualification code is not found.
* Takes no options.

---

## `import_legacy_syllabus`

**Filename:** `import_legacy_syllabus.py`
**Purpose:** Loads lesson content from legacy HTML files into `TrainingLesson`.
**Usage:**

```bash
python manage.py import_legacy_syllabus
```

* Reads every `.shtml` file in `legacy_syllabus_html/` (hard-coded, relative to the working directory).
* Creates or updates the `TrainingLesson` whose `code` is the filename without the `.shtml` extension, storing the file's HTML as `description`; a new lesson gets a placeholder title.
* Does not import `TrainingPhase` or `SyllabusDocument` records.
* Takes no options.

---

### General Tips

* Ensure your Django settings point to the correct database when importing.
* `import_legacy_instruction` refreshes the snapshots of the students it imports, so it needs no backfill. Run `backfill_student_progress_snapshot` after adding or deleting a `TrainingLesson` that has `far_requirement` or `pts_reference` set, or changing either field on a lesson (in Django admin, for example): those change the totals every student's progress is measured against, and nothing recomputes the snapshots for them. `import_legacy_syllabus` sets only `description` and, for a new lesson, `title`; a lesson it creates has neither requirement field set, so it does not change those totals. The backfill covers members with an active status only.
* Review logs for errors and duplicate warnings.

---

*End of management commands reference.*

## See Also
- [README (App Overview)](README.md)
- [Models](models.md)
- [Signals](signals.md)
- [Utilities](utils.md)
- [Views](views.md)
- [Decorators](decorators.md)
