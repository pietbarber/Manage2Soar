"""Models for flight and ground instruction.

Covers the training syllabus (``TrainingPhase``, ``TrainingLesson``,
``SyllabusDocument``), the records instructors write (``InstructionReport``
and ``GroundInstruction``, each with per-lesson scores), club qualifications
(``ClubQualificationType``, ``MemberQualification`` and the permission grants
tied to them), the cached ``StudentProgressSnapshot``, and the record of the
reminders sent about outstanding progress reports (``SPRReminderState``,
``SPRReminderObligation``).
"""

import re

from django.core.exceptions import ValidationError
from django.db import models
from tinymce.models import HTMLField

from members.models import Member, RoleMetadata
from utils.upload_entropy import upload_quals_icon

# Qualification-derived permissions are an explicit security boundary. Add a
# capability here only after reviewing its business impact and endpoint policy.
QUALIFICATION_ALLOWED_PERMISSIONS = frozenset(
    {"instructors.can_manage_ground_instruction"}
)

SCORE_CHOICES = [
    ("1", "1 - Introduced (Discussed/Demonstrated)"),
    ("2", "2 - Practiced"),
    ("3", "3 - Solo Standard"),
    ("4", "4 - Checkride Standard"),
    ("!", "! - Needs Attention"),
]


####################################################
# TrainingPhase model
####################################################
class TrainingPhase(models.Model):
    """A group of lessons in the training syllabus, such as "Before We Fly".

    Phases are ordered by ``number``; ``name`` is the title shown to members.
    """

    number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return f"{self.number} – {self.name}"


def generate_sort_key(code: str) -> str:
    """
    Generate a sort key from a lesson code for natural/version-number sorting.

    Handles nested number formats like "1.10" by zero-padding each segment.
    Examples:
        "1.1"  -> "00001.00001"
        "1.10" -> "00001.00010"
        "2.0"  -> "00002.00000"
        "2a"   -> "00002a"
        "10"   -> "00010"

    This ensures "1.2" sorts before "1.10" (version order, not lexicographic).
    """
    parts = code.split(".")
    padded_parts = []
    for part in parts:
        # Extract leading digits and trailing non-digits (e.g., "2a" -> "2", "a")
        match = re.match(r"^(\d+)(.*)$", part)
        if match:
            num_part = match.group(1).zfill(5)  # Zero-pad to 5 digits
            suffix = match.group(2)
            padded_parts.append(num_part + suffix)
        else:
            # No leading digits, just use as-is
            padded_parts.append(part)
    return ".".join(padded_parts)


####################################################
# TrainingLesson model
####################################################
class TrainingLesson(models.Model):
    """An individual lesson in the training syllabus.

    A lesson has a short unique ``code`` (e.g. "2l"), a ``title``, full HTML
    ``description`` content, and an optional ``phase``; lessons with no phase
    are allowed.

    ``far_requirement`` holds the FAR citation that makes the lesson a solo
    requirement, and ``pts_reference`` the citation that makes it a private
    rating requirement. A lesson counts as required when the matching field is
    non-empty.

    ``sort_key`` is derived from ``code`` on every save (see
    ``generate_sort_key``) and is the default ordering, so "1.2" sorts before
    "1.10".
    """

    code = models.CharField(max_length=5, unique=True)  # e.g., "2l"
    title = models.CharField(max_length=100)  # e.g., "Normal Landing"
    description = HTMLField(blank=True)  # full lesson content from .shtml

    # Sort key for natural/version-number ordering (auto-generated from code)
    sort_key = models.CharField(
        max_length=50,
        blank=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sort key for natural ordering (e.g., 1.2 before 1.10)",
    )

    # FAA compliance tracking (from legacy fields)
    far_requirement = models.CharField(
        max_length=20, blank=True
    )  # e.g., "61.87(i)(16)"
    pts_reference = models.CharField(
        max_length=30, blank=True
    )  # e.g., "61.107(b)(6)(iv)"
    phase = models.ForeignKey(
        TrainingPhase,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lessons",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_key"]

    def save(self, *args, **kwargs):
        """Save the lesson, regenerating ``sort_key`` from ``code`` first."""
        # Auto-generate sort_key from code before saving
        self.sort_key = generate_sort_key(self.code)
        super().save(*args, **kwargs)

    def is_required_for_solo(self):
        """Return True if the lesson has a FAR citation for solo."""
        return bool(self.far_requirement)

    def is_required_for_private(self):
        """Return True if the lesson has a citation for the private rating."""
        return bool(self.pts_reference)

    def __str__(self):
        return f"{self.code} – {self.title}"


