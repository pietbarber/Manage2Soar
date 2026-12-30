## See Also
- [README (App Overview)](README.md)
- [Management Commands](management.md)
- [Signals](signals.md)
- [Utilities](utils.md)
- [Views](views.md)
- [Decorators](decorators.md)
# Models Reference

Detailed descriptions of all Django models in the **instructors** app.

---

## Database Schema

```mermaid
erDiagram
    Member ||--o{ InstructionReport : student
    Member ||--o{ InstructionReport : instructor
    Member ||--o{ GroundInstruction : student
    Member ||--o{ GroundInstruction : instructor
    Member ||--o{ MemberQualification : member
    Member ||--o| StudentProgressSnapshot : student
    Member ||--o| SPRReminderState : instructor
    Member ||--o{ SPRReminderObligation : instructor
    Member ||--o{ SPRReminderObligation : student

    TrainingPhase {
        int id PK
        int number
        string name
    }

    TrainingLesson {
        int id PK
        string code "unique"
        string title
        text description
        string sort_key
        string far_requirement
        string pts_reference
        int phase_id FK "nullable"
        datetime created_at
        datetime updated_at
    }

    SyllabusDocument {
        int id PK
        string slug "unique"
        string title
        text content
    }

    InstructionReport {
        int id PK
        int student_id FK
        int instructor_id FK
        date report_date
        text report_text
        boolean simulator
        datetime created_at
        datetime updated_at
    }

    LessonScore {
        int id PK
        int report_id FK
        int lesson_id FK
        string score
    }

    GroundInstruction {
        int id PK
        int student_id FK
        int instructor_id FK
        date date
        string location
        duration duration
        text notes
        datetime created_at
        datetime updated_at
    }

    GroundLessonScore {
        int id PK
        int session_id FK
        int lesson_id FK
        string score
    }

    ClubQualificationType {
        int id PK
        string code "unique"
        string name
        image icon
        string applies_to
        boolean is_obsolete
        text tooltip
        int permission_group_id FK "nullable"
    }

    MemberQualification {
        int id PK
        int member_id FK
        int qualification_id FK
        boolean is_qualified
        int instructor_id FK "nullable"
        date date_awarded
        date expiration_date
        text notes
        boolean imported
    }

    StudentProgressSnapshot {
        int id PK
        int student_id FK "one-to-one"
        float solo_progress
        float checkride_progress
        int sessions
        datetime last_updated
    }

    SPRReminderState {
        int id PK
        int instructor_id FK "one-to-one"
        int notice_id FK "notifications.Notification, one-to-one, nullable"
        datetime last_emailed_at
        string failed_address
        int consecutive_failures
        datetime last_failure_at
        boolean failure_permanent
        string failure_error_class
        datetime first_refused_at
    }

    SPRReminderObligation {
        int id PK
        int instructor_id FK
        int student_id FK
        date flight_date
        datetime first_noticed_at
        datetime raised_at
        datetime pending_emailed_at
        string overdue_level_emailed
        datetime overdue_emailed_at
    }

    TrainingPhase |o--o{ TrainingLesson : groups
    TrainingLesson ||--o{ LessonScore : scored_on
    TrainingLesson ||--o{ GroundLessonScore : ground_score
    InstructionReport ||--o{ LessonScore : contains_scores
    GroundInstruction ||--o{ GroundLessonScore : scored_lesson
    ClubQualificationType ||--o{ MemberQualification : qualification
    Member |o--o{ MemberQualification : instructor_signoff
```
---

## TrainingPhase

High-level grouping for lessons in the syllabus (e.g., "Before We Fly").

**Fields**

* `number` (PositiveSmallIntegerField): Ordering index for the phase.
* `name` (CharField): Human-readable title of the phase.

**Meta**

* `ordering = ["number"]`

**Methods**

* `__str__()`: Returns `"{number} – {name}"`.

---

## TrainingLesson

Defines a single lesson, with FAA references and rich HTML content.

**Fields**

* `code` (CharField): Unique short identifier (e.g., "2l").
* `title` (CharField): Lesson title (e.g., "Normal Landing").
* `description` (HTMLField): Full HTML content of the lesson.
* `sort_key` (CharField): Auto-generated from `code` on save; used for ordering.
* `far_requirement` (CharField): FAR citation text for solo endorsement.
* `pts_reference` (CharField): PTS citation text for private rating.
* `phase` (ForeignKey → TrainingPhase): Optional grouping phase.
* `created_at` (DateTimeField): Timestamp of creation.
* `updated_at` (DateTimeField): Timestamp of last update.

