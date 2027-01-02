"""Models for the duty roster app.

The models fall into these groups:

- Scheduling inputs per member: ``MemberBlackout``, ``DutyPreference``,
  ``DutyPairing`` and ``DutyAvoidance``.
- Configurable roles: ``DutyRoleDefinition``, its
  ``DutyQualificationRequirement`` rows and ``MemberDutyQualification``.
- The roster itself: ``DutyAssignment``, one row per operations day, and its
  ``DutyAssignmentRole`` rows.
- Requests tied to a day: ``InstructionSlot``, ``OpsIntent`` and
  ``GliderReservation``.
- Duty swaps: ``DutySwapRequest`` and ``DutySwapOffer``.
- ``DutyRosterMessage``, the single announcement shown on the calendar.

Side effects to know about before editing:

- ``DutyRosterMessage.save`` sanitizes ``content`` with ``bleach`` and then
  runs ``full_clean``. ``DutySwapOffer.save`` recomputes
  ``is_blackout_conflict`` for a swap offer that has a proposed date.
- The conflict checks for a reservation are in ``GliderReservation.clean``;
  ``GliderReservationForm.save`` runs ``full_clean`` before saving.
- Receivers in ``duty_roster.signals`` are connected to two models here.
  Saving a ``DutyAssignment`` refreshes the ``DutyAssignmentRole`` rows that
  mirror its crew columns (skipped when ``update_fields`` names none of
  them), and deleting one closes, after commit, the open swap requests for
  that date and the pending swap offers proposing it, unless a row for the
  date exists again by then. Saving an ``InstructionSlot``, including through
  ``accept`` and ``reject``, can send e-mail to instructors or the student
  and clears a cached pending count.
- ``DutyAssignmentRole`` and ``InstructionSlot`` rows are deleted with their
  ``DutyAssignment``. ``DutySwapRequest``, ``OpsIntent`` and
  ``GliderReservation``, among others, refer to a day by date only, so
  nothing cascades to them.
- ``duty_roster.apps`` does not import the receivers under some management
  commands, ``migrate`` and ``loaddata`` among them.
"""

import re
from decimal import Decimal

import bleach
from bleach.css_sanitizer import CSSSanitizer
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from tinymce.models import HTMLField

from members.models import Member
from siteconfig.models import ReservationLimitPeriod, SiteConfiguration

# Allowed HTML tags and attributes for roster messages
ALLOWED_TAGS = [
    "p",
    "br",
    "strong",
    "em",
    "u",
    "ul",
    "ol",
    "li",
    "a",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "span",
    "div",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "caption",
]

ALLOWED_ATTRIBUTES = {
    "a": ["href", "title", "target", "rel"],
    "span": ["style"],
    "div": ["style"],
    "th": ["scope", "colspan", "rowspan"],
    "td": ["colspan", "rowspan"],
}

# CSS Sanitizer for inline styles
CSS_SANITIZER = CSSSanitizer(
    allowed_css_properties=["color", "background-color", "font-weight", "text-align"]
)


class DutyRosterMessage(models.Model):
    """
    Singleton model for the Rostermeister's message displayed at the top of the duty calendar.

    This replaces the plain-text `duty_roster_announcement` field in SiteConfiguration,
    providing rich HTML content editable through TinyMCE.

    Only one instance of this model should exist at a time.
    """

    content = HTMLField(
        blank=True,
        default="",
        help_text="Rich HTML message displayed at the top of the duty calendar. "
        "Leave blank to hide the announcement.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="When unchecked, the message will not be displayed even if content exists.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="duty_roster_message_updates",
        help_text="Last person to update this message.",
    )

    class Meta:
        verbose_name = "Duty Roster Message"
        verbose_name_plural = "Duty Roster Message"  # Singular since it's a singleton
        permissions = [
            (
                "edit_dutyroster_message",
                "Can edit the duty roster message",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id__lte=1),
                name="singleton_only_one_instance",
                violation_error_message="Only one Duty Roster Message instance is allowed.",
            )
        ]

    def __str__(self):
        if self.content:
            # Strip HTML and truncate for display
            text = re.sub(r"<[^>]+>", "", self.content)
            return f"Rostermeister Message: {text[:50]}..."
        return "Rostermeister Message (empty)"

    def clean(self):
        """Enforce singleton constraint at validation level to prevent race conditions."""
        if not self.pk and DutyRosterMessage.objects.exists():
            raise ValidationError(
                "Only one Duty Roster Message instance is allowed. "
                "Please edit the existing message instead of creating a new one."
            )

    def save(self, *args, **kwargs):
        """
        Validate singleton constraint and sanitize HTML content before saving.

        Strips dangerous HTML tags (script, iframe, etc.) while preserving safe
        formatting tags to prevent XSS attacks.
        """
        # Sanitize HTML content to prevent XSS
        if self.content:
            self.content = bleach.clean(
                self.content,
                tags=ALLOWED_TAGS,
                attributes=ALLOWED_ATTRIBUTES,
                css_sanitizer=CSS_SANITIZER,
                strip=True,  # Strip disallowed tags instead of escaping
            )

        self.full_clean()  # Call clean() for validation
        super().save(*args, **kwargs)

    @classmethod
    def get_message(cls):
        """
        Get the current active message, or None if no message exists or is inactive.

        Returns:
            DutyRosterMessage instance or None
        """
        message = cls.objects.first()
        if message and message.is_active and message.content.strip():
            return message
        return None

    @classmethod
    def get_or_create_message(cls):
        """
        Get existing message or create an empty one.

        Uses select_for_update() to prevent race conditions in distributed
        environments (production runs on 2-pod Kubernetes cluster).

        Returns:
            DutyRosterMessage instance (created if necessary)
        """
        from django.db import transaction

        with transaction.atomic():
            # Use select_for_update() with row-level lock on id=1 to prevent race condition
            # Lock id=1 specifically before checking existence and creating
            message = cls.objects.select_for_update().filter(id=1).first()
            if not message:
                # Use get_or_create within locked context to handle concurrent creation
                # Must specify id=1 for singleton constraint (id__lte=1)
                message, created = cls.objects.get_or_create(
                    id=1, defaults={"content": "", "is_active": True}
                )
            return message