####################################################
# SyllabusDocument model
####################################################
class SyllabusDocument(models.Model):
    """An HTML document that accompanies the syllabus.

    Used for content such as the syllabus header or supplemental materials.
    Documents are looked up by their unique ``slug`` (e.g. "header").
    """

    slug = models.SlugField(unique=True)  # e.g. 'header', 'materials'
    title = models.CharField(max_length=200)
    content = HTMLField()

    def __str__(self):
        return self.title


####################################################
# InstructionReport model
####################################################
class InstructionReport(models.Model):
    """An instructor's evaluation of a student after a flight or simulator session.

    There is at most one report per student, instructor and ``report_date``.
    ``report_text`` is the instructor's HTML summary or essay, and
    ``simulator`` marks a simulator session. Per-lesson scores are stored as
    ``LessonScore`` rows (``lesson_scores``). Completing an assigned written
    test also records its result here, with the test's creator as
    ``instructor``: in a new report, or appended to ``report_text`` of the one
    that instructor already has for the student that day.
    """

    student = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="instruction_reports"
    )
    instructor = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="given_instruction_reports"
    )
    report_date = models.DateField()
    report_text = HTMLField(blank=True)  # Instructor's summary / essay
    simulator = models.BooleanField(default=False)  # 🖥️ Simulator session flag
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("student", "instructor", "report_date")
        ordering = ["-report_date"]
        indexes = [
            models.Index(fields=["student"]),
            models.Index(fields=["instructor"]),
            models.Index(fields=["report_date"]),
            models.Index(fields=["student", "instructor", "report_date"]),
        ]

    def __str__(self):
        return (
            f"{self.student.full_display_name} – {self.report_date}"
            f" by {self.instructor.full_display_name}"
        )


####################################################
# LessonScore model
####################################################
class LessonScore(models.Model):
    """The score a student earned on one lesson in an ``InstructionReport``.

    ``score`` takes its values from ``SCORE_CHOICES``; forms check this, the
    database does not. A report holds at most one score per lesson.
    """

    report = models.ForeignKey(
        InstructionReport, on_delete=models.CASCADE, related_name="lesson_scores"
    )
    lesson = models.ForeignKey(TrainingLesson, on_delete=models.CASCADE)
    score = models.CharField(max_length=2, choices=SCORE_CHOICES)

    class Meta:
        unique_together = ("report", "lesson")
        ordering = ["lesson__code"]


####################################################
# GroundInstruction model
####################################################
class GroundInstruction(models.Model):
    """A non-flight instruction session, such as a briefing or simulator time.

    ``location``, ``duration`` and the instructor's HTML ``notes`` are all
    optional. Per-lesson scores are stored as ``GroundLessonScore`` rows
    (``lesson_scores``). The model also defines the
    ``can_manage_ground_instruction`` permission.
    """

    student = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="ground_sessions"
    )
    instructor = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="ground_given"
    )
    date = models.DateField()
    location = models.CharField(max_length=100, blank=True, null=True)
    duration = models.DurationField(blank=True, null=True)
    notes = HTMLField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date"]
        permissions = [
            ("can_manage_ground_instruction", "Can manage ground instruction"),
        ]
        indexes = [
            models.Index(fields=["student"]),
            models.Index(fields=["instructor"]),
            models.Index(fields=["date"]),
        ]

    def __str__(self):
        return f"{self.date} – {self.student} w/ {self.instructor}"