**Meta**

* `ordering = ["sort_key"]` (natural ordering, so 1.2 sorts before 1.10)

**Methods**

* `is_required_for_solo()`: `True` if `far_requirement` is non-empty.
* `is_required_for_private()`: `True` if `pts_reference` is non-empty.
* `__str__()`: Returns `"{code} – {title}"`.

---

## SyllabusDocument

HTML documents tied to the syllabus (header, supplemental materials).

**Fields**

* `slug` (SlugField): Unique key (e.g., 'header').
* `title` (CharField): Document title.
* `content` (HTMLField): Full HTML content.

**Methods**

* `__str__()`: Returns `title`.

---

## InstructionReport

Flight‐based instructor evaluations submitted per student/date.

**Fields**

* `student` (ForeignKey → Member): Student receiving instruction.
* `instructor` (ForeignKey → Member): Instructor giving instruction.
* `report_date` (DateField): Date of the session.
* `report_text` (HTMLField): Narrative summary.
* `simulator` (BooleanField): Flag for simulator vs flight.
* `created_at`, `updated_at` (DateTimeField): Audit timestamps.

**Meta**

* `unique_together = ('student', 'instructor', 'report_date')`
* `ordering = ['-report_date']`

**Methods**

* `__str__()`: Returns `"{student.full_display_name} – {report_date} by {instructor.full_display_name}"`.

---

## LessonScore

Associates a `TrainingLesson` with a numeric proficiency score under an `InstructionReport`.

**Fields**

* `report` (ForeignKey → InstructionReport)
* `lesson` (ForeignKey → TrainingLesson)
* `score` (CharField): Choice from `SCORE_CHOICES`.

**Meta**

* `unique_together = ('report', 'lesson')`
* `ordering = ['lesson__code']`

---

## GroundInstruction

Logs non-flight instructional sessions in a ground or simulator context.

**Fields**

* `student` (ForeignKey → Member)
* `instructor` (ForeignKey → Member)
* `date` (DateField)
* `location` (CharField, optional)
* `duration` (DurationField, optional)
* `notes` (HTMLField, optional)
* `created_at`, `updated_at` (DateTimeField)

**Meta**

* `ordering = ['-date']`

**Methods**

* `__str__()`: Returns `"{date} – {student} w/ {instructor}"`.

---

## GroundLessonScore

Stores lesson‐level scores tied to a `GroundInstruction` session.

**Fields**

* `session` (ForeignKey → GroundInstruction)
* `lesson` (ForeignKey → TrainingLesson)
* `score` (CharField): Choice from `SCORE_CHOICES`.

**Meta**

* `unique_together = ('session', 'lesson')`
* `ordering = ['lesson__code']`

**Methods**

* `__str__()`: Returns `"{lesson.code} – {get_score_display()}"`.

---

## ClubQualificationType

Defines various club qualifications (e.g., CFI, ASK-Back).

**Fields**

* `code` (CharField): Unique code.
* `name` (CharField)
* `icon` (ImageField, optional)
* `applies_to` (CharField): 'student', 'rated', or 'both'.
* `is_obsolete` (BooleanField)
* `tooltip` (TextField, optional)

**Methods**

* `__str__()`: Returns `name`.

---

## MemberQualification

Tracks assignment of `ClubQualificationType` to a `Member`.

**Fields**

* `member` (ForeignKey → Member)
* `qualification` (ForeignKey → ClubQualificationType)
* `is_qualified` (BooleanField)
* `instructor` (ForeignKey → Member, optional)
* `date_awarded`, `expiration_date` (DateField, optional)
* `notes` (TextField, optional)
* `imported` (BooleanField): Legacy import flag.

**Meta**

* `unique_together = ('member', 'qualification')`

**Methods**

* `__str__()`: Returns `"{member} – {qualification.code}"`.

---

## StudentProgressSnapshot

Precomputed progress summary for dashboard performance.

**Fields**

* `student` (OneToOneField → Member)
* `solo_progress` (FloatField): 0.0–1.0 fraction of solo lessons done.
* `checkride_progress` (FloatField): 0.0–1.0 fraction of rating lessons done.
* `sessions` (IntegerField): Total count of flight + ground sessions.
* `last_updated` (DateTimeField): Auto‑updated timestamp.

**Methods**

* `__str__()`: Returns `"Progress for {student.full_display_name}"`.

---

## SPRReminderState

