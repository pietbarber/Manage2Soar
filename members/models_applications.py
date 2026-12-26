"""Membership applications and their approval into member accounts.

``MembershipApplication`` holds what an applicant submitted together with the
review state. It is kept apart from ``members.models`` and imports ``Member``
inside functions to avoid a circular import.

``approve_application`` runs in one transaction. It locks the application row,
reloads every field from it and then either creates a ``Member`` or, when the
application's SSA number already belongs to one, raises ``SSAMemberConflict``;
called again with ``confirm_existing_member`` it updates that existing member
instead. A member it creates is saved with the status from
``SiteConfiguration.new_member_status`` and with ``is_active`` false. If the
application is already approved and linked, the linked member is returned
unchanged. The method sets ``_member_link_was_new`` on the instance so that the
caller can tell whether this call made the link, which is what
``members.views_applications`` uses to decide on the account-setup e-mail. This
module sends no e-mail itself.

Refusals are mostly raised as ``ValueError`` with a message written for the
reviewer.
"""

import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.utils import timezone
from tinymce.models import HTMLField

from members.constants.locations import (
    COUNTRY_CHOICES,
    COUNTRY_CODE_TO_MEMBER,
    COUNTRY_NAME_TO_MEMBER,
    normalize_us_state,
)
from siteconfig.models import SiteConfiguration


class SSAMemberConflict(Exception):
    """
    Raised when an application's SSA member number already belongs to an
    existing Member record.

    Carries the conflicting ``member`` so callers can show the reviewer the
    existing record (name, ID, status) instead of surfacing a raw database
    uniqueness error. See issue #1061.
    """

    def __init__(self, member):
        self.member = member
        super().__init__(
            f"SSA member number already belongs to {member} "
            f"(#{member.pk}, {member.membership_status})."
        )


def resolve_new_member_status():
    """Return the club's configured initial membership status for new members.

    Reads ``SiteConfiguration.new_member_status`` (wired up for #1061). The
    setting is REQUIRED: when blank, this fails closed with an actionable
    error instead of guessing. Inferring the initial status from the first
    active status in display order would silently enroll every new member
    under whatever happens to sort first (e.g. "Charter Member"), which is
    not a safe default (#1061 review).
    """
    config = SiteConfiguration.objects.first()
    configured = (
        (getattr(config, "new_member_status", "") or "").strip() if config else ""
    )
    if configured:
        return configured
    raise ValueError(
        "No new-member status is configured. Set "
        "SiteConfiguration.new_member_status before approving applications; "
        "approvals fail closed rather than guessing an initial status."
    )


def validate_new_member_status():
    """Return the resolved new-member status after validating it is ACTIVE.

    Raises ValueError when the resolved status is not one of this club's
    active membership statuses, so a stale or inactive setting fails loudly
    at approval time instead of handing an applicant an unknown status — or
    an account Member.save() would immediately deactivate.
    """
    from siteconfig.models import MembershipStatus

    status = resolve_new_member_status()
    status_rows = list(MembershipStatus.objects.values_list("name", "is_active"))
    active = {name for name, is_active in status_rows if is_active}
    if not status_rows:
        # Only a COMPLETELY EMPTY table falls back to the built-in defaults
        # (legacy databases with no MembershipStatus rows yet). An empty
        # successful query over a populated table must fail closed: if every
        # status was deactivated, nothing is safely assignable (#1061 review).
        from members.constants.membership import DEFAULT_ACTIVE_STATUSES

        active = set(DEFAULT_ACTIVE_STATUSES)
    if status not in active:
        raise ValueError(
            f"New-member status {status!r} is not an ACTIVE membership status "
            "for this club. Set SiteConfiguration.new_member_status to one of "
            "this club's active statuses before approving membership "
            "applications."
        )
    return status


def find_member_by_ssa_number(number):
    """
    Return the Member whose SSA_member_number matches ``number``, or None.

    The search deliberately includes inactive and historical members: an
    applicant may already appear in flight records under the same SSA number.
    Returns None for blank input.

    The comparison mirrors the ``member_unique_nonblank_ssa_member_number_ci``
    database constraint: trim Unicode whitespace and lowercase both sides, so
    a stored ``" 1061 "`` matches an application's ``"1061"`` (#1061 review).
    """
    # Local import to avoid circular imports at module level.
    from members.models import Member

    return Member.find_by_normalized_ssa(number)


