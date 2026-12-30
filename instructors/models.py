"""Models for flight and ground instruction.

Covers the training syllabus (``TrainingPhase``, ``TrainingLesson``,
``SyllabusDocument``), the records instructors write (``InstructionReport``
and ``GroundInstruction``, each with per-lesson scores), club qualifications
(``ClubQualificationType``, ``MemberQualification`` and the permission grants
tied to them), and the cached ``StudentProgressSnapshot``.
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