####################################################
# GroundLessonScore model
####################################################
class GroundLessonScore(models.Model):
    """The score a student earned on one lesson in a ``GroundInstruction``.

    The ground-session counterpart of ``LessonScore``, using the same
    ``SCORE_CHOICES``. A session holds at most one score per lesson.
    """

    session = models.ForeignKey(
        "GroundInstruction", on_delete=models.CASCADE, related_name="lesson_scores"
    )
    lesson = models.ForeignKey("TrainingLesson", on_delete=models.CASCADE)
    score = models.CharField(max_length=2, choices=SCORE_CHOICES)

    class Meta:
        unique_together = ("session", "lesson")
        ordering = ["lesson__code"]

    def __str__(self):
        return f"{self.lesson.code} – {self.get_score_display()}"


####################################################
# ClubQualificationType model
####################################################
class ClubQualificationType(models.Model):
    """A kind of club qualification, such as "CFI" or "ASK-Back".

    Each type has a unique ``code``, a display ``name``, and an optional
    ``icon`` and ``tooltip`` for the UI. ``applies_to`` says whether it is for
    students, rated pilots or both, and ``is_obsolete`` retires a type without
    deleting it.

    ``permission_group`` optionally links the type to a bundle Group. Linking
    it is not enough to grant anything: a member with a current qualification
    of this type (qualified, unexpired, type not obsolete) receives only
    those Group permissions that also have a ``QualificationPermissionGrant``
    and are listed in ``QUALIFICATION_ALLOWED_PERMISSIONS``. See
    ``members.auth_backends.QualificationPermissionBackend``. ``clean``
    restricts which Groups qualify, and ``save`` runs ``full_clean`` first.
    """

    # e.g. 'CFI', 'ASK-Back'
    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=100)  # Human-friendly name
    icon = models.ImageField(upload_to=upload_quals_icon, null=True, blank=True)
    applies_to = models.CharField(
        max_length=10,
        choices=[("student", "Student"), ("rated", "Rated"), ("both", "Both")],
        default="both",
    )
    is_obsolete = models.BooleanField(default=False)
    tooltip = models.TextField(blank=True)
    permission_group = models.ForeignKey(
        "auth.Group",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="qualification_types",
        help_text=(
            "Optional opted-in Group whose explicit custom action permissions "
            "apply while qualified; standard add/change/delete/view permissions "
            "are not allowed."
        ),
    )

    def __str__(self):
        return self.name

    def clean(self):
        """Validate ``permission_group`` as a qualification permission bundle.

        Raises:
            ValidationError: If the Group has no role metadata or is not opted
                in as a qualification bundle, is built-in, protected or
                system-managed, or holds any permission outside
                ``QUALIFICATION_ALLOWED_PERMISSIONS``.
        """
        super().clean()
        if not self.permission_group_id:
            return
        try:
            metadata = self.permission_group.role_metadata
        except RoleMetadata.DoesNotExist:
            metadata = None
        if (
            metadata is None
            or not metadata.qualification_permission_bundle
            or metadata.is_builtin
            or metadata.is_protected
            or metadata.is_system_managed
        ):
            raise ValidationError(
                {
                    "permission_group": (
                        "Select an opted-in, non-built-in, non-protected, "
                        "non-system-managed Group."
                    )
                }
            )
        if any(
            f"{permission.content_type.app_label}.{permission.codename}"
            not in QUALIFICATION_ALLOWED_PERMISSIONS
            for permission in self.permission_group.permissions.select_related(
                "content_type"
            )
        ):
            raise ValidationError(
                {
                    "permission_group": (
                        "Qualification bundles cannot include broad "
                        "authentication or administration permissions."
                    )
                }
            )

    def save(self, *args, **kwargs):
        """Run ``full_clean`` before saving.

        This applies validation to saves made outside forms and the admin.
        ``bulk_create``, ``bulk_update`` and ``QuerySet.update()`` bypass it.
        """
        self.full_clean()
        return super().save(*args, **kwargs)


