from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from tinymce.models import HTMLField

from members.models import Member
from utils.upload_entropy import upload_written_test_media

# Categories (legacy qcodes)


class QuestionCategory(models.Model):
    code = models.CharField(max_length=10, primary_key=True)
    description = models.CharField(max_length=255)

    def __str__(self):
        return self.code


# Test bank questions (legacy test_contents)


class Question(models.Model):
    qnum = models.IntegerField(primary_key=True)
    category = models.ForeignKey(
        QuestionCategory, db_column="code", to_field="code", on_delete=models.CASCADE
    )
    question_text = HTMLField()
    option_a = HTMLField()
    option_b = HTMLField()
    option_c = HTMLField()
    option_d = HTMLField()

    CORRECT_CHOICES = [
        ("A", "A"),
        ("B", "B"),
        ("C", "C"),
        ("D", "D"),
    ]
    correct_answer = models.CharField(max_length=1, choices=CORRECT_CHOICES)
    explanation = HTMLField(blank=True)
    last_updated = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_questions",
        help_text="Member who last updated this question",
    )
    media = models.FileField(
        upload_to=upload_written_test_media,
        null=True,
        blank=True,
        help_text="Optional image or file attachment for the question",
    )
    is_retired = models.BooleanField(
        default=False,
        help_text=(
            "Retired questions are excluded from new test generation and "
            "hidden from the default question-bank view.  They are never "
            "deleted so existing templates and historical attempts remain "
            "intact."
        ),
    )

    class Meta:
        permissions = [
            (
                "can_manage_question_bank",
                "Can create, edit, and retire question bank questions",
            ),
        ]

    def __str__(self):
        text = self.question_text
        return f"Q{self.qnum}: {text[:50]}..."


class QuestionQnumSequence(models.Model):
    """Persistent high-water mark for ``Question.qnum`` allocation.

    ``Question.qnum`` is a primary key, so the naive "max + 1" allocation
    would happily reuse the number of the highest question after it was
    deleted (deletion is possible outside the UI — e.g. legacy imports or
    management commands).  A historical attempt snapshot referencing the
    deleted number would then silently point at an unrelated question.
    The sequence row records the highest qnum ever allocated so a new
    question always gets a number no deleted question ever had.
    """

    # Singleton: always accessed/created as pk=1 (see views allocation).
    last_allocated = models.IntegerField(
        default=0, help_text="Highest Question.qnum ever allocated."
    )

    class Meta:
        verbose_name = "question qnum sequence"

    def __str__(self):
        return f"Question qnum sequence (last allocated: {self.last_allocated})"

    @classmethod
    def sync_to(cls, qnum):
        """Advance the high-water mark so it is at least ``qnum``.

        Non-UI insert paths that assign qnums directly (legacy imports,
        management commands, fixtures) must call this after inserting so
        the UI allocator never hands out a number a question already
        used.  The advance is a single conditional UPDATE whose WHERE
        clause re-checks the stored value under the row lock, so the
        mark only ever moves forward even when callers race: a Python
        read-modify-write could let a stale reader overwrite a higher
        value and move the mark backwards.
        """
        seq, _created = cls.objects.get_or_create(pk=1)
        cls.objects.filter(pk=seq.pk, last_allocated__lt=qnum).update(
            last_allocated=qnum
        )


# Templates or ad-hoc tests