class MemberBlackout(models.Model):
    """A date on which a member is unavailable for duty.

    The roster generators do not assign the member on that date. There is at
    most one row per member and date.
    """

    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    date = models.DateField()
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        unique_together = ("member", "date")
        ordering = ["date"]

    def __str__(self):
        return f"{self.member.full_display_name} unavailable on {self.date}"


class DutyPreference(models.Model):
    """A member's duty-scheduling preferences; one row per member.

    ``dont_schedule`` and ``scheduling_suspended`` each keep the member out of
    generated rosters, and ``suspended_reason`` explains a suspension.

    The ``*_percent`` fields say how the member wants their duty split across
    the roles they hold. A zero excludes the member from that role, unless
    every role they hold is zero, in which case they are treated as fully
    available for each.

    ``max_assignments_per_month`` is a monthly rate that the roster
    generators turn into a cap: the rate times the number of months being
    generated, rounded up (0.5 is about once every two months over a longer
    range). A rate of 0 blocks all assignments in both generators.
    ``allow_weekend_double`` opts in to being scheduled on both days of a
    weekend, and ``preferred_day`` is an optional preference for Saturday or
    Sunday.
    """

    member = models.OneToOneField(Member, on_delete=models.CASCADE)
    preferred_day = models.CharField(
        max_length=10,
        choices=[("sat", "Saturday"), ("sun", "Sunday")],
        blank=True,
        null=True,
    )
    comment = models.TextField(blank=True, null=True)
    dont_schedule = models.BooleanField(default=False)
    scheduling_suspended = models.BooleanField(default=False)
    suspended_reason = models.CharField(max_length=255, blank=True, null=True)
    last_duty_date = models.DateField(blank=True, null=True)

    instructor_percent = models.PositiveIntegerField(default=0)
    duty_officer_percent = models.PositiveIntegerField(default=0)
    ado_percent = models.PositiveIntegerField(default=0)
    towpilot_percent = models.PositiveIntegerField(default=0)
    commercial_pilot_percent = models.PositiveIntegerField(default=0)
    max_assignments_per_month = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal("2.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("12.00")),
        ],
        help_text="Monthly assignment rate (0.5 means about once every two months over a range)",
    )

    allow_weekend_double = models.BooleanField(
        default=False,
        help_text="I'm fine being scheduled both Saturday and Sunday on the same weekend",
    )

    def __str__(self):
        return f"Preferences for {self.member.full_display_name}"


class DutyRoleDefinition(models.Model):
    """Configurable duty role definition for a club/site configuration."""

    LEGACY_ROLE_CHOICES = [
        ("instructor", "Instructor"),
        ("towpilot", "Tow Pilot"),
        ("duty_officer", "Duty Officer"),
        ("assistant_duty_officer", "Assistant Duty Officer"),
        ("commercial_pilot", "Commercial Pilot"),
        ("surge_towpilot", "Surge Tow Pilot"),
        ("surge_instructor", "Surge Instructor"),
    ]

    site_configuration = models.ForeignKey(
        SiteConfiguration,
        on_delete=models.CASCADE,
        related_name="duty_role_definitions",
    )
    key = models.SlugField(
        max_length=64,
        help_text="Stable internal key used in scheduling and integrations.",
    )
    display_name = models.CharField(
        max_length=80,
        help_text="Human-readable role label used when no legacy terminology override applies.",
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=100)
    legacy_role_key = models.CharField(
        max_length=32,
        blank=True,
        null=True,
        choices=LEGACY_ROLE_CHOICES,
        help_text=(
            "Optional mapping to legacy role terminology fields in Site Configuration. "
            "If set, terminology labels from Site Configuration take precedence."
        ),
    )
    shift_code = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="Optional shift identifier (e.g. am, pm) for role/slot segmentation.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "display_name"]
        unique_together = ("site_configuration", "key")

    def __str__(self):
        return f"{self.display_name} ({self.key})"


class DutyQualificationRequirement(models.Model):
    """Eligibility requirements for a dynamic duty role definition."""

    TYPE_LEGACY_ROLE_FLAG = "legacy_role_flag"
    TYPE_LEGACY_GLIDER_RATING = "legacy_glider_rating"
    TYPE_MEMBER_DUTY_QUAL = "member_duty_qualification"

    REQUIREMENT_TYPE_CHOICES = [
        (TYPE_LEGACY_ROLE_FLAG, "Legacy member role flag"),
        (TYPE_LEGACY_GLIDER_RATING, "Legacy glider rating"),
        (TYPE_MEMBER_DUTY_QUAL, "Member duty qualification code"),
    ]

    role_definition = models.ForeignKey(
        DutyRoleDefinition,
        on_delete=models.CASCADE,
        related_name="qualification_requirements",
    )
    requirement_type = models.CharField(max_length=32, choices=REQUIREMENT_TYPE_CHOICES)
    requirement_value = models.CharField(
        max_length=64,
        help_text=(
            "For legacy role flag, use member field name (e.g. instructor). "
            "For legacy glider rating, use rating value (e.g. commercial). "
            "For member duty qualification, use qualification code."
        ),
    )
    is_required = models.BooleanField(default=True)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["id"]
        unique_together = (
            "role_definition",
            "requirement_type",
            "requirement_value",
        )

    def __str__(self):
        return f"{self.role_definition.key}: {self.requirement_type}={self.requirement_value}"