####################################################
# QualificationPermissionGrant model
####################################################
class QualificationPermissionGrant(models.Model):
    """Explicit per-permission approval for a qualification bundle action."""

    group = models.ForeignKey("auth.Group", on_delete=models.CASCADE)
    permission = models.ForeignKey("auth.Permission", on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("group", "permission"),
                name="unique_qualification_permission_grant",
            )
        ]

    def clean(self):
        """Validate that the grant is an approved, already-assigned permission.

        Raises:
            ValidationError: If the group or permission is missing, the
                permission is not in ``QUALIFICATION_ALLOWED_PERMISSIONS``, or
                it is not already assigned to ``group``.
        """
        super().clean()
        permission_name = (
            f"{self.permission.content_type.app_label}.{self.permission.codename}"
            if self.permission_id
            else ""
        )
        if (
            not self.group_id
            or not self.permission_id
            or permission_name not in QUALIFICATION_ALLOWED_PERMISSIONS
        ):
            raise ValidationError(
                "Only explicitly approved, non-CRUD custom action permissions may be qualification-derived."
            )
        if (
            self.group_id
            and self.permission_id
            and not self.group.permissions.filter(pk=self.permission_id).exists()
        ):
            raise ValidationError(
                "The permission must already be assigned to the selected bundle Group."
            )

    def save(self, *args, **kwargs):
        """Run ``full_clean`` before saving.

        This applies validation to saves made outside forms and the admin.
        ``bulk_create``, ``bulk_update`` and ``QuerySet.update()`` bypass it.
        """
        self.full_clean()
        return super().save(*args, **kwargs)


####################################################
# MemberQualification model
####################################################
class MemberQualification(models.Model):
    """A member's status for one ``ClubQualificationType``.

    A member has at most one row per qualification type. ``is_qualified`` is
    the current status; ``instructor`` (optional) is who issued it, and
    ``date_awarded`` and ``expiration_date`` are optional. ``imported`` marks
    rows that came from the legacy data import.
    """

    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    qualification = models.ForeignKey(ClubQualificationType, on_delete=models.CASCADE)
    is_qualified = models.BooleanField(default=True)
    instructor = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="issued_quals",
    )
    date_awarded = models.DateField(null=True, blank=True)
    expiration_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    # track legacy-imported quals
    imported = models.BooleanField(default=False)

    class Meta:
        unique_together = ("member", "qualification")

    def __str__(self):
        return f"{self.member} – {self.qualification.code}"


####################################################
# StudentProgressSnapshot model
####################################################
class StudentProgressSnapshot(models.Model):
    """Precomputed summary of a student's progress, for fast dashboards.

    At most one row per student. ``solo_progress`` and ``checkride_progress``
    are fractions from 0.0 to 1.0 of the solo and rating requirements
    completed, and ``sessions`` is the total number of flight and ground
    instruction sessions.

    Rows are written by ``instructors.utils.update_student_progress_snapshot``;
    do not edit them directly. The receivers in ``instructors.signals`` call
    it after the commit of any transaction in which an ``InstructionReport``,
    ``GroundInstruction``, ``LessonScore`` or ``GroundLessonScore`` was saved
    or deleted through the ORM (Issue #1335), Django admin included. The
    views that record a flight report or ground session
    (``fill_instruction_report`` and ``log_ground_instruction``) also call it
    inside their transaction (Issue #1257), and the
    ``backfill_student_progress_snapshot`` command calls it for every active
    member.

    Writes that send no model signals leave the snapshot as it was until the
    next recompute for that student: ``QuerySet.update()``, ``bulk_create``,
    ``bulk_update`` and raw SQL. So do the ``loaddata`` command, a
    recompute that failed (it is logged), and adding a ``TrainingLesson``
    with ``far_requirement`` or ``pts_reference`` set or changing those
    fields, which set the totals the fractions are measured against. Deleting a ``TrainingLesson``
    cascades to its scores and so refreshes the students who had a score on
    it, but not the other students, whose totals changed too.
    """

    student = models.OneToOneField(Member, on_delete=models.CASCADE)
    solo_progress = models.FloatField(default=0.0)  # 0.0 to 1.0
    checkride_progress = models.FloatField(default=0.0)  # 0.0 to 1.0
    # total instructor sessions
    sessions = models.IntegerField(default=0)
    last_updated = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Progress for {self.student.full_display_name}"