class WrittenTestTemplate(models.Model):
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    questions = models.ManyToManyField(
        Question, through="WrittenTestTemplateQuestion", related_name="templates"
    )
    pass_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("100.00"),
        help_text="Minimum score (in %) required to pass",
    )
    time_limit = models.DurationField(
        null=True, blank=True, help_text="Optional time limit for the test"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="created_written_tests",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [
            (
                "start_unassigned_written_test",
                "Can start and submit an unassigned written test",
            ),
        ]

    def __str__(self):
        return self.name


class WrittenTestTemplateQuestion(models.Model):
    template = models.ForeignKey(WrittenTestTemplate, on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("template", "question")
        ordering = ["order"]


# Student test attempts and results


class WrittenTestAttempt(models.Model):
    """A student's attempt at a written test.

    Attempts follow an explicit lifecycle (issue #1193):

    - ``in_progress``: created when the student starts the test.  The question
      content shown to the student is captured in :attr:`question_snapshot` at
      this moment so that later edits to the question bank cannot change what
      the student saw — or how the test is graded.
    - ``completed``: the student submitted their answers and the attempt was
      finalized.  Completed attempts are the only ones shown in histories and
      on result pages.

    A student may retake a test after completing an attempt, so a
    template/student pair does *not* identify a unique historical attempt; at
    most one attempt per template/student may be ``in_progress`` at a time
    (enforced by a database-level partial unique constraint).
    """

    STATUS_IN_PROGRESS = "in_progress"
    STATUS_COMPLETED = "completed"
    STATUS_CHOICES = [
        (STATUS_IN_PROGRESS, "In progress"),
        (STATUS_COMPLETED, "Completed"),
    ]

    template = models.ForeignKey(
        WrittenTestTemplate, on_delete=models.PROTECT, related_name="attempts"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="written_test_attempts",
        on_delete=models.PROTECT,
    )
    instructor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        related_name="graded_written_tests",
        on_delete=models.SET_NULL,
    )
    date_taken = models.DateTimeField(auto_now_add=True)
    score_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True
    )
    passed = models.BooleanField(default=False)
    time_taken = models.DurationField(
        null=True, blank=True, help_text="Duration student took to complete the test"
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_IN_PROGRESS,
        help_text="In-progress attempts are resumable; completed attempts are final.",
    )
    question_snapshot = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Immutable copy of the test's questions captured when the attempt "
            "was started. NULL on legacy attempts created before snapshots "
            "existed."
        ),
    )

    class Meta:
        permissions = [
            ("delete_any_written_test_attempt", "Can delete any written test attempt"),
            ("view_recent_written_tests", "Can view recent written tests"),
        ]
        constraints = [
            # Literal string: the nested Meta class body cannot resolve
            # STATUS_IN_PROGRESS from the enclosing class scope (class scopes
            # do not nest for name lookup).
            models.UniqueConstraint(
                fields=["template", "student"],
                condition=Q(status="in_progress"),
                name="uniq_in_progress_attempt_per_template_student",
            ),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.question_snapshot is not None:
            # Snapshots keep qnums alive after the question row itself
            # is deleted, so fold the snapshot's highest qnum into the
            # persistent high-water mark on every attempt write.  This
            # runs in the same transaction as the attempt row, so a
            # rolled-back attempt burns no number, and it makes the
            # sequence the single source of truth for snapshot-retained
            # qnums — question allocation never has to rescan the
            # retained snapshot history.
            QuestionQnumSequence.sync_to(
                self.max_qnum_in_snapshot(self.question_snapshot)
            )

    @staticmethod
    def max_qnum_in_snapshot(snapshot):
        """Largest qnum referenced by one retained question snapshot.

        Malformed or legacy entries are skipped; returns 0 when the
        snapshot references no qnum.
        """
        max_qnum = 0
        if not isinstance(snapshot, dict):
            return max_qnum
        for entry in snapshot.get("questions") or []:
            if not isinstance(entry, dict):
                continue
            try:
                qnum = int(entry["qnum"])
            except (KeyError, TypeError, ValueError):
                continue
            if qnum > max_qnum:
                max_qnum = qnum
        return max_qnum

    @property
    def is_in_progress(self):
        return self.status == self.STATUS_IN_PROGRESS

    @property
    def is_completed(self):
        return self.status == self.STATUS_COMPLETED

    def __str__(self):
        if self.is_in_progress:
            return f"{self.student} - {self.template.name} (in progress)"
        status = "Passed" if self.passed else "Failed"
        return f"{self.student} - {self.template.name} on {self.date_taken.date()} ({status})"


class WrittenTestAnswer(models.Model):
    attempt = models.ForeignKey(
        WrittenTestAttempt, related_name="answers", on_delete=models.CASCADE
    )
    question = models.ForeignKey(Question, on_delete=models.PROTECT)
    selected_answer = models.CharField(max_length=1, choices=Question.CORRECT_CHOICES)
    is_correct = models.BooleanField()

    class Meta:
        unique_together = ("attempt", "question")

    def __str__(self):
        return f"{self.attempt.student} - Q{self.question.qnum}: {self.selected_answer}"


class WrittenTestAssignment(models.Model):
    template = models.ForeignKey(
        WrittenTestTemplate, on_delete=models.CASCADE, related_name="assignments"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="assigned_written_tests",
    )
    instructor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="issued_written_tests",
    )
    assigned_at = models.DateTimeField(auto_now_add=True)
    completed = models.BooleanField(default=False)
    attempt = models.OneToOneField(
        WrittenTestAttempt,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        unique_together = ("template", "student")
        permissions = [
            (
                "delete_any_pending_written_test_assignment",
                "Can delete any pending written test assignment",
            ),
        ]

    def __str__(self):
        return f"{self.template.name} → {self.student}"


# Test Presets - configurable test templates


class TestPreset(models.Model):
    """
    Django model for managing quiz test presets and configurations.
    Not a pytest test class - this is a database model.
    """

    __test__ = False  # Explicitly tell pytest this is not a test class

    name = models.CharField(
        max_length=100,
        unique=True,
        help_text="Name of the test preset (e.g., 'ASK21', 'PW5', 'Duty Officer')",
    )
    description = models.TextField(
        blank=True, help_text="Optional description of what this preset is for"
    )
    category_weights = models.JSONField(
        default=dict,
        help_text="Dictionary mapping question category codes to the number of questions to include",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this preset is available for creating new tests",
    )
    sort_order = models.PositiveIntegerField(
        default=100, help_text="Display order (lower numbers appear first)"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]
        permissions = [
            ("can_manage_test_presets", "Can add and change shared test presets"),
            ("can_delete_test_presets", "Can delete shared test presets"),
        ]
        verbose_name = "Test Preset"
        verbose_name_plural = "Test Presets"

    def __str__(self):
        return self.name

    def delete(self, *args, **kwargs):
        """
        Override delete. No automatic protection; admins must manually verify
        that no templates reference this preset before deletion.
        See docs/admin/test-presets.md for manual review steps.
        """
        super().delete(*args, **kwargs)

    @classmethod
    def get_active_presets(cls):
        """Get all test presets that are marked as active."""
        return cls.objects.filter(is_active=True).order_by("sort_order", "name")

    @classmethod
    def get_presets_as_dict(cls):
        """Get active presets as a dictionary matching the old format."""
        presets = {}
        for preset in cls.get_active_presets():
            presets[preset.name] = preset.category_weights
        return presets

    def get_total_questions(self):
        """Calculate the total number of questions in this preset."""
        return sum(self.category_weights.values()) if self.category_weights else 0