class MemberDutyQualification(models.Model):
    """Per-member duty qualification used by the dynamic role prototype."""

    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="duty_qualifications",
    )
    qualification_code = models.SlugField(max_length=64)
    is_qualified = models.BooleanField(default=True)
    awarded_date = models.DateField(blank=True, null=True)
    expires_on = models.DateField(blank=True, null=True)
    notes = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["qualification_code"]
        unique_together = ("member", "qualification_code")

    def __str__(self):
        return f"{self.member.full_display_name}: {self.qualification_code}"

    @property
    def is_current(self) -> bool:
        if not self.is_qualified:
            return False
        if self.expires_on is None:
            return True
        return self.expires_on >= timezone.localdate()


class DutyPairing(models.Model):
    """A member's preference to be scheduled on duty with another member.

    ``member`` is the one expressing the preference and ``pair_with`` the
    member they would like to work with. The roster generators treat it as a
    mutual preference between the two, not a requirement.
    """

    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="pairing_source"
    )
    pair_with = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="pairing_target"
    )

    def __str__(self):
        return f"{self.member.full_display_name} prefers to work with {self.pair_with.full_display_name}"


class DutyAvoidance(models.Model):
    """A rule that two members must not be scheduled on duty together.

    The roster generators apply it in both directions, whichever of the two
    is stored as ``member`` and which as ``avoid_with``.
    """

    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="avoid_source"
    )
    avoid_with = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="avoid_target"
    )

    def __str__(self):
        return f"{self.member.full_display_name} must not work with {self.avoid_with.full_display_name}"


class DutyAssignment(models.Model):
    """The duty crew for one operations day; one row per ``date``.

    The crew is stored twice. The original columns (``duty_officer``,
    ``assistant_duty_officer``, ``instructor``, ``tow_pilot``,
    ``commercial_pilot`` and the two surge roles) remain, and each filled
    column is mirrored as a ``DutyAssignmentRole`` row (``role_rows``), which
    also carries any dynamic roles. A ``post_save`` signal calls
    ``sync_role_rows_from_legacy_fields`` to refresh the mirror; writes that
    bypass ``save()``, such as ``QuerySet.update``, do not.
    ``get_member_for_role`` reads the role row first and falls back to the
    column.

    ``is_scheduled`` distinguishes a scheduled operations day from an ad-hoc
    one; ``is_confirmed`` is only meaningful for ad-hoc days.
    ``surge_notified`` and ``tow_surge_notified`` record that a notice asking
    for a surge instructor or surge tow pilot has been sent, so that the
    automatic notice is not sent again. The primary instructor's manual
    surge request also sets ``surge_notified`` and can be re-sent regardless
    of it. Publishing a roster that empties a day's surge instructor or
    surge tow pilot slot clears the matching flag.

    ``DutySwapRequest`` and ``OpsIntent`` refer to a duty day by its date,
    not by a foreign key to this model.

    The model also defines the ``view_duty_delinquents`` permission.
    """

    LEGACY_ROLE_TO_FIELD = {
        "instructor": "instructor",
        "duty_officer": "duty_officer",
        "assistant_duty_officer": "assistant_duty_officer",
        "towpilot": "tow_pilot",
        "commercial_pilot": "commercial_pilot",
        "surge_instructor": "surge_instructor",
        "surge_towpilot": "surge_tow_pilot",
    }

    date = models.DateField(unique=True)

    # Primary duty roles
    duty_officer = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_duty_officer",
    )
    assistant_duty_officer = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="as_ado"
    )
    instructor = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_instructor",
    )
    surge_instructor = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_surge_instructor",
    )
    tow_pilot = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_tow_pilot",
    )
    commercial_pilot = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_commercial_pilot",
    )
    surge_tow_pilot = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="as_surge_tow_pilot",
    )
    surge_notified = models.BooleanField(default=False)  # for instructor emails
    tow_surge_notified = models.BooleanField(default=False)  # for tow pilot emails

    # Location & scheduling
    location = models.ForeignKey(
        "logsheet.Airfield", null=True, blank=True, on_delete=models.SET_NULL
    )
    # True = scheduled ops, False = ad-hoc
    is_scheduled = models.BooleanField(default=True)
    # Only used if is_scheduled is False
    is_confirmed = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["date"]
        permissions = [
            ("view_duty_delinquents", "Can view duty delinquents"),
        ]

    def __str__(self):
        return f"{self.date} @ {self.location.identifier if self.location else 'Unknown Field'}"

    @property
    def active_instruction_slots(self):
        """Return instruction slots that have not been cancelled.

        Use this in templates instead of instruction_slots.all to ensure
        cancelled student requests are excluded from counts and lists (issue #668).
        select_related("student") is included to avoid N+1 queries when templates
        render slot.student.full_display_name for each slot.
        """
        return self.instruction_slots.select_related("student").exclude(
            status="cancelled"
        )

    def get_member_for_role(self, role_key: str):
        """Dual-read helper: normalized role row first, legacy field fallback."""
        role_row = (
            self.role_rows.select_related("member").filter(role_key=role_key).first()
        )
        if role_row:
            return role_row.member

        field_name = self.LEGACY_ROLE_TO_FIELD.get(role_key)
        if field_name:
            return getattr(self, field_name, None)
        return None

    def sync_role_rows_from_legacy_fields(self):
        """Sync normalized legacy role rows from legacy assignment columns.

        This keeps normalized rows aligned for all legacy role keys without
        touching dynamic role rows (role keys not in LEGACY_ROLE_TO_FIELD).
        """
        legacy_role_keys = tuple(self.LEGACY_ROLE_TO_FIELD.keys())
        existing_rows_by_key = {
            row.role_key: row
            for row in DutyAssignmentRole.objects.filter(
                assignment=self,
                role_key__in=legacy_role_keys,
            )
        }
        rows_to_create = []
        rows_to_update = []
        rows_to_delete = []

        for role_key, field_name in self.LEGACY_ROLE_TO_FIELD.items():
            member = getattr(self, field_name, None)
            existing_row = existing_rows_by_key.get(role_key)

            if member:
                if existing_row is None:
                    rows_to_create.append(
                        DutyAssignmentRole(
                            assignment=self,
                            role_key=role_key,
                            member=member,
                            legacy_role_key=role_key,
                            shift_code="",
                        )
                    )
                    continue

                row_changed = False
                if existing_row.member_id != member.pk:
                    existing_row.member = member
                    row_changed = True
                if existing_row.legacy_role_key != role_key:
                    existing_row.legacy_role_key = role_key
                    row_changed = True
                if existing_row.shift_code != "":
                    existing_row.shift_code = ""
                    row_changed = True

                if row_changed:
                    rows_to_update.append(existing_row)
            elif existing_row is not None:
                rows_to_delete.append(existing_row.pk)

        if rows_to_create:
            DutyAssignmentRole.objects.bulk_create(rows_to_create)

        if rows_to_update:
            DutyAssignmentRole.objects.bulk_update(
                rows_to_update,
                ["member", "legacy_role_key", "shift_code"],
            )

        if rows_to_delete:
            DutyAssignmentRole.objects.filter(pk__in=rows_to_delete).delete()