# The escalation levels ``instructors.utils.get_spr_escalation_level`` gives
# an overdue report, least urgent first.
SPR_OVERDUE_LEVELS = ("NOTICE", "REMINDER", "WARNING", "URGENT", "FINAL")

# ``SPRReminderState.failure_error_class`` for an address that does not
# validate, which is never sent to the mail server.
VALIDATION_ERROR_CLASS = "ValidationError"


####################################################
# SPRReminderState model
####################################################
class SPRReminderState(models.Model):
    """What one instructor has been told about outstanding progress reports.

    At most one row per instructor, written by ``instructors.spr_reminders``;
    do not edit it directly. It exists once either reminder command has
    written the instructor a notice or reminded them, and is kept afterwards.

    ``notice`` is the instructor's one consolidated in-app notice; no two
    instructors share one. It is empty when nothing is outstanding, and when
    the ``Notification`` row was deleted: ``cleanup_old_notifications``
    removes notifications older than 60 days by default, which empties the
    link. An instructor with an empty link who owes a report in the
    look-back is written a fresh notice by the next run of either command,
    whether or not a reminder is due for them and even if the member had
    dismissed the deleted one. A linked notification that is dismissed was
    dismissed by the member: the code that retires the notice also clears
    the link.

    ``last_emailed_at`` is the last time the mail backend accepted a reminder
    e-mail for this instructor, from either command.

    The remaining fields describe the failures since then. They are cleared
    together by the next accepted e-mail, and the next time this row is
    written after the instructor's address has stopped being
    ``failed_address``; a constraint keeps them either all empty or
    describing at least one failure. ``failed_address`` is the address the
    last failed attempt used and ``consecutive_failures`` how many attempts
    to it failed in a row, by either command; a failure more than
    ``OVERDUE_RESEND_WINDOW`` after the one before starts again at one.
    ``failure_error_class`` holds the class name of the error and never its
    text, which usually quotes the address; ``NothingSent`` stands for a
    backend that reported no message sent and ``SMTPRecipientsNotAccepted``
    for an ``SMTPRecipientsRefused`` whose code is not a 5xx refusal.

    ``failure_permanent`` says that the address is on the permanent hold
    since ``last_failure_at``. It is set at once for an address that does
    not validate. For a recipient the mail server refused
    (``instructors.spr_reminders.is_recipient_refusal``) it is set only at
    the end of the run, by ``instructors.spr_reminders.settle_refusals``,
    and only when that run had an e-mail accepted, when the record still
    had the address held for a refusal no more than ``REFUSAL_MEMORY`` old
    as the run tried it (the attempt after the hold has ended, or
    ``--resend``), or when it was the only address
    refused in that run and had been refused at least
    ``OVERDUE_RESEND_WINDOW`` before. ``first_refused_at`` is when the
    server first refused the address in the failures recorded here. It is
    kept through later failures of other kinds and emptied, so that the
    next refusal is a first one again, when a failure comes more than
    ``REFUSAL_MEMORY`` (twice ``PERMANENT_HOLD``) after the one before. A
    constraint allows ``failure_permanent`` for
    those two cases alone, a ``failure_error_class`` of ``ValidationError``
    or a ``first_refused_at``.
    """

    FAILURE_FIELDS = (
        "failed_address",
        "consecutive_failures",
        "last_failure_at",
        "failure_permanent",
        "failure_error_class",
        "first_refused_at",
    )

    instructor = models.OneToOneField(
        Member, on_delete=models.CASCADE, related_name="spr_reminder_state"
    )
    notice = models.OneToOneField(
        "notifications.Notification",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    last_emailed_at = models.DateTimeField(null=True, blank=True)
    failed_address = models.CharField(max_length=254, blank=True)
    consecutive_failures = models.PositiveSmallIntegerField(default=0)
    last_failure_at = models.DateTimeField(null=True, blank=True)
    failure_permanent = models.BooleanField(default=False)
    failure_error_class = models.CharField(max_length=100, blank=True)
    first_refused_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "SPR reminder state"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        consecutive_failures=0,
                        failed_address="",
                        last_failure_at__isnull=True,
                        failure_permanent=False,
                        failure_error_class="",
                        first_refused_at__isnull=True,
                    )
                    | (
                        models.Q(
                            consecutive_failures__gte=1,
                            last_failure_at__isnull=False,
                        )
                        & ~models.Q(failed_address="")
                    )
                ),
                name="spr_reminder_state_failure_fields_agree",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(failure_permanent=False)
                    | models.Q(failure_error_class=VALIDATION_ERROR_CLASS)
                    | models.Q(first_refused_at__isnull=False)
                ),
                name="spr_reminder_state_permanent_needs_a_reason",
            ),
        ]

    def __str__(self):
        return f"SPR reminder state for {self.instructor}"

    def clear_failure(self):
        """Empty the failure fields on this instance; the caller saves it."""
        self.failed_address = ""
        self.consecutive_failures = 0
        self.last_failure_at = None
        self.failure_permanent = False
        self.failure_error_class = ""
        self.first_refused_at = None


