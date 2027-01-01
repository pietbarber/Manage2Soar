"""Models for the written-test app: question bank, tests, attempts, presets.

The question bank is ``QuestionCategory`` and ``Question``, with
``QuestionIdSequence`` as the allocator for ``Question.qnum``. A test is a
``WrittenTestTemplate`` with ordered questions; ``WrittenTestAssignment``
gives one to a student, and ``WrittenTestAttempt`` with its
``WrittenTestAnswer`` rows records a sitting. ``TestPreset`` stores
per-category question counts for the test builder.

``Question.save()`` raises the ``QuestionIdSequence`` counter when it is
behind, on each save, and saving an existing ``Question`` runs the
``post_save`` receiver in ``knowledgetest.signals`` when that module is
loaded. An attempt carries its own copy of the questions in
``question_snapshot``, taken when it is started; the field is null on
attempts that predate snapshots. Attempts protect their template and
student from deletion, and answers protect their question.

Custom permissions checked by ``knowledgetest.views`` and
``knowledgetest.permissions`` are declared in these models' ``Meta`` classes.
"""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from tinymce.models import HTMLField

from members.models import Member
from utils.upload_entropy import upload_written_test_media

# Categories (legacy qcodes)


class QuestionCategory(models.Model):
    """A category of written-test questions, keyed by a short ``code``."""

    code = models.CharField(max_length=10, primary_key=True)
    description = models.CharField(max_length=255)

    def __str__(self):
        return self.code


# Test bank questions (legacy test_contents)


class Question(models.Model):
    """A multiple-choice question in the written-test question bank.

    Each question belongs to a ``QuestionCategory`` and has up to four
    options (A to D; the question-bank editor lets B to D be left empty), one
    ``correct_answer``, an optional ``explanation`` and an optional ``media``
    attachment.

    ``qnum`` is the primary key. Questions created in the question-bank
    editor get their number from ``QuestionIdSequence``, which never issues
    the same number twice, even after a question is deleted; the Django admin
    and the legacy import set ``qnum`` explicitly. Questions are normally
    retired (``is_retired``) rather than deleted: deleting one removes it
    from every template, and is blocked while any answer references it.

    The model also defines the ``can_manage_question_bank`` permission.
    """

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

    @property
    def is_image_media(self):
        """True when the attached media file looks like a displayable image.

        Based on the file extension only (case-insensitive); used by the
        shared question-preview include (``question_preview.html``) to
        decide whether to render an inline ``<img>`` alongside the
        attachment link.  That include renders in both the read-only
        preview modal and the editor's saved-version pane, so this
        property affects both surfaces.  Returns False when no media is
        attached.
        """
        # Local binding: truthiness or ``is None`` tests on the FieldFile
        # property itself do not narrow ``Optional[FieldFile]`` for type
        # checkers.
        media = self.media
        if media is None:
            return False
        # ``name`` is typed Optional by the stubs; an empty name never
        # matches an image extension, so ``or ""`` preserves behavior.
        name = media.name or ""
        return name.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))

    def save(self, *args, **kwargs):
        """Keep the qnum allocator counter in step on every save path.

        The question-bank create view allocates qnums through
        ``QuestionIdSequence`` itself; this override covers paths that
        bypass the view (e.g. Django admin) so the counter never lags
        behind the highest qnum in use.  That is what guarantees a deleted
        question's qnum is never re-allocated, even if it was the highest
        one.

        The counter is advanced on *every* save, not only inserts: editing
        the primary key in Django admin makes Django try an UPDATE that
        affects no rows and fall back to an INSERT under the new pk while
        ``_state.adding`` stays False, so an insert-gated sync would miss
        it and could later re-issue that qnum.  The ``__lt`` guard below
        keeps the counter monotonic, so this is a no-op for updates whose
        qnum is already recorded.
        """
        QuestionIdSequence.objects.get_or_create(id=1)
        # Single conditional UPDATE: the ``__lt`` guard keeps the counter
        # monotonic even if two concurrent saves commit out of order,
        # unlike a read-modify-write in Python.
        QuestionIdSequence.objects.filter(
            id=1, last_allocated_qnum__lt=self.qnum
        ).update(last_allocated_qnum=self.qnum)
        super().save(*args, **kwargs)

    def __str__(self):
        text = self.question_text
        return f"Q{self.qnum}: {text[:50]}..."