class DutyAssignmentRole(models.Model):
    """Normalized assignment rows for legacy and dynamic duty roles."""

    assignment = models.ForeignKey(
        DutyAssignment,
        on_delete=models.CASCADE,
        related_name="role_rows",
    )
    role_key = models.SlugField(max_length=64)
    member = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="duty_assignment_roles",
    )
    role_definition = models.ForeignKey(
        DutyRoleDefinition,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assignment_rows",
    )
    legacy_role_key = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Legacy role mapping used for compatibility with fixed assignment fields.",
    )
    shift_code = models.CharField(
        max_length=16,
        blank=True,
        default="",
    )

    class Meta:
        ordering = ["assignment__date", "role_key"]
        unique_together = ("assignment", "role_key")

    def __str__(self):
        member_name = self.member.full_display_name if self.member else "Unassigned"
        return f"{self.assignment.date} {self.role_key}: {member_name}"


class InstructionSlot(models.Model):
    """
    Represents a student's request for instruction on a specific duty day.

    Workflow:
    1. Student sees instructor scheduled, requests instruction (status=pending)
    2. Instructor reviews request, accepts or rejects (instructor_response)
    3. If accepted, student is notified and slot is confirmed
    4. If rejected, student is notified and can try another date
    """

    # Instruction type choices - what kind of instruction the student wants
    INSTRUCTION_TYPE_CHOICES = [
        ("field_check", "Field Check"),
        ("general", "General Instruction"),
        ("flight_review", "Flight Review (BFR)"),
        ("wings", "WINGS Program"),
        ("pre_solo", "Pre-Solo Practice"),
        ("checkride_prep", "Checkride Preparation"),
        ("other", "Other (see notes)"),
    ]

    assignment = models.ForeignKey(
        "DutyAssignment", on_delete=models.CASCADE, related_name="instruction_slots"
    )
    student = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="instruction_requests"
    )
    instructor = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_students",
        help_text="The instructor assigned to work with this student",
    )

    # Student's instruction request details
    instruction_types = models.JSONField(
        default=list,
        blank=True,
        help_text="List of instruction types requested (e.g., ['field_check', 'general'])",
    )
    student_notes = models.TextField(
        blank=True,
        help_text="Additional notes from student about what they want to work on",
    )

    # Student's request status (from student's perspective)
    STATUS_CHOICES = [
        ("pending", "Pending"),  # Student has requested, awaiting instructor response
        ("confirmed", "Confirmed"),  # Instructor accepted, student is scheduled
        ("waitlist", "Waitlist"),  # Student is on waitlist for this day
        ("cancelled", "Cancelled"),  # Student cancelled their request
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")

    # Instructor's response (from instructor's perspective)
    INSTRUCTOR_RESPONSE_CHOICES = [
        ("pending", "Pending"),  # Instructor hasn't responded yet
        ("accepted", "Accepted"),  # Instructor accepted this student
        ("rejected", "Rejected"),  # Instructor declined this student
    ]
    instructor_response = models.CharField(
        max_length=20,
        choices=INSTRUCTOR_RESPONSE_CHOICES,
        default="pending",
        help_text="Instructor's response to the student's request",
    )

    # Optional note from instructor (e.g., reason for rejection, scheduling note)
    instructor_note = models.TextField(
        blank=True,
        help_text="Optional note from instructor to student",
    )

    # Track when instructor responded
    instructor_response_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the instructor responded to this request",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["assignment__date", "created_at"]
        unique_together = ["assignment", "student"]  # One request per student per day

    def __str__(self):
        return f"{self.student.full_display_name} for {self.assignment.date} ({self.status})"

    def get_instruction_types_display(self):
        """Return human-readable list of instruction types requested."""
        type_map = dict(self.INSTRUCTION_TYPE_CHOICES)
        return [type_map.get(t, t) for t in self.instruction_types]

    def get_instruction_types_text(self):
        """Return comma-separated string of instruction types."""
        types = self.get_instruction_types_display()
        if not types:
            return ""
        # Filter out any None values for type safety
        return ", ".join(t for t in types if t is not None)

    def accept(self, instructor, note=""):
        """Instructor accepts this student's request."""
        self.instructor = instructor
        self.instructor_response = "accepted"
        self.status = "confirmed"
        self.instructor_note = note
        self.instructor_response_at = timezone.now()
        self.save()

    def reject(self, note=""):
        """Instructor rejects this student's request."""
        self.instructor_response = "rejected"
        self.status = "cancelled"
        self.instructor_note = note
        self.instructor_response_at = timezone.now()
        self.save()


class DutySwapRequest(models.Model):
    """
    Represents a request from a duty crew member who needs coverage for their assigned duty.

    Workflow:
    1. Member sees they're scheduled, clicks "Request Swap" (status=open)
    2. Request goes to all eligible members OR a specific member (request_type)
    3. Other members can make offers (DutySwapOffer)
    4. Requester accepts an offer → swap/cover completed (status=fulfilled)
    5. If nobody takes it, nothing escalates automatically. Two management
       commands act on open requests, and only where the deployment
       schedules them: ``remind_open_swap_requests`` sends reminder e-mails
       14, 7, 3 and 1 days before the duty date, and
       ``expire_past_swap_requests`` marks the request expired once that
       date has passed
    """

    # Static role keys; display titles are resolved at runtime
    ROLE_CHOICES = [
        ("DO", "Duty Officer"),
        ("ADO", "Assistant Duty Officer"),
        ("INSTRUCTOR", "Instructor"),
        ("TOW", "Tow Pilot"),
        ("DYNAMIC", "Dynamic Role"),
    ]

    REQUEST_TYPE_CHOICES = [
        ("general", "General Broadcast"),  # Sent to all eligible members
        ("direct", "Direct Request"),  # Sent to specific member only
    ]

    STATUS_CHOICES = [
        ("open", "Open"),  # Request is active, accepting offers
        ("fulfilled", "Fulfilled"),  # An offer was accepted, swap complete
        ("cancelled", "Cancelled"),  # Requester cancelled the request
        ("expired", "Expired"),  # Duty day passed without resolution
    ]

    requester = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="swap_requests"
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    dynamic_role_key = models.SlugField(
        max_length=64,
        blank=True,
        default="",
        help_text="Non-legacy dynamic role key when role is DYNAMIC.",
    )
    dynamic_role_label = models.CharField(
        max_length=80,
        blank=True,
        default="",
        help_text="Display label snapshot for a dynamic role request.",
    )
    original_date = models.DateField()

    request_type = models.CharField(
        max_length=10, choices=REQUEST_TYPE_CHOICES, default="general"
    )
    # For direct requests, who was specifically asked
    direct_request_to = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="swap_requests_received",
        help_text="If direct request, the specific member asked",
    )

    # Note from requester explaining why they need coverage
    notes = models.TextField(blank=True, help_text="Reason for needing coverage")

    is_emergency = models.BooleanField(
        default=False, help_text="Urgent request (IMSAFE, medical, etc.)"
    )

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="open")

    # Which offer was accepted (if fulfilled)
    accepted_offer = models.OneToOneField(
        "DutySwapOffer",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="fulfilled_request",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        permissions = [
            ("view_all_swap_requests", "Can view all duty swap requests"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(role="DYNAMIC")
                    & ~models.Q(dynamic_role_key="")
                    & ~models.Q(dynamic_role_label="")
                )
                | (
                    ~models.Q(role="DYNAMIC")
                    & models.Q(dynamic_role_key="")
                    & models.Q(dynamic_role_label="")
                ),
                name="swap_request_dynamic_role_metadata_consistency",
            )
        ]

    # Legacy compatibility
    @property
    def is_fulfilled(self):
        return self.status == "fulfilled"

    def get_role_title(self):
        """Get the display title for this role from site config."""
        from siteconfig.utils import get_role_title

        if self.role == "DYNAMIC":
            return self.dynamic_role_label or self.dynamic_role_key or "Dynamic Role"

        role_map = {
            "DO": "duty_officer",
            "ADO": "assistant_duty_officer",
            "INSTRUCTOR": "instructor",
            "TOW": "towpilot",
        }
        return get_role_title(role_map.get(self.role, self.role))

    def is_critical_role(self):
        """Returns True if this role is critical for operations (Tow Pilot or DO)."""
        return self.role in ("DO", "TOW")

    def days_until_duty(self):
        """Returns the number of days until the duty date."""
        today = timezone.now().date()
        return (self.original_date - today).days

    def get_urgency_level(self):
        """Returns urgency level: 'normal', 'soon', 'urgent', or 'emergency'."""
        if self.is_emergency:
            return "emergency"
        days = self.days_until_duty()
        if days < 3:
            return "emergency"
        elif days <= 7:
            return "urgent"
        elif days <= 14:
            return "soon"
        else:
            return "normal"

    def __str__(self):
        role_title = self.get_role_title()
        return f"{role_title} swap for {self.original_date} by {self.requester.full_display_name}"