class MembershipApplication(models.Model):
    """
    Model for membership applications from non-members who want to join the club.
    This is separate from the Member model since applicants are not yet members.
    """

    # Status choices for the application
    STATUS_CHOICES = [
        ("pending", "Pending Review"),
        ("under_review", "Under Review"),
        ("additional_info_needed", "Additional Information Needed"),
        ("approved", "Approved"),
        ("waitlisted", "On Waiting List"),
        ("rejected", "Rejected"),
        ("withdrawn", "Withdrawn"),
    ]

    # Unique identifier
    application_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        help_text="Unique identifier for this application",
    )

    # Basic application metadata
    status = models.CharField(
        max_length=25,
        choices=STATUS_CHOICES,
        default="pending",
        help_text="Current status of the application",
    )
    submitted_at = models.DateTimeField(
        default=timezone.now, help_text="When the application was originally submitted"
    )
    last_updated = models.DateTimeField(
        auto_now=True, help_text="When the application was last modified"
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_applications",
        help_text="Member manager who reviewed this application",
    )
    reviewed_at = models.DateTimeField(
        null=True, blank=True, help_text="When the application was reviewed"
    )

    # Personal Information (from PDF form section 1)
    first_name = models.CharField(max_length=150, help_text="First name")
    middle_initial = models.CharField(
        max_length=2, blank=True, help_text="Middle initial"
    )
    last_name = models.CharField(max_length=150, help_text="Last name")
    name_suffix = models.CharField(
        max_length=10,
        blank=True,
        choices=[
            ("", "—"),
            ("Jr.", "Jr."),
            ("Sr.", "Sr."),
            ("II", "II"),
            ("III", "III"),
            ("IV", "IV"),
            ("V", "V"),
        ],
        help_text="Name suffix",
    )

    # Contact information
    email = models.EmailField(help_text="Email address")
    phone = models.CharField(
        max_length=20,
        validators=[
            RegexValidator(
                regex=r"^\+?[\d\s\-\(\)\.]+$", message="Enter a valid phone number"
            )
        ],
        help_text="Phone number",
    )
    mobile_phone = models.CharField(
        max_length=20,
        blank=True,
        validators=[
            RegexValidator(
                regex=r"^\+?[\d\s\-\(\)\.]+$", message="Enter a valid phone number"
            )
        ],
        help_text="Mobile phone number (optional)",
    )

    # Address information
    address_line1 = models.CharField(max_length=200, help_text="Street address")
    address_line2 = models.CharField(
        max_length=200, blank=True, help_text="Apartment, suite, etc. (optional)"
    )
    city = models.CharField(max_length=100, help_text="City")
    state = models.CharField(max_length=100, help_text="State/Province")
    zip_code = models.CharField(max_length=20, help_text="ZIP/Postal code")
    country = models.CharField(max_length=100, default="USA", help_text="Country")

    # Emergency contact
    emergency_contact_name = models.CharField(
        max_length=200, blank=True, help_text="Emergency contact full name (optional)"
    )
    emergency_contact_relationship = models.CharField(
        max_length=100, blank=True, help_text="Relationship to applicant (optional)"
    )
    emergency_contact_phone = models.CharField(
        max_length=20,
        validators=[
            RegexValidator(
                regex=r"^\+?[\d\s\-\(\)\.]+$", message="Enter a valid phone number"
            )
        ],
        blank=True,
        help_text="Emergency contact phone number (optional)",
    )

    # Aviation Experience (from PDF form section 2)
    pilot_certificate_number = models.CharField(
        max_length=32,
        blank=True,
        help_text="FAA pilot certificate number (if applicable)",
    )

    # Pilot ratings
    has_private_pilot = models.BooleanField(
        default=False, help_text="Private Pilot Certificate"
    )
    has_instrument_rating = models.BooleanField(
        default=False, help_text="Instrument Rating"
    )
    has_commercial_pilot = models.BooleanField(
        default=False, help_text="Commercial Pilot Certificate"
    )
    has_cfi = models.BooleanField(
        default=False, help_text="Certified Flight Instructor"
    )
    has_cfii = models.BooleanField(
        default=False, help_text="Certified Flight Instructor - Instrument"
    )

    # Glider-specific ratings
    GLIDER_RATING_CHOICES = [
        ("none", "None"),
        ("student", "Student"),
        ("sport", "Sport Pilot"),
        ("transition", "Transition"),
        ("private", "Private Glider"),
        ("commercial", "Commercial Glider"),
        ("foreign", "Foreign Pilot"),
    ]
    glider_rating = models.CharField(
        max_length=15,
        choices=GLIDER_RATING_CHOICES,
        default="none",
        help_text="Current glider rating",
    )

    # Flight experience
    total_flight_hours = models.PositiveIntegerField(
        default=0, help_text="Total flight hours (all aircraft)"
    )
    glider_flight_hours = models.PositiveIntegerField(
        default=0, help_text="Total glider flight hours"
    )
    recent_flight_hours = models.PositiveIntegerField(
        default=0, help_text="Flight hours in the last 24 months"
    )

    # SSA Information
    ssa_member_number = models.CharField(
        max_length=20,
        blank=True,
        help_text="Soaring Society of America member number (if applicable)",
    )

    # Insurance/Club History (from PDF form section 3)
    previous_club_memberships = models.TextField(
        blank=True, help_text="List any previous soaring club memberships"
    )

    # Previous membership at THIS club
    previous_member_at_this_club = models.BooleanField(
        default=False, help_text="Have you ever been a member of this club before?"
    )
    previous_membership_details = models.TextField(
        blank=True,
        help_text="If yes, please provide details (approximate years, membership status when you left, etc.)",
    )

    insurance_rejection_history = models.BooleanField(
        default=False, help_text="Have you ever been rejected for aviation insurance?"
    )
    insurance_rejection_details = models.TextField(
        blank=True, help_text="If yes, please explain the circumstances"
    )

    club_rejection_history = models.BooleanField(
        default=False, help_text="Have you ever been rejected for club membership?"
    )
    club_rejection_details = models.TextField(
        blank=True, help_text="If yes, please explain the circumstances"
    )

    aviation_incidents = models.BooleanField(
        default=False,
        help_text="Have you been involved in any aviation incidents or accidents?",
    )
    aviation_incident_details = models.TextField(
        blank=True, help_text="If yes, please provide details"
    )

    # Goals and Interests
    soaring_goals = models.TextField(
        help_text="What are your goals with soaring? What interests you about our club?"
    )

    availability = models.TextField(
        blank=True,
        help_text="When are you typically available for club activities? (days, times, seasons)",
    )

    # References
    reference1_name = models.CharField(
        max_length=200, blank=True, help_text="Reference #1 name"
    )
    reference1_phone = models.CharField(
        max_length=20, blank=True, help_text="Reference #1 phone"
    )
    reference1_relationship = models.CharField(
        max_length=100, blank=True, help_text="Relationship to reference #1"
    )

    reference2_name = models.CharField(
        max_length=200, blank=True, help_text="Reference #2 name"
    )
    reference2_phone = models.CharField(
        max_length=20, blank=True, help_text="Reference #2 phone"
    )
    reference2_relationship = models.CharField(
        max_length=100, blank=True, help_text="Relationship to reference #2"
    )

    # Agreement/Terms (from PDF form section 4)
    agrees_to_terms = models.BooleanField(
        default=False, help_text="Applicant agrees to club terms and conditions"
    )
    agrees_to_safety_rules = models.BooleanField(
        default=False, help_text="Applicant agrees to follow all club safety rules"
    )
    agrees_to_financial_obligations = models.BooleanField(
        default=False, help_text="Applicant agrees to meet financial obligations"
    )

    # Additional notes from applicant
    additional_comments = models.TextField(
        blank=True,
        help_text="Any additional comments or information from the applicant",
    )

    # Administrative notes (for membership managers)
    admin_notes = HTMLField(
        blank=True,
        help_text="Private notes for membership managers (not visible to applicant)",
    )

    # Waitlist management
    waitlist_position = models.PositiveIntegerField(
        null=True, blank=True, help_text="Position on the waiting list (if applicable)"
    )

    # When approved, link to the member account (created by the approval, or
    # an existing member record reused after an SSA-number match, #1061).
    # A ForeignKey rather than OneToOneField so a member reused here may
    # already be linked from an earlier approved application.
    member_account = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="membership_applications",
        help_text="Member account linked when the application was approved",
    )

    class Meta:
        verbose_name = "Membership Application"
        verbose_name_plural = "Membership Applications"
        ordering = ["-submitted_at"]
        permissions = [
            (
                "view_membership_applications",
                "Can view membership applications",
            ),
        ]
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["submitted_at"]),
            models.Index(fields=["email"]),
            models.Index(fields=["last_name", "first_name"]),
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name} - {self.get_status_display()}"

    @property
    def full_name(self):
        """Return the full name of the applicant."""
        parts = [self.first_name]
        if self.middle_initial:
            parts.append(f"{self.middle_initial}.")
        parts.append(self.last_name)
        if self.name_suffix:
            parts.append(self.name_suffix)
        return " ".join(parts)

    @property
    def full_address(self):
        """Return the full formatted address."""
        parts = [self.address_line1]
        if self.address_line2:
            parts.append(self.address_line2)
        parts.append(f"{self.city}, {self.state} {self.zip_code}")
        if self.country != "USA":
            parts.append(self.country)
        return "\n".join(parts)

    @property
    def country_label(self):
        """Human-readable country name for the stored 3-letter code.

        ``country`` is a plain CharField with no model choices, so there is no
        ``get_country_display``. Falls back to the stored value for legacy or
        free-form entries. See issue #1227.
        """
        return dict(COUNTRY_CHOICES).get(self.country, self.country)

    @property
    def is_pilot(self):
        """Check if the applicant holds any pilot certificates."""
        return (
            self.has_private_pilot
            or self.has_commercial_pilot
            or self.has_cfi
            or (self.glider_rating and self.glider_rating != "none")
        )

    @property
    def has_soaring_experience(self):
        """Check if the applicant has any soaring/glider flight experience."""
        return (self.glider_flight_hours or 0) > 0

    def clean_fields(self, exclude=None):
        """Require complete emergency-contact data when all fields are validated."""
        super().clean_fields(exclude=exclude)

        emergency_contact_field_names = (
            "emergency_contact_name",
            "emergency_contact_relationship",
            "emergency_contact_phone",
        )
        if set(emergency_contact_field_names).intersection(exclude or ()):
            return

        emergency_contact_fields = tuple(
            getattr(self, field) for field in emergency_contact_field_names
        )
        if any(emergency_contact_fields) and not all(emergency_contact_fields):
            raise ValidationError(
                {
                    field: (
                        "Provide the emergency contact's name, relationship, and phone "
                        "number, or leave all three blank."
                    )
                    for field, value in zip(
                        emergency_contact_field_names,
                        emergency_contact_fields,
                    )
                    if not value
                }
            )

    def can_be_approved(self):
        """Check if the application has all required information for approval."""
        required_fields = [
            self.first_name,
            self.last_name,
            self.email,
            self.phone,
            self.address_line1,
            self.city,
        ]
        if self.country in ("USA", "US"):
            required_fields.extend((self.state, self.zip_code))

        # All required fields must be filled
        if not all(required_fields):
            return False

        # Must agree to terms
        if not (
            self.agrees_to_terms
            and self.agrees_to_safety_rules
            and self.agrees_to_financial_obligations
        ):
            return False

        emergency_contact_data = (
            self.emergency_contact_name
            or self.emergency_contact_relationship
            or self.emergency_contact_phone
        )
        if emergency_contact_data and not all(
            (
                self.emergency_contact_name,
                self.emergency_contact_relationship,
                self.emergency_contact_phone,
            )
        ):
            return False

        return True

    def _map_application_country(self):
        """
        Map the application's country to the Member.country value.

        Returns ``(address_lines, member_country)`` where ``address_lines``
        are the street lines (plus any unmapped country value, kept rather
        than dropped) and ``member_country`` is the two-character code or None.
        """
        address_lines = [
            line for line in (self.address_line1, self.address_line2) if line
        ]
        country = (self.country or "").strip()
        country_key = country.upper()
        member_country = COUNTRY_CODE_TO_MEMBER.get(
            country_key
        ) or COUNTRY_NAME_TO_MEMBER.get(country_key)
        if country and not member_country:
            # Keep legacy or custom country values that cannot fit into the
            # two-character Member.country field instead of dropping them.
            address_lines.append(country)
        return address_lines, member_country

    def _apply_application_fields(self, member, *, skip_blanks=False):
        """
        Copy contact and aviation information from the application onto a member.

        With ``skip_blanks=True`` (the reuse path), blank application values
        never erase existing member data. With ``skip_blanks=False`` (the
        create path) the member is new, so values are applied unconditionally.
        """

        def apply(field, value):
            if skip_blanks and not (value or "").strip():
                return
            setattr(member, field, value)

        apply("first_name", self.first_name)
        apply("last_name", self.last_name)
        apply("middle_initial", self.middle_initial)
        apply("name_suffix", self.name_suffix)
        apply("phone", self.phone)
        apply("mobile_phone", self.mobile_phone)

        # Member.address holds the street lines; city, state, ZIP and
        # recognized countries have their own fields.
        address_lines, member_country = self._map_application_country()
        app_street = (self.address_line1 or "").strip()
        if skip_blanks and not (self.address_line2 or "").strip() and app_street:
            # The member may already have continuation lines (unit/suite,
            # building, free text) the application does not repeat;
            # _map_application_country() drops blank lines, so re-insert the
            # member's continuation lines instead of silently erasing them
            # (#1061 review). ONLY when the application's street line still
            # matches the member's first address line: with a NEW street, the
            # member's old unit belongs to the old address and must not be
            # appended to it (#1061 review).
            existing_lines = (member.address or "").split("\n")
            if (
                existing_lines
                and existing_lines[0].strip().casefold() == app_street.casefold()
            ):
                continuation = []
                for line in existing_lines[1:]:
                    line = line.strip()
                    if line and line not in address_lines and line not in continuation:
                        continuation.append(line)
                if continuation:
                    # An unmapped country value was appended last by
                    # _map_application_country(); keep it the last line.
                    unmapped_country_last = (
                        bool((self.country or "").strip()) and member_country is None
                    )
                    insert_at = (
                        len(address_lines) - 1
                        if unmapped_country_last
                        else len(address_lines)
                    )
                    address_lines[insert_at:insert_at] = continuation
        apply("address", "\n".join(address_lines))
        apply("city", self.city)
        # state_code only accepts US state codes. Recognised spelled-out names
        # ("Maryland") normalize to their code too; anything else (a province,
        # an unknown value, any non-US region) goes in state_freeform.
        state = (self.state or "").strip()
        if not (skip_blanks and not state):
            state_code = (
                normalize_us_state(state) if self.country in ("USA", "US") else None
            )
            if state_code:
                member.state_code = state_code
                member.state_freeform = ""
            else:
                member.state_code = ""
                member.state_freeform = state
        apply("zip_code", self.zip_code)
        if member_country:
            member.country = member_country
        elif not skip_blanks or (self.country or "").strip():
            # The application explicitly names a country that does not map to
            # a Member country code (e.g. free text or the form's "Other");
            # the raw value was appended to the address lines above, so
            # keeping the old member.country code would leave the country
            # field contradicting the address. Clear it rather than silently
            # retaining a stale or wrong country (#1061 review).
            member.country = ""

        # Aviation information. On the reuse path (skip_blanks) credentials
        # the member already holds are never overwritten: the comparison
        # panel does not show them, so approving as the existing member
        # must not silently clobber e.g. a commercial rating with the
        # application's "student" — fill only what the member lacks
        # (#1061 review).
        certificate = (self.pilot_certificate_number or "").strip()
        if certificate and (
            not skip_blanks
            or not (getattr(member, "pilot_certificate_number", "") or "").strip()
        ):
            member.pilot_certificate_number = self.pilot_certificate_number
        if not skip_blanks:
            member.glider_rating = self.glider_rating
        else:
            # "none" is the sentinel for "no rating held", not a credential
            # to preserve: treat it like a blank so the application's actual
            # rating is applied on reuse (#1061 review).
            member_rating = (getattr(member, "glider_rating", "") or "").strip()
            if (
                self.glider_rating
                and self.glider_rating != "none"
                and (not member_rating or member_rating == "none")
            ):
                member.glider_rating = self.glider_rating

    def _sync_emergency_contact(self, member, *, skip_blanks=False):
        """
        Update or create the member's emergency contact from the application.

        Does nothing when the application has no emergency contact name. An
        existing contact row is updated only when its name identifies the
        same person (whitespace/case-insensitive); when the application names
        a different person a separate contact row is created, so the oldest
        contact is never overwritten with another person's details (#1061
        review). Blank application fields never erase existing contact data
        on the reuse path (skip_blanks).
        """
        from members.models import EmergencyContact

        if not self.emergency_contact_name:
            return

        values = {
            "name": self.emergency_contact_name,
            "relationship": self.emergency_contact_relationship,
            "mobile_phone": self.emergency_contact_phone,
        }
        wanted_name = (self.emergency_contact_name or "").strip().casefold()
        existing = None
        for contact in member.emergency_contacts.order_by("id"):
            if (contact.name or "").strip().casefold() == wanted_name:
                existing = contact
                break
        if existing:
            for field, value in values.items():
                if skip_blanks and not (value or "").strip():
                    continue
                setattr(existing, field, value)
            existing.save(
                update_fields=[
                    "name",
                    "relationship",
                    "mobile_phone",
                    "updated_at",
                ]
            )
        else:
            EmergencyContact.objects.create(member=member, **values)

    def _record_approval(self, member, reviewed_by):
        """Link the application to the approved member and stamp the review."""
        # Preserve the original review stamp when an already-approved
        # application is re-linked without reviewer context (e.g. the #1061
        # reconcile command moving it to the survivor member record).
        preserve_audit = self.status == "approved" and reviewed_by is None
        self.status = "approved"
        self.member_account = member
        if not preserve_audit:
            self.reviewed_by = reviewed_by
            self.reviewed_at = timezone.now()
        # ssa_member_number is persisted too: the review form lets a coordinator
        # correct it, and the member record was created/linked using whatever
        # value the application carried at approval time.
        self.save(
            update_fields=[
                "status",
                "member_account",
                "reviewed_by",
                "reviewed_at",
                "ssa_member_number",
            ]
        )

    def _apply_reviewed_email(self, member, reviewed_by=None):
        """
        Adopt the application's reviewed email on the reuse path (#1061 review).

        The member record keeps its historical address so logins and the
        account-setup email keep working, unless the application names a
        different address that no other account holds. When the application's
        email is held by another member (typically the duplicate awaiting
        reconciliation), the stored address is kept and
        ``self._member_email_conflict`` is set so callers can surface the
        mismatch instead of emailing the historical address silently.

        A protected identity (any club-role flag, staff, webmaster, groups or
        explicit permissions) likewise keeps its historical email unless a
        superuser requested the approval: adopting the application's address
        would route the account-setup and password-reset links to the mailbox
        the applicant controls — an account-takeover path past the
        identity-edit policy in members.services.member_administration
        (#1061 review). In that case the stored address is kept and
        ``self._member_email_protected_hold`` is set so callers can surface
        the mismatch.
        """
        from members.email_identity import email_matches, normalize_email
        from members.models import Member

        self._member_email_conflict = False
        self._member_email_protected_hold = False
        application_email = normalize_email(self.email)
        if not application_email:
            return
        if application_email.casefold() == (member.email or "").casefold():
            return
        if (
            email_matches(Member.objects.all(), application_email)
            .exclude(pk=member.pk)
            .exists()
        ):
            self._member_email_conflict = True
            return
        # Identity-edit policy, enforced under the member row lock (#1061
        # review): an ordinary approver must not adopt the application's
        # email onto a protected identity. Fail closed when no reviewer is
        # recorded (the reconcile command), mirroring the authority guard in
        # _approve_into_existing_member().
        from members.services.member_administration import protected_identity

        if protected_identity(member) and not (
            reviewed_by is not None and reviewed_by.is_superuser
        ):
            self._member_email_protected_hold = True
            return
        # Member.save() re-validates availability as a final race guard.
        member.email = application_email

    def _approve_into_existing_member(
        self, member, reviewed_by, confirmed_member_id=None
    ):
        """
        Approve the application by reusing an existing member record (#1061).

        Preserves the member's ID, credentials, role flags and all related
        records (flight history etc.). Applies the application's reviewed
        contact information without erasing existing data on blank fields,
        adopts the reviewed email when it is not held by another account,
        and either retains an already-active member's status or reactivates
        the account with the configured new-member status.

        ``confirmed_member_id`` is the pk of the record the reviewer saw and
        confirmed on the conflict screen (the review view passes it); the
        member row lock re-verifies it below.
        """
        # Local imports to avoid circular imports at module level.
        from members.models import Member
        from members.utils.membership import get_active_membership_statuses

        with transaction.atomic():
            # Serialize concurrent approvals of the same application and lock
            # the member row for the duration of the update.
            locked_application = MembershipApplication.objects.select_for_update().get(
                pk=self.pk
            )
            if locked_application.status == "approved" and (
                locked_application.member_account_id
            ):
                return locked_application.member_account
            if locked_application.status in ("rejected", "withdrawn"):
                # Defense in depth: the view gates this action on the
                # persisted status, but a closed application must never be
                # flipped to approved by the reuse path, even if a caller
                # passes a stale in-memory status. Withdrawal serializes on
                # this same row lock, so a withdrawn application cannot race
                # an approval into an existing member (#1061 review).
                raise ValueError(
                    f"Application has been {locked_application.status}; it "
                    "cannot be approved into an existing member."
                )

            member = Member.objects.select_for_update().get(pk=member.pk)

            # The conflict lookup that routed us here (and the review view's
            # pre-check) both ran BEFORE this lock. Re-run the normalized SSA
            # lookup under the member row lock and require it to still resolve
            # to the member being edited — and, when the reviewer confirmed a
            # specific record, to that exact record. A concurrent change to
            # either member's SSA number must not let a stale confirmation
            # authorize editing a record the reviewer never saw (#1061
            # review). Applications with a blank SSA number (reconciled by
            # name at an operator's direction) skip the lookup re-check.
            ssa = (self.ssa_member_number or "").strip()
            if ssa:
                current = find_member_by_ssa_number(ssa)
                if current is None or current.pk != member.pk:
                    raise ValueError(
                        "The member matching this application's SSA member "
                        "number changed while the approval was in progress. "
                        "Review the conflict again before approving."
                    )
            if confirmed_member_id is not None and str(confirmed_member_id) != str(
                member.pk
            ):
                raise ValueError(
                    "The member you confirmed no longer matches the record "
                    "this approval would edit. Review the conflict again "
                    "before approving."
                )

            # An account with authority beyond the managed club roles must
            # not be modified by an ordinary approval: the reuse path edits
            # contact details, status and account state on it. Fail closed
            # (including for the reconcile command, which passes no
            # reviewer) unless a superuser requested the approval
            # (#1061 review).
            from members.services.member_administration import has_protected_authority

            if has_protected_authority(member) and not (
                reviewed_by is not None and reviewed_by.is_superuser
            ):
                raise ValueError(
                    f"Member #{member.pk} holds elevated privileges "
                    "(superuser, webmaster, staff, unusual groups or "
                    "explicit permissions). Approving as that member would "
                    "modify a protected account; a superuser must review "
                    "and apply these changes."
                )

            self._apply_application_fields(member, skip_blanks=True)
            self._sync_emergency_contact(member, skip_blanks=True)
            self._apply_reviewed_email(member, reviewed_by)

            active_statuses = get_active_membership_statuses()
            if member.is_active and member.membership_status in active_statuses:
                # Already an active member under an active status: retain it
                # rather than silently downgrading (e.g. Full Member ->
                # Probationary), which could revoke status-owned roles via
                # Member.save() (#1061 review).
                pass
            elif member.membership_status in active_statuses:
                # Active status but is_active=False is an explicitly
                # deactivated account — Member.save()'s policy keeps the
                # deactivation ("an active membership cannot override an
                # explicit account deactivation"). Approval must not silently
                # reactivate it; re-enabling is a separate administrative
                # decision (#1061 review).
                raise ValueError(
                    f"Member #{member.pk} has an active membership status "
                    "but their account is disabled. Approving this "
                    "application will not reactivate a disabled account; "
                    "review the account's status separately."
                )
            else:
                # Otherwise set the club's configured new-member status and
                # reactivate. Member.save() then reconciles is_active with
                # the active-status policy.
                new_status = validate_new_member_status()
                # Implicitly assigning the configured status must never also
                # grant its mapped roles: validate_new_member() refuses a
                # status that carries enabled role mappings, mirroring the
                # create path and the create-member policy in the
                # member-admin UI.  The check is deliberately reviewer-
                # independent (application reviewers may not hold member-
                # administration rights at all), so it must not run through
                # validate_changes()' restricted-fields gate (#1061 review).
                member.membership_status = new_status
                from members.services.member_administration import validate_new_member

                validate_new_member(member)
                member.is_active = True
            member.save()

            self._record_approval(member, reviewed_by)
            self._member_link_was_new = True

        return member

    def approve_application(
        self,
        reviewed_by=None,
        *,
        confirm_existing_member=False,
        confirmed_member_id=None,
    ):
        """
        Approve the application and create (or reuse) a member account.
        Returns the Member instance linked to the application.

        The whole operation runs in a single transaction: the application row
        is locked and its persisted state re-checked before either branch, and
        the member account, member save and approval record all commit or roll
        back together — an approval that hits the SSA-race backstop below
        leaves no half-created member behind (#1061 review).

        Raises SSAMemberConflict when the application's SSA member number
        already belongs to an existing member and ``confirm_existing_member``
        is not set; the caller must then show the reviewer the existing record
        and retry with confirmation once they have verified it is the same
        person.

        ``confirmed_member_id`` (the pk the reviewer saw on the conflict
        screen) is re-verified against the normalized SSA lookup under the
        member row lock before the reuse path edits anything (#1061 review).
        """
        if not self.can_be_approved():
            raise ValueError(
                "Application cannot be approved - missing required information"
            )

        # Whether THIS call itself created or linked the member account. The
        # review view uses this (instead of an unlocked status pre-read) to
        # avoid sending a duplicate account-setup email when a concurrent or
        # stale submission finds the row already linked under the lock.
        self._member_link_was_new = False
        self._member_email_conflict = False
        self._member_email_protected_hold = False

        # Local imports to avoid circular imports at module level (this module is
        # part of the members app, so top-level imports of Member/utils would be
        # circular).
        from django.db import IntegrityError

        from members.models import Member
        from members.utils.username import MAX_USERNAME_RETRIES, generate_username

        with transaction.atomic():
            # Lock the application row, adopt its persisted state in full, and
            # re-check it before EITHER branch. A stale POST (e.g. an in-memory
            # status of "pending" with a blank or unmatched SSA number) must
            # not create a second member or replace an existing approved
            # linkage. EVERY persisted field is copied off the locked row
            # because everything downstream reads from ``self``: the SSA
            # lookup, the email pre-checks, ``_apply_application_fields()``
            # and the emergency-contact sync. Refreshing only status and the
            # member link would let a concurrent edit committed after this
            # instance was loaded (another reviewer correcting a phone number
            # or address while this review page was open) be overwritten on
            # the member record with stale values. No explicitly submitted
            # correction needs separate handling on the approval path: the
            # review view rejects an approval whose posted SSA number differs
            # from the stored one, and approval itself persists only the
            # review stamp and the SSA number (#1061 review).
            locked_application = (
                MembershipApplication.objects.select_for_update()
                .filter(pk=self.pk)
                .first()
            )
            if locked_application is None:
                raise ValueError("Membership application no longer exists.")
            # Same attname-by-attname copy ``refresh_from_db()`` performs,
            # from the row we already hold locked. Relation caches are
            # carried over (or dropped) exactly as refresh_from_db() does so
            # a cached related object from before the lock cannot survive.
            for field in locked_application._meta.concrete_fields:
                setattr(self, field.attname, getattr(locked_application, field.attname))
                if field.is_relation:
                    if field.is_cached(locked_application):
                        field.set_cached_value(
                            self, field.get_cached_value(locked_application)
                        )
                    elif field.is_cached(self):
                        field.delete_cached_value(self)

            if (
                locked_application.status == "approved"
                and locked_application.member_account_id
            ):
                # Already approved and linked under the lock: return the
                # linked member without touching anything. Callers gate setup
                # emails on ``self._member_link_was_new``.
                return locked_application.member_account
            if locked_application.status in ("rejected", "withdrawn"):
                # Defense in depth, mirroring the reuse path below: a closed
                # application must never be flipped to approved by the
                # create-member path either. Withdrawal serializes on this
                # same row lock, so a stale review page cannot resurrect a
                # withdrawn/rejected application (#1061 review).
                raise ValueError(
                    f"Application has been {locked_application.status}; it "
                    "cannot be approved."
                )

            # Re-validate against the refreshed state. The check above ran on
            # the pre-lock instance; a concurrent edit may have blanked a
            # required field (or withdrawn an emergency-contact detail) since
            # it was loaded. Validate the values we are about to apply, not
            # the ones the caller happened to hold (#1061 review). Placed
            # after the closed-status branches so an already-approved
            # application still returns its member idempotently.
            if not self.can_be_approved():
                raise ValueError(
                    "Application cannot be approved - missing required "
                    "information (the application was edited after this "
                    "review was loaded; reload and review it again)."
                )

            # Digits-only backstop for the persisted identifiers (#1227).
            # Validation lives at the form layer, but a legacy row can hold
            # an invalid identifier ("I don't know", "PPL: 12345") that no
            # form ever rejected, and a direct ``approve_application()`` call
            # bypasses views entirely. This runs after the lock and the
            # attname-by-attname re-adoption, so it validates the values
            # actually about to be transferred to the member record, on both
            # approve paths (new member and reuse).
            identifier_problem = None
            for field_name, label in (
                ("ssa_member_number", "SSA member number"),
                ("pilot_certificate_number", "FAA pilot certificate number"),
            ):
                value = (getattr(self, field_name) or "").strip()
                if value and not re.fullmatch(r"[0-9]+", value):
                    identifier_problem = f"the {label} ({value!r}) is not digits-only"
                    break
            if identifier_problem is None:
                # Mirror the application form's conditional requirement: an
                # applicant with any US pilot rating must supply an FAA
                # certificate number (foreign pilots are exempt).
                glider_rating = (self.glider_rating or "none").strip()
                has_any_rating = any(
                    [
                        self.has_private_pilot,
                        self.has_commercial_pilot,
                        self.has_cfi,
                        glider_rating not in ("none", ""),
                    ]
                )
                if (
                    has_any_rating
                    and glider_rating != "foreign"
                    and not (self.pilot_certificate_number or "").strip()
                ):
                    identifier_problem = (
                        "the applicant indicated US pilot ratings but no FAA "
                        "pilot certificate number is stored"
                    )
            if identifier_problem is not None:
                raise ValueError(
                    f"Application cannot be approved: {identifier_problem}. "
                    "Nothing was changed; correct it via Save Corrections on "
                    "the review page first."
                )

            # Check the SSA number against ALL existing members (including
            # inactive/historical records) BEFORE creating anything, so a
            # duplicate-member approval can never silently succeed or fail with a
            # raw database error (#1061).
            if self.ssa_member_number and self.ssa_member_number.strip():
                existing_member = find_member_by_ssa_number(self.ssa_member_number)
                if existing_member is not None:
                    if not confirm_existing_member:
                        raise SSAMemberConflict(existing_member)
                    return self._approve_into_existing_member(
                        existing_member, reviewed_by, confirmed_member_id
                    )
                elif confirmed_member_id is not None:
                    # The reviewer confirmed reusing a SPECIFIC member, but
                    # that match vanished between the confirmation screen and
                    # this lookup (deleted record, edited SSA number, or a
                    # stale/crafted POST). Falling through to CREATE would
                    # silently create the unreviewed duplicate account the
                    # confirmation was supposed to prevent: fail closed
                    # instead (#1061 review).
                    raise ValueError(
                        "Cannot approve: the member record you confirmed "
                        f"(#{confirmed_member_id}) no longer matches this "
                        "application's SSA number. No member was created or "
                        "changed; review the application again."
                    )

            # The SSA check above routes matching records to the reuse path.
            # When the application's email is held by ANOTHER member record
            # without a matching SSA number, creating a new account would fail
            # inside validate_email_available with a raw error the reviewer
            # cannot act on, leaving an unapprovable dead end (#1061 review).
            # Fail with an actionable message instead; the reviewer can then
            # correct the SSA number (enabling the reuse path) or ask the
            # applicant for a different email address.
            from members.email_identity import email_matches

            if email_matches(Member.objects, self.email).exists():
                raise ValueError(
                    "Cannot approve: the application's email address is "
                    "already registered to another member account, and no "
                    "existing member matches this SSA number. If this is the "
                    "same person, correct the SSA member number so it matches "
                    "their existing record and approve as that member; "
                    "otherwise ask the applicant to use a different email "
                    "address."
                )

            # Fail loudly before creating anything if the configured initial
            # status is not a real, ACTIVE membership status (#1061 review).
            # Only the CREATE path resolves it here: the reuse path above
            # retains an existing member's own status (or validates the
            # configured status when it must assign one), so a since-deactivated
            # configured status must not block approving into a still-valid
            # member record (#1061 review).
            new_member_status = validate_new_member_status()

            # Create the member account, retrying if a race condition produces a
            # username collision between generate_username()'s exists() check and
            # the actual INSERT.  Cap retries to avoid an infinite loop if the
            # IntegrityError is caused by a different unique constraint.
            member = None
            for _attempt in range(MAX_USERNAME_RETRIES):
                candidate_username = generate_username(self.first_name, self.last_name)
                try:
                    # Savepoint: on PostgreSQL an IntegrityError aborts the whole
                    # enclosing transaction, so any recovery query after it needs a
                    # rollback point to run inside it.
                    with transaction.atomic():
                        # Note: create_user never receives the SSA number (the
                        # field is nullable and defaults to NULL), so an SSA
                        # race cannot surface here — it surfaces at the
                        # member.save() below.
                        member = Member.objects.create_user(
                            username=candidate_username,
                            email=self.email,
                            first_name=self.first_name,
                            last_name=self.last_name,
                        )
                    break
                except IntegrityError:
                    # Only retry if this was a username race.  Any other
                    # constraint violation should propagate immediately.
                    if not Member.objects.filter(username=candidate_username).exists():
                        raise
                    if _attempt == MAX_USERNAME_RETRIES - 1:
                        raise  # username race, but exhausted retries

            if member is None:
                raise RuntimeError("Member account creation did not succeed.")

            # Set additional member fields from application
            self._apply_application_fields(member, skip_blanks=False)
            # Store None rather than "" so blank SSA numbers don't collide on the
            # unique constraint.
            member.SSA_member_number = self.ssa_member_number or None

            # Set initial membership status (configurable per club, resolved
            # and validated to be ACTIVE above). The reviewer must also be
            # allowed to grant it: validate_new_member() refuses to implicitly
            # assign a status that carries enabled role mappings, mirroring
            # the create-member policy in the member-admin UI (#1061 review).
            member.membership_status = new_member_status
            from members.services.member_administration import validate_new_member

            validate_new_member(member)

            # Member starts as inactive until they complete onboarding
            member.is_active = False
            try:
                # Savepoint: on PostgreSQL an IntegrityError aborts the whole
                # enclosing transaction, so the conflict-recovery query below
                # needs a rollback point to run inside it.
                with transaction.atomic():
                    member.save()
            except IntegrityError as exc:
                # Race backstop: if another approval committed a member with
                # this SSA number between the pre-check at the top of this
                # method and this save, surface the same actionable conflict
                # instead of the raw database error (#1061).  The savepoint
                # above rolls the failed member.save() back; raising out of
                # the enclosing transaction rolls the created account back
                # with it, so no partial member survives (#1061 review).
                # Case-insensitive: PostgreSQL names the constraint after the
                # column (SSA_member_number).
                if "ssa_member_number" in str(exc).lower():
                    conflicted = find_member_by_ssa_number(self.ssa_member_number)
                    if conflicted is not None:
                        raise SSAMemberConflict(conflicted) from exc
                raise

            self._sync_emergency_contact(member, skip_blanks=False)

            # Update application status
            self._record_approval(member, reviewed_by)
            self._member_link_was_new = True

        return member

    def reject_application(self, reviewed_by=None):
        """Reject the application."""
        self.status = "rejected"
        self.reviewed_by = reviewed_by
        self.reviewed_at = timezone.now()
        self.save(update_fields=["status", "reviewed_by", "reviewed_at"])

    def add_to_waitlist(self, reviewed_by=None):
        """Add the application to the waiting list.

        If already waitlisted, does not change position (prevents duplicate
        position bugs when clicking 'Add to Waitlist' on an already-waitlisted
        application).
        """
        # If already waitlisted, don't reassign position
        if self.status == "waitlisted" and self.waitlist_position:
            return

        # Find the next position on the waitlist
        max_position = MembershipApplication.objects.filter(
            status="waitlisted"
        ).aggregate(max_pos=models.Max("waitlist_position"))["max_pos"]

        self.waitlist_position = (max_position or 0) + 1
        self.status = "waitlisted"
        self.reviewed_by = reviewed_by
        self.reviewed_at = timezone.now()
        self.save(
            update_fields=["status", "waitlist_position", "reviewed_by", "reviewed_at"]
        )