####################################################
# SPRReminderObligation model
####################################################
class SPRReminderObligation(models.Model):
    """One progress report an instructor owed, and what was said about it.

    A report is an instructor, a student and a flight date; several flights
    with one student on one day are one report. Rows are written by
    ``instructors.spr_reminders`` and kept after the report is filed, as the
    record of what was communicated; nothing deletes them except the removal
    of the instructor or the student.

    ``first_noticed_at`` is when the report first appeared in the
    instructor's in-app notice, and is empty for a report that never has (one
    reminded about by e-mail from outside the look-back the notice covers,
    or while the notice was dismissed). ``raised_at`` is when a reminder
    listing the report last fell due, whether or not an e-mail followed.
    Normally that is the moment the notice was written afresh or had its
    date moved for that reminder; it is stamped as well when no notice was
    written because nothing of the instructor's is outstanding in the
    look-back (a ``--flight-date`` outside it), so it does not prove that a
    notice existed. A later attempt at a pending e-mail that failed does not
    change it, unless the same e-mail lists a date that newly falls due,
    when every report it lists is stamped; an attempt at an overdue one does when it comes more than
    ``OVERDUE_RESEND_WINDOW`` after, since the overdue reminder falls due
    again then.
    ``pending_emailed_at`` is when ``notify_pending_sprs`` last had an e-mail
    listing the report accepted. ``overdue_level_emailed`` and
    ``overdue_emailed_at`` are the escalation level at which
    ``notify_late_sprs`` last had one accepted, and when; a constraint keeps
    them set or empty together. The e-mail fields are set only after the
    mail backend accepted the message, which is not proof that it arrived.
    """

    instructor = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="spr_reminder_obligations"
    )
    student = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="+")
    flight_date = models.DateField()
    first_noticed_at = models.DateTimeField(null=True, blank=True)
    raised_at = models.DateTimeField(null=True, blank=True)
    pending_emailed_at = models.DateTimeField(null=True, blank=True)
    overdue_level_emailed = models.CharField(
        max_length=10,
        blank=True,
        choices=[(level, level) for level in SPR_OVERDUE_LEVELS],
    )
    overdue_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "SPR reminder obligation"
        constraints = [
            # Instructor and date first: that is how the rows are looked up.
            models.UniqueConstraint(
                fields=["instructor", "flight_date", "student"],
                name="unique_spr_reminder_obligation",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(overdue_level_emailed="", overdue_emailed_at__isnull=True)
                    | models.Q(
                        overdue_level_emailed__in=SPR_OVERDUE_LEVELS,
                        overdue_emailed_at__isnull=False,
                    )
                ),
                name="spr_reminder_obligation_overdue_level_and_time_agree",
            ),
        ]

    def __str__(self):
        return f"SPR owed by {self.instructor} for {self.student} on {self.flight_date}"