class QuestionIdSequence(models.Model):
    """Singleton, persistent, monotonic allocator for ``Question.qnum``.

    ``MAX(qnum) + 1`` would reuse identifiers whenever the highest-numbered
    question is deleted (e.g. via Django admin), which could silently rebind
    historical answers to an unrelated new question.  This row is locked with
    ``select_for_update()`` during allocation and its counter never decreases,
    so allocated qnums are never reused even if questions are deleted.  It is
    seeded from the existing ``MAX(qnum)`` in migration 0014 and kept in step
    by ``Question.save()`` on every save path (including admin primary-key
    changes); the allocator also compares it against the live ``MAX(qnum)``
    at allocation time so pre-existing questions cannot collide with it.
    """

    id = models.PositiveIntegerField(primary_key=True, default=1)
    last_allocated_qnum = models.PositiveIntegerField(
        default=0, help_text="Highest qnum ever allocated; never decreases."
    )

    class Meta:
        verbose_name = "question ID sequence"
        verbose_name_plural = "question ID sequence"

    def __str__(self):
        return f"question qnum sequence (last allocated: {self.last_allocated_qnum})"


# Templates or ad-hoc tests


class WrittenTestTemplate(models.Model):
    """A written test: a named, ordered set of questions with a pass mark.

    Questions are linked through ``WrittenTestTemplateQuestion``, which holds
    their order. ``pass_percentage`` is the minimum score needed to pass
    (100% by default). ``time_limit`` is optional and is not currently
    enforced when a test is taken.

    The model also defines the ``start_unassigned_written_test`` permission.
    """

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
    """Places a ``Question`` in a ``WrittenTestTemplate`` at a given ``order``.

    A question can appear at most once in a template.
    """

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
    """A student's answer to one question in a ``WrittenTestAttempt``.

    Stores the option chosen and whether it was correct. An attempt has at
    most one answer per question, and a question cannot be deleted while any
    answer references it.
    """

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
    """A written test assigned to a student, normally by an instructor.

    A student can be assigned a given template only once. ``completed`` and
    ``attempt`` are set together when the student submits the test.
    ``attempt`` is that first submitted ``WrittenTestAttempt``; later retakes
    are not linked, and it becomes null if the attempt is deleted, while
    ``completed`` stays true.

    The model also defines the
    ``delete_any_pending_written_test_assignment`` permission.
    """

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

    def clean_fields(self, exclude=None):
        """Also refuse weights that are not an object of whole, non-negative counts.

        The field takes any JSON, and the test builder and the admin read it
        as a mapping of category code to a number of questions. The check is
        made here and not in ``clean()`` so that it is skipped when
        ``category_weights`` is excluded: the admin's preset list saves
        ``is_active`` and ``sort_order`` through a form without this field,
        and an error keyed on a field the form does not have would be a
        server error there. Rows saved before this check existed, or saved
        without ``full_clean()``, may still hold something else, and the
        readers allow for that.
        """
        errors = {}
        try:
            super().clean_fields(exclude=exclude)
        except ValidationError as error:
            errors = error.update_error_dict(errors)
        checked = "category_weights" not in (exclude or ())
        if checked and "category_weights" not in errors:
            message = self._category_weights_error()
            if message:
                errors["category_weights"] = [ValidationError(message)]
        if errors:
            raise ValidationError(errors)

    def _category_weights_error(self):
        """Return what is wrong with ``category_weights``, or None."""
        weights = self.category_weights
        if not isinstance(weights, dict):
            return (
                "Enter a JSON object that maps category codes to numbers of "
                'questions, for example {"GF": 5}.'
            )
        bad = sorted(
            str(code)
            for code, weight in weights.items()
            if isinstance(weight, bool) or not isinstance(weight, int) or weight < 0
        )
        if bad:
            return (
                "The number of questions must be a whole number of 0 or more "
                f"for: {', '.join(bad)}."
            )
        return None

    def delete(self, *args, **kwargs):
        """
        Override delete. No automatic protection; admins must manually verify
        that no templates reference this preset before deletion.
        See docs/admin/test-presets.md for manual review steps.
        """
        return super().delete(*args, **kwargs)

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
        """Calculate the total number of questions in this preset.

        Weights that are not an object count as none, and a value that is
        not a whole number of 0 or more as 0, so that a row holding such
        data can still be listed in the admin and corrected there. The
        admin's question distribution leaves out the same values.
        """
        weights = self.category_weights
        if not isinstance(weights, dict):
            return 0
        return sum(
            weight
            for weight in weights.values()
            if isinstance(weight, int) and not isinstance(weight, bool) and weight > 0
        )