What one instructor has been told about outstanding Student Progress Reports. At most one row per instructor, written by `instructors/spr_reminders.py`; see [notifications.md](notifications.md).

**Fields**

* `instructor` (OneToOneField → Member)
* `notice` (OneToOneField → notifications.Notification, nullable, `SET_NULL`): The instructor's one consolidated in-app notice. Empty when nothing is outstanding or the row was deleted; a linked notification that is dismissed was dismissed by the member. `cleanup_old_notifications` deletes notifications older than 60 days by default, which empties the link; the next run of either command then writes a fresh notice for an instructor who still owes a report, whether or not a reminder is due and even if the member had dismissed the old one.
* `last_emailed_at` (DateTimeField, nullable): Last time the mail backend accepted a reminder email, from either command.
* `failed_address` (CharField): Address the last failed attempt used. Cleared, like the other failure fields, by the next accepted email, and the next time the row is written after the instructor's address has changed.
* `consecutive_failures` (PositiveSmallIntegerField): Attempts to that address that failed in a row, by either command, each within 12 hours of the one before.
* `last_failure_at` (DateTimeField, nullable): When the last failure was; for an address on the permanent hold, when the hold began. The hold lasts until the run scheduled 7 days later (it is applied 12 hours short of 7 days).
* `failure_permanent` (BooleanField): Whether the address is on the permanent hold. Set at once for an address that does not validate; for a recipient the mail server refused, set only at the end of the run (`settle_refusals`) when the run had an email accepted, when the record still had the address held for a refusal no more than 14 days old as the run tried it (the attempt after the hold has ended, or `--resend`), or when it was the only address refused in the run and had been refused at least 12 hours before (see `first_refused_at` for how long that refusal is remembered).
* `failure_error_class` (CharField): Class name of the last error, never its text; `NothingSent` when the backend reported no message sent, `ValidationError` for an address that does not validate, `SMTPRecipientsRefused` for a recipient refused with a 5xx code (subclasses included) and `SMTPRecipientsNotAccepted` for the same error with any other code.
* `first_refused_at` (DateTimeField, nullable): When the mail server first refused `failed_address` as a recipient, among the failures recorded here; kept through later failures of other kinds and cleared with the other failure fields. It is also emptied when a failure comes more than 14 days (`REFUSAL_MEMORY`, twice `PERMANENT_HOLD`) after the one before, so a refusal after such a gap counts as a first one, not a repeated one.

**Constraints**

* The failure fields are either all empty, or `consecutive_failures` is at least 1 with a non-empty `failed_address` and a `last_failure_at`.
* `failure_permanent` requires a `failure_error_class` of `ValidationError` or a `first_refused_at`.

**Methods**

* `__str__()`: Returns `"SPR reminder state for {instructor}"`.
* `clear_failure()`: Empties the failure fields on the instance; the caller saves.

**Admin**

Read-only (`SPRReminderStateAdmin`): no add, change or delete. The list shows the instructor, the failure count, whether the address is on the permanent hold, the error class and the time of the last failure. Rows with a failure come first, the latest at the top, and the list filters on having failures and on the permanent hold; `failed_address` is not in the list.

---

## SPRReminderObligation

One report an instructor owed (instructor, student, flight date) and what was communicated about it. Kept after the report is filed.

**Fields**

* `instructor` (ForeignKey → Member)
* `student` (ForeignKey → Member)
* `flight_date` (DateField)
* `first_noticed_at` (DateTimeField, nullable): When the report first appeared in the in-app notice.
* `raised_at` (DateTimeField, nullable): When a reminder listing the report last fell due, with or without an email: normally the moment the notice was written afresh or had its date moved for it. It is also stamped when no notice was written because nothing of the instructor's is outstanding in the look-back, so it does not prove a notice existed. A retry of a failed pending email does not change it, unless the same email also lists a date that newly falls due, when every report listed is stamped; a retry of a failed overdue email does when it comes more than 12 hours later, since the overdue reminder falls due again then.
* `pending_emailed_at` (DateTimeField, nullable): When `notify_pending_sprs` last had an email listing it accepted.
* `overdue_level_emailed` (CharField, one of the five escalation levels or empty): Escalation level at which `notify_late_sprs` last had an email accepted.
* `overdue_emailed_at` (DateTimeField, nullable): When that was.

**Constraints**

* Unique on (`instructor`, `flight_date`, `student`).
* `overdue_level_emailed` and `overdue_emailed_at` are set together or both empty.

**Methods**

* `__str__()`: Returns `"SPR owed by {instructor} for {student} on {flight_date}"`.