class DutySwapOffer(models.Model):
    """
    Represents an offer from a member to help with a swap request.

    Workflow:
    1. Member sees open swap request
    2. Member creates offer (cover or swap with proposed date)
    3. Requester reviews offers, accepts one
    4. Accepted offer triggers duty assignment updates
    5. Other pending offers are auto-declined
    """

    swap_request = models.ForeignKey(
        "DutySwapRequest", on_delete=models.CASCADE, related_name="offers"
    )
    offered_by = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="swap_offers_made"
    )

    OFFER_TYPE_CHOICES = [
        ("cover", "Cover (I'll take your shift)"),
        ("swap", "Swap (I'll take yours if you take mine)"),
    ]
    offer_type = models.CharField(max_length=10, choices=OFFER_TYPE_CHOICES)

    # Used only if offer_type == 'swap'
    proposed_swap_date = models.DateField(
        null=True, blank=True, help_text="Date offerer wants requester to take"
    )

    # Note from offerer (optional)
    notes = models.TextField(blank=True, help_text="Optional note about the offer")

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("accepted", "Accepted"),
        ("declined", "Declined"),
        # Closed by the system: another offer was accepted, the request was
        # closed, or the day a swap offer proposed is no longer available.
        ("auto_declined", "Auto-declined"),
        ("withdrawn", "Withdrawn"),  # Offerer withdrew their offer
    ]
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="pending")

    # Track if proposed date is in requester's blackout
    is_blackout_conflict = models.BooleanField(
        default=False, help_text="True if proposed swap date is in requester's blackout"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def check_blackout_conflict(self):
        """Check if proposed swap date conflicts with requester's blackout dates."""
        if self.offer_type != "swap" or not self.proposed_swap_date:
            return False

        # MemberBlackout is already defined in this module, no import needed

        return MemberBlackout.objects.filter(
            member=self.swap_request.requester, date=self.proposed_swap_date
        ).exists()

    def save(self, *args, **kwargs):
        # Auto-check blackout conflict before saving
        if self.offer_type == "swap" and self.proposed_swap_date:
            self.is_blackout_conflict = self.check_blackout_conflict()
        super().save(*args, **kwargs)

    def __str__(self):
        if self.offer_type == "swap" and self.proposed_swap_date:
            return f"{self.offered_by.full_display_name} offers swap ({self.proposed_swap_date}) for {self.swap_request.original_date}"
        return f"{self.offered_by.full_display_name} offers to cover {self.swap_request.original_date}"


class OpsIntent(models.Model):
    """A member's stated plan to fly on a given date.

    ``available_as`` is a list of activity keys from ``AVAILABLE_ACTIVITIES``;
    older rows may hold the keys in ``LEGACY_ACTIVITY_LABELS``. ``glider`` and
    ``notes`` are optional. There is at most one row per member and date.
    """

    member = models.ForeignKey(Member, on_delete=models.CASCADE)
    date = models.DateField(db_index=True)
    # e.g. ["club_single", "club_two", "guest"]
    # Centralize available activities so templates and admin can render
    # consistent labels. Keys here are stored in the JSONField.
    AVAILABLE_ACTIVITIES = [
        ("club_single", "Fly Club Single-Seater"),
        ("club_two", "Fly Club Two-Seater"),
        ("guest", "Fly with Guest"),
        ("private", "Fly Private Glider"),
        ("faa_practical_test", "FAA Practical Test"),
    ]

    # Backward-compatible labels for legacy stored activity keys.
    LEGACY_ACTIVITY_LABELS = {
        "club": "Club glider",
        "towpilot": "Tow Pilot",
        "glider_pilot": "Glider Pilot",
        "instruction": "instruction",
    }

    available_as = models.JSONField(default=list)
    glider = models.ForeignKey(
        "logsheet.Glider", null=True, blank=True, on_delete=models.SET_NULL
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("member", "date")

    def __str__(self):
        return f"{self.member.full_display_name} available on {self.date}"

    def available_as_labels(self):
        """Return a list of human-friendly labels for the stored activity keys."""
        mapping = dict(self.AVAILABLE_ACTIVITIES)
        mapping.update(self.LEGACY_ACTIVITY_LABELS)
        return [mapping.get(k, k) for k in (self.available_as or [])]


class GliderReservation(models.Model):
    """
    Glider reservation system for members to reserve club gliders ahead of time.

    Key features:
    - Members can reserve gliders for specific dates and time slots
    - Tracks yearly reservation count per member
    - SiteConfiguration controls enable/disable and max reservations per year
    - Considers whether glider is a trainer (2-seater)
    - Integrated with logsheet reminders and daily ops email

    See Issue #410 and docs/workflows/issue-190-glider-reservation-design.md
    """

    # Core reservation data
    member = models.ForeignKey(
        "members.Member",
        on_delete=models.CASCADE,
        related_name="glider_reservations",
    )
    glider = models.ForeignKey(
        "logsheet.Glider",
        on_delete=models.CASCADE,
        related_name="reservations",
    )
    date = models.DateField(
        db_index=True,
        help_text="Date of the reserved flight",
    )
    start_time = models.TimeField(
        blank=True,
        null=True,
        help_text="Preferred start time (optional, can be general 'morning' or 'afternoon')",
    )
    end_time = models.TimeField(
        blank=True,
        null=True,
        help_text="Expected end time (optional)",
    )

    # Reservation type
    RESERVATION_TYPE_CHOICES = [
        ("solo", "Solo Flight"),
        ("badge", "Badge Flight"),
        ("guest", "Guest Flying"),
        ("other", "Other"),
    ]
    reservation_type = models.CharField(
        max_length=20,
        choices=RESERVATION_TYPE_CHOICES,
        default="solo",
        help_text="Type of flight operation planned",
    )

    # Time preference (simpler than specific times)
    TIME_PREFERENCE_CHOICES = [
        ("morning", "Morning (first flights)"),
        ("midday", "Midday"),
        ("afternoon", "Afternoon"),
        ("full_day", "Full Day"),
        ("specific", "Specific Time"),
    ]
    time_preference = models.CharField(
        max_length=20,
        choices=TIME_PREFERENCE_CHOICES,
        default="morning",
        help_text="General time preference for the reservation",
    )

    # Status tracking
    STATUS_CHOICES = [
        ("confirmed", "Confirmed"),
        ("cancelled", "Cancelled"),
        ("completed", "Completed"),
        ("no_show", "No Show"),
    ]
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default="confirmed",
        db_index=True,
    )

    # Additional details
    purpose = models.TextField(
        blank=True,
        help_text="Additional details about the planned flight (badge attempt details, guest info, etc.)",
    )

    # Cancellation tracking
    cancelled_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="When the reservation was cancelled",
    )
    cancellation_reason = models.TextField(
        blank=True,
        help_text="Reason for cancellation",
    )

    # Administrative tracking
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["date", "time_preference", "start_time"]
        indexes = [
            models.Index(fields=["date", "glider"]),
            models.Index(fields=["member", "date"]),
            models.Index(fields=["date", "status"]),
        ]
        # Prevent double-booking: one glider can have one active reservation per day/time
        constraints = [
            models.UniqueConstraint(
                fields=["glider", "date", "time_preference"],
                condition=models.Q(status="confirmed"),
                name="unique_active_reservation_per_slot",
            ),
        ]

    def __str__(self):
        glider_str = str(self.glider) if self.glider else "Unknown Glider"
        member_str = (
            self.member.full_display_name
            if self.member and hasattr(self.member, "full_display_name")
            else "Unknown Member"
        )
        return f"{member_str} - {glider_str} on {self.date}"

    @property
    def is_active(self):
        """Check if this reservation is still active (confirmed and in the future)."""
        return self.status == "confirmed" and self.date >= timezone.now().date()

    @property
    def is_trainer(self):
        """Check if the reserved glider is a trainer (2-seater)."""
        return self.glider and self.glider.seats >= 2

    @classmethod
    def get_member_yearly_count(cls, member, year=None):
        """
        Get the count of reservations a member has made for a given year.
        Used to enforce max_reservations_per_year limit.
        """
        if year is None:
            year = timezone.now().year

        return cls.objects.filter(
            member=member,
            date__year=year,
            status__in=["confirmed", "completed"],  # Don't count cancelled/no-show
        ).count()

    @classmethod
    def get_member_monthly_count(cls, member, year=None, month=None):
        """
        Get the count of reservations a member has made for a given month.
        Used to enforce max_reservations_per_month limit.
        """
        if year is None:
            year = timezone.now().year
        if month is None:
            month = timezone.now().month

        return cls.objects.filter(
            member=member,
            date__year=year,
            date__month=month,
            status__in=["confirmed", "completed"],  # Don't count cancelled/no-show
        ).count()

    @classmethod
    def get_member_quarterly_count(cls, member, year=None, quarter=None, month=None):
        """
        Get the count of reservations a member has made for a given calendar quarter.
        Used to enforce quarterly reservation limits.
        """
        now = timezone.now()
        if year is None:
            year = now.year

        if month is not None and not 1 <= month <= 12:
            raise ValueError("month must be between 1 and 12")

        if quarter is None:
            quarter_source_month = month if month is not None else now.month
            quarter = ((quarter_source_month - 1) // 3) + 1

        if not 1 <= quarter <= 4:
            raise ValueError("quarter must be between 1 and 4")

        start_month = ((quarter - 1) * 3) + 1
        end_month = start_month + 2

        return cls.objects.filter(
            member=member,
            date__year=year,
            date__month__gte=start_month,
            date__month__lte=end_month,
            status__in=["confirmed", "completed"],  # Don't count cancelled/no-show
        ).count()

    @classmethod
    def get_reservations_by_year(cls, member):
        """
        Return reservation counts grouped by year for a member.
        Returns a dict like {2024: 3, 2025: 1}
        """
        from django.db.models import Count
        from django.db.models.functions import ExtractYear

        return dict(
            cls.objects.filter(
                member=member,
                status__in=["confirmed", "completed"],
            )
            .annotate(year=ExtractYear("date"))
            .values("year")
            .annotate(count=Count("id"))
            .values_list("year", "count")
        )

    @classmethod
    def get_reservations_for_date(cls, date):
        """Get all confirmed reservations for a specific date."""
        return cls.objects.filter(date=date, status="confirmed").select_related(
            "member", "glider"
        )

    @classmethod
    def get_unavailable_time_preferences(
        cls, glider, reservation_date, exclude_pk=None
    ):
        """Return time preferences blocked for an aircraft on a date."""
        conflicts = cls.objects.filter(
            glider=glider,
            date=reservation_date,
            status="confirmed",
        )
        if exclude_pk is not None:
            conflicts = conflicts.exclude(pk=exclude_pk)

        reserved_preferences = set(conflicts.values_list("time_preference", flat=True))
        all_preferences = {value for value, _label in cls.TIME_PREFERENCE_CHOICES}
        if "full_day" in reserved_preferences:
            return all_preferences
        if reserved_preferences:
            reserved_preferences.add("full_day")
        return reserved_preferences

    @classmethod
    def can_member_reserve(cls, member, year=None, month=None, config=None):
        """
        Check if a member can make a new reservation based on configured primary period
        (yearly or quarterly) and optional monthly limits.
        Returns tuple: (can_reserve: bool, message: str)
        """
        if config is None:
            config = SiteConfiguration.objects.first()
        if not config:
            return False, "Site configuration is not available."

        # Check if reservations are enabled
        if not config.allow_glider_reservations:
            return False, "Glider reservations are currently disabled."

        # Check primary period limit (0 = unlimited)
        max_per_period = config.max_reservations_per_year
        reservation_limit_period = getattr(
            config,
            "reservation_limit_period",
            ReservationLimitPeriod.YEARLY,
        )
        if max_per_period > 0:
            if reservation_limit_period == ReservationLimitPeriod.QUARTERLY:
                target_year = year if year is not None else timezone.now().year
                target_month = month if month is not None else timezone.now().month
                if not 1 <= target_month <= 12:
                    raise ValueError("month must be between 1 and 12")
                quarter = ((target_month - 1) // 3) + 1
                current_count = cls.get_member_quarterly_count(
                    member,
                    year=target_year,
                    quarter=quarter,
                )
                if current_count >= max_per_period:
                    return (
                        False,
                        f"You have reached your limit of {max_per_period} reservations for Q{quarter} {target_year}.",
                    )
            else:
                target_year = year if year is not None else timezone.now().year
                current_count = cls.get_member_yearly_count(member, target_year)
                if current_count >= max_per_period:
                    return (
                        False,
                        f"You have reached your limit of {max_per_period} reservations for {target_year}.",
                    )

        # Check monthly limit (0 = unlimited)
        max_per_month = config.max_reservations_per_month
        if max_per_month > 0:
            monthly_count = cls.get_member_monthly_count(member, year, month)
            if monthly_count >= max_per_month:
                return (
                    False,
                    f"You have reached your limit of {max_per_month} reservations for this month.",
                )

        return True, "OK"

    def clean(self):
        """Validate the reservation before saving."""
        from django.db import transaction

        # Check if glider is grounded
        if self.glider and self.glider.is_grounded:
            raise ValidationError(
                f"Glider {self.glider} is currently grounded and cannot be reserved."
            )

        # Check if glider is club-owned (private gliders shouldn't be reservable)
        if self.glider and not self.glider.club_owned:
            raise ValidationError(
                f"Glider {self.glider} is privately owned and cannot be reserved through this system."
            )

        # Check if glider is active
        if self.glider and not self.glider.is_active:
            raise ValidationError(f"Glider {self.glider} is not currently active.")

        # For two-seater reservations, check site config
        if self.glider and self.glider.seats >= 2:
            config = SiteConfiguration.objects.first()
            if config and not config.allow_two_seater_reservations:
                raise ValidationError(
                    "Two-seater glider reservations are not currently allowed."
                )

        # Validate times if specific time preference
        if self.time_preference == "specific":
            if not self.start_time:
                raise ValidationError(
                    "Start time is required when using specific time preference."
                )

        # Check existing reservation conflicts. GliderReservationForm.save() locks
        # the aircraft row across this validation and write, serializing all time
        # preferences for one aircraft. The database UniqueConstraint provides a
        # second safety net for identical slots.
        if self.status == "confirmed":
            with transaction.atomic():
                # Lock existing reservations for this glider/date to prevent concurrent modifications
                conflicts = (
                    GliderReservation.objects.filter(
                        glider=self.glider,
                        date=self.date,
                        status="confirmed",
                    )
                    .exclude(pk=self.pk if self.pk else None)
                    .select_for_update()
                )

                # Same time preference or full day conflicts
                if self.time_preference == "full_day":
                    # Full day conflicts with any other reservation
                    if conflicts.exists():
                        raise ValidationError(
                            f"Glider {self.glider} is reserved for the full day on {self.date}."
                        )
                else:
                    # Check for overlapping time preferences
                    if conflicts.filter(time_preference="full_day").exists():
                        raise ValidationError(
                            f"Glider {self.glider} is reserved for the full day on {self.date}."
                        )
                    if conflicts.filter(time_preference=self.time_preference).exists():
                        raise ValidationError(
                            f"Glider {self.glider} is already reserved for {self.get_time_preference_display()} on {self.date}."
                        )

    def cancel(self, reason=""):
        """Cancel this reservation."""
        self.status = "cancelled"
        self.cancelled_at = timezone.now()
        self.cancellation_reason = reason
        self.save()

    def mark_completed(self):
        """Mark this reservation as completed (flight happened)."""
        self.status = "completed"
        self.save()

    def mark_no_show(self):
        """Mark this reservation as no-show (member didn't show up)."""
        self.status = "no_show"
        self.save()
