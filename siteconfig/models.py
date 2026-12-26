"""Models for club-wide configuration.

``SiteConfiguration`` is the single-row settings object read throughout
the project. The other models here are the configurable membership
statuses (``MembershipStatus``), the mapping from a status to the roles
it grants (``MembershipStatusRoleMapping``) with its append-only audit
trail (``MembershipStatusRoleMappingEvent``), per-status billing rules
(``MembershipBillingRule``, ``MembershipGliderRentalRule``), the
``ChargeableItem`` catalog, and the mail configuration (``MailingList``,
``EmailAlias``).

Things to know before changing it:

- ``Member.membership_status``, ``SiteConfiguration.new_member_status`` and
  ``SiteConfiguration.visiting_pilot_status`` store a status's display
  name, not a foreign key. Renaming a ``MembershipStatus`` through ``save``
  therefore rewrites those three columns and clears the cached copies of
  the configuration; a rename made with a queryset ``update`` does
  neither. ``MembershipStatus.delete`` refuses while members still have
  the status. Clearing ``new_member_status`` is done by the ``post_delete``
  receiver in ``siteconfig.signals``; ``visiting_pilot_status`` is left
  as it is when its status is deleted. ``key`` is the stable identifier
  and cannot be changed once saved.
- Saving a ``MembershipStatus`` with a changed name or ``is_active``, and
  saving or deleting a ``MembershipStatusRoleMapping``, schedules
  ``members.services.status_role_reconciliation.reconcile_status_members``
  with ``transaction.on_commit``. The mapping receivers also write a
  ``MembershipStatusRoleMappingEvent``, attributed to the actor set with
  ``siteconfig.audit.actor_scope`` if there is one.
- ``SiteConfiguration.save`` runs ``full_clean``, clears the cached copies
  of the configuration and can write or delete the favicon and PWA icon
  in default storage (see its docstring). ``MembershipStatus`` and
  ``MembershipStatusRoleMapping`` also call ``full_clean`` in ``save``;
  ``MailingList`` and ``EmailAlias`` do not override ``save``, so their
  ``clean`` rules run only where ``full_clean`` is called.
- This module connects ``pre_delete`` receivers on ``members.MemberTag``
  and ``members.RoleMetadata`` that raise ``ValidationError`` while a
  ``MailingList`` criterion still refers to the tag or role.
- A mailing list's audience is computed from its ``criteria`` each time
  ``get_subscribers`` is called; no subscriber rows are stored.
"""

import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.validators import MaxValueValidator, MinValueValidator, validate_email
from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils.crypto import get_random_string
from django.utils.text import slugify
from tinymce.models import HTMLField

from utils.favicon import generate_favicon_from_logo
from utils.upload_entropy import upload_site_logo

from .cache_contract import clear_site_configuration_caches

MEMBER_PROFILE_POLICY_FIELDS = (
    "email",
    "emergency_contacts",
    "profile_photo",
    "biography",
    "password",
    "contact_visibility",
)


def _schedule_status_role_reconciliation(status_id, using):
    """Reconcile affected members only after configuration commits."""
    if not status_id:
        return
    from members.services.status_role_reconciliation import reconcile_status_members

    transaction.on_commit(
        lambda: reconcile_status_members(status_id, using=using), using=using
    )


# Keep the stored shape compatible with older pods during rollout and rollback.
LEGACY_MEMBER_PROFILE_POLICY_DEFAULTS = {
    "username": "disabled",
    "phone": "request",
    "address": "request",
    "nickname": "request",
}


def default_member_profile_field_policies():
    return {
        **LEGACY_MEMBER_PROFILE_POLICY_DEFAULTS,
        "email": "disabled",
        "emergency_contacts": "direct",
        "profile_photo": "direct",
        "biography": "direct",
        "password": "direct",
        "contact_visibility": "direct",
    }


def validate_member_profile_field_policies(value):
    if not isinstance(value, dict) or set(value) != (
        set(MEMBER_PROFILE_POLICY_FIELDS) | set(LEGACY_MEMBER_PROFILE_POLICY_DEFAULTS)
    ):
        raise ValidationError(
            "Profile field policies must define exactly the supported fields."
        )

    for field, policy in value.items():
        allowed = {"disabled", "direct"}
        if field not in {"password", "profile_photo"}:
            allowed.add("request")
        if not isinstance(policy, str) or policy not in allowed:
            raise ValidationError(
                "Invalid policy for %(field)s: %(policy)s.",
                params={"field": field, "policy": policy},
            )


def get_member_profile_field_policy(field, site_config=None):
    if field not in MEMBER_PROFILE_POLICY_FIELDS:
        return "disabled"
    if site_config is None:
        site_config = SiteConfiguration.objects.first()
    if not site_config or not site_config.member_profile_self_service_enabled:
        return "disabled"
    policy = site_config.member_profile_field_policies.get(field, "disabled")
    return policy if policy in {"disabled", "direct"} else "disabled"


class MailingListCriterion(models.TextChoices):
    """Available criteria for mailing list membership."""

    # Active member status (the base criterion)
    ACTIVE_MEMBER = "active_member", "Active Member"

    # Club roles from Member model boolean fields
    INSTRUCTOR = "instructor", "Instructor"
    TOWPILOT = "towpilot", "Tow Pilot"
    DUTY_OFFICER = "duty_officer", "Duty Officer"
    ASSISTANT_DUTY_OFFICER = "assistant_duty_officer", "Assistant Duty Officer"

    # Board & management roles
    DIRECTOR = "director", "Director"
    SECRETARY = "secretary", "Secretary"
    TREASURER = "treasurer", "Treasurer"
    WEBMASTER = "webmaster", "Webmaster"
    MEMBER_MANAGER = "member_manager", "Member Manager"
    ROSTERMEISTER = "rostermeister", "Rostermeister"
    SAFETY_OFFICER = "safety_officer", "Safety Officer"

    # Special computed criteria
    PRIVATE_GLIDER_OWNER = "private_glider_owner", "Private Glider Owner"


class ReservationLimitPeriod(models.TextChoices):
    """Primary reservation-cap period for glider reservations."""

    YEARLY = "yearly", "Yearly"
    QUARTERLY = "quarterly", "Quarterly"


class BillingPricingMode(models.TextChoices):
    """Billing policy mode for membership rules."""

    DISCOUNT = "discount", "Discount Mode"
    MATRIX = "matrix", "Matrix Mode"


class BillingPeriodClosePolicy(models.TextChoices):
    MANUAL = "manual", "Manual Close"
    NTH_WEEKDAY = "nth_weekday", "Nth Weekday"
    DAYS_BEFORE_MONTH_END = "days_before_month_end", "Days Before Month End"


class Weekday(models.IntegerChoices):
    MONDAY = 0, "Monday"
    TUESDAY = 1, "Tuesday"
    WEDNESDAY = 2, "Wednesday"
    THURSDAY = 3, "Thursday"
    FRIDAY = 4, "Friday"
    SATURDAY = 5, "Saturday"
    SUNDAY = 6, "Sunday"


class MailingList(models.Model):
    """
    Configurable mailing list definitions for the club email system.

    Each mailing list has a name (e.g., "instructors", "board")
    and one or more criteria that determine who should be subscribed.
    Members matching ANY of the criteria are included (OR logic).
    """

    name = models.CharField(
        max_length=100,
        unique=True,
        help_text="Unique identifier for this list (e.g., 'instructors', 'board')",
    )
    description = models.TextField(
        blank=True,
        help_text="Description of this mailing list's purpose",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive lists are not included in API responses",
    )
    bypass_whitelist = models.BooleanField(
        default=False,
        help_text="Allow this list to receive mail from ANYONE, not just whitelisted "
        "senders (still requires SPF PASS). Use for service accounts like treasurer@ "
        "or webmaster@ that need to receive verification emails from external services.",
    )
    criteria = models.JSONField(
        default=list,
        help_text="List of criteria codes that determine membership (OR logic)",
    )
    sort_order = models.PositiveIntegerField(
        default=100,
        help_text="Sort order for display in admin (lower numbers first)",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Mailing List"
        verbose_name_plural = "Mailing Lists"
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        """Validate that criteria contains valid criterion codes."""
        if self.name:
            normalized_name = self.name.lower()
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9-])?", self.name) or (
                ".." in self.name or self.name.endswith(".")
            ):
                raise ValidationError(
                    {
                        "name": "Use a lowercase email local part (letters, digits, . _ -); + is reserved by Postfix."
                    }
                )
            if normalized_name.endswith("-bounces"):
                raise ValidationError(
                    {"name": "Bounce addresses are reserved for mailing lists."}
                )
            alias_name = (
                normalized_name[: -len("-bounces")]
                if normalized_name.endswith("-bounces")
                else normalized_name
            )
            if EmailAlias.objects.filter(name__iexact=alias_name).exists():
                raise ValidationError(
                    {"name": "This address is reserved by an email alias."}
                )
        # Reject empty criteria - a mailing list must have at least one criterion
        if not self.criteria:
            raise ValidationError("At least one criterion must be selected.")

        if not isinstance(self.criteria, list) or any(
            not isinstance(criterion, str) for criterion in self.criteria
        ):
            raise ValidationError("Criteria must be a list of strings.")

        valid_codes = {c[0] for c in MailingListCriterion.choices}
        persisted_criteria = self._persisted_criteria()
        role_keys = {
            role_key
            for criterion in self.criteria
            if (role_key := self._role_key_from_selector(criterion)) is not None
        }
        role_metadata = {
            role.key: role for role in self._role_metadata().filter(key__in=role_keys)
        }
        from members.models import MemberTag

        tag_keys = {
            tag_key
            for criterion in self.criteria
            if (tag_key := self._tag_key_from_selector(criterion)) is not None
        }
        tags = {tag.key: tag for tag in MemberTag.objects.filter(key__in=tag_keys)}
        invalid = []
        for criterion in self.criteria:
            if criterion in valid_codes:
                continue
            role_key = self._role_key_from_selector(criterion)
            role = role_metadata.get(role_key) if role_key is not None else None
            tag_key = self._tag_key_from_selector(criterion)
            tag = tags.get(tag_key) if tag_key is not None else None
            # Eligibility controls adding a role to an audience.  A selector
            # already stored on a list remains valid while it is retained,
            # including when the role is later marked ineligible or retired.
            if role_key is not None:
                invalid_selector = (
                    role is None and criterion not in persisted_criteria
                ) or (
                    role is not None
                    and not role.mailing_list_eligible
                    and criterion not in persisted_criteria
                )
            elif tag_key is not None:
                invalid_selector = (
                    tag is None and criterion not in persisted_criteria
                ) or (
                    tag is not None
                    and not tag.is_active
                    and criterion not in persisted_criteria
                )
            else:
                invalid_selector = True
            if invalid_selector:
                invalid.append(criterion)
        if invalid:
            raise ValidationError(f"Invalid criteria codes: {', '.join(invalid)}")

    def get_criteria_display(self):
        """Return human-readable list of criteria."""
        criterion_map = dict(MailingListCriterion.choices)
        role_keys = {
            criterion: key
            for criterion in self.criteria
            if (key := self._role_key_from_selector(criterion)) is not None
        }
        role_metadata = {
            role.key: role
            for role in self._role_metadata().filter(key__in=role_keys.values())
        }
        from members.models import MemberTag
        from members.role_definitions import mailing_list_role_label

        tag_keys = {
            criterion: key
            for criterion in self.criteria
            if (key := self._tag_key_from_selector(criterion)) is not None
        }
        tags = {
            tag.key: tag for tag in MemberTag.objects.filter(key__in=tag_keys.values())
        }
        return [
            (
                mailing_list_role_label(role_metadata[role_keys[c]])
                if c in role_keys and role_keys[c] in role_metadata
                else (
                    self._role_display(role_keys[c], None)
                    if c in role_keys
                    else (
                        self._tag_display(tag_keys[c], tags.get(tag_keys[c]))
                        if c in tag_keys
                        else criterion_map.get(c, c)
                    )
                )
            )
            for c in self.criteria
        ]

    @staticmethod
    def _role_key_from_selector(criterion):
        """Return a safely parsed role key, or None for non-role criteria."""
        if not isinstance(criterion, str) or not criterion.startswith("role:"):
            return None
        key = criterion[5:]
        if (
            not key
            or len(key) > 100
            or ":" in key
            or any(character.isspace() or ord(character) < 32 for character in key)
        ):
            return None
        return key

    @staticmethod
    def _tag_key_from_selector(criterion):
        """Return a safely parsed tag key, or None for non-tag criteria."""
        if not isinstance(criterion, str) or not criterion.startswith("tag:"):
            return None
        key = criterion[4:]
        if (
            not key
            or len(key) > 100
            or ":" in key
            or any(character.isspace() or ord(character) < 32 for character in key)
        ):
            return None
        return key

    @staticmethod
    def _role_metadata():
        from members.models import RoleMetadata

        return RoleMetadata.objects.all()

    def _persisted_criteria(self):
        if not self.pk:
            return set()
        return set(
            type(self)
            .objects.filter(pk=self.pk)
            .values_list("criteria", flat=True)
            .first()
            or []
        )

    @staticmethod
    def _role_display(role_key, role=None):
        if role is None:
            return f"⚠️ role:{role_key} (stale role; metadata unavailable)"
        if not role.mailing_list_eligible:
            return f"⚠️ {role.display_name} (stale/ineligible role)"
        return role.display_name

    @staticmethod
    def _tag_display(tag_key, tag=None):
        if tag is None:
            return f"⚠️ tag:{tag_key} (stale tag; metadata unavailable)"
        if not tag.is_active:
            return f"⚠️ {tag.display_label} (stale/inactive tag)"
        return tag.display_label

    def get_subscribers(self):
        """
        Return queryset of Member objects matching this list's criteria.
        Uses OR logic - members matching ANY criterion are included.
        """
        from members.models import Member

        if not self.criteria:
            return Member.objects.none()

        # Cache active statuses for all criteria (avoid repeated DB queries)
        active_statuses = list(MembershipStatus.get_active_statuses())

        # Build OR query for all criteria
        query = Q()
        for criterion in self.criteria:
            query |= self._criterion_to_query(criterion, active_statuses)

        return (
            Member.objects.filter(query).distinct().order_by("last_name", "first_name")
        )

    def _criterion_to_query(self, criterion, active_statuses):
        """Convert a criterion code to a Django Q object."""
        # Base filter: only active members with non-empty email addresses
        # Note: is_active=True is included for defensive programming since
        # Member.save() auto-syncs is_active with membership_status, but
        # edge cases (manual DB updates, signal failures) could cause drift.
        base_active = (
            Q(membership_status__in=active_statuses)
            & Q(is_active=True)
            & ~Q(email="")
            & ~Q(email__isnull=True)
        )

        if criterion == MailingListCriterion.ACTIVE_MEMBER:
            return base_active

        role_key = self._role_key_from_selector(criterion)
        if role_key is not None:
            # Role audiences are based on actual Group membership, never on
            # permissions inherited by a member through a group.
            # Once selected, a role selector is an explicit audience source.
            # Do not re-apply mailing_list_eligible here: that flag only
            # controls whether a role may be selected for a new list.
            return base_active & Q(groups__role_metadata__key=role_key)

        tag_key = self._tag_key_from_selector(criterion)
        if tag_key is not None:
            # Tags are audience membership only and never grant permissions.
            return base_active & Q(member_tags__key=tag_key)

        # Boolean role fields on Member model
        boolean_fields = {
            MailingListCriterion.INSTRUCTOR: "instructor",
            MailingListCriterion.TOWPILOT: "towpilot",
            MailingListCriterion.DUTY_OFFICER: "duty_officer",
            MailingListCriterion.ASSISTANT_DUTY_OFFICER: "assistant_duty_officer",
            MailingListCriterion.DIRECTOR: "director",
            MailingListCriterion.SECRETARY: "secretary",
            MailingListCriterion.TREASURER: "treasurer",
            MailingListCriterion.WEBMASTER: "webmaster",
            MailingListCriterion.MEMBER_MANAGER: "member_manager",
            MailingListCriterion.ROSTERMEISTER: "rostermeister",
            MailingListCriterion.SAFETY_OFFICER: "safety_officer",
        }

        if criterion in boolean_fields:
            field = boolean_fields[criterion]
            return base_active & Q(**{field: True})

        if criterion == MailingListCriterion.PRIVATE_GLIDER_OWNER:
            # Members who own active private (non-club-owned) gliders
            return base_active & Q(
                gliders_owned__isnull=False,
                gliders_owned__club_owned=False,
                gliders_owned__is_active=True,
            )

        return Q(pk__in=[])  # No matches for unknown criteria

    def get_subscriber_emails(self):
        """Return list of email addresses for all subscribers."""
        return list(self.get_subscribers().values_list("email", flat=True))

    def get_subscriber_count(self):
        """Return count of subscribers to this list."""
        return self.get_subscribers().count()


@receiver(pre_delete, sender="members.MemberTag")
def prevent_referenced_member_tag_deletion(sender, instance, using, **kwargs):
    """Keep configured mailing-list audiences from becoming dangling."""
    if any(
        f"tag:{instance.key}" in (criteria or [])
        for criteria in MailingList.objects.using(using).values_list(
            "criteria", flat=True
        )
    ):
        raise ValidationError(
            f"Cannot delete tag '{instance.key}' while a mailing list uses it."
        )


def _mailing_list_uses_role_key(role_key, using):
    """Return whether a mailing list still contains the role selector."""
    return any(
        f"role:{role_key}" in (criteria or [])
        for criteria in MailingList.objects.using(using).values_list(
            "criteria", flat=True
        )
    )


@receiver(pre_delete, sender="members.RoleMetadata")
def prevent_referenced_role_metadata_deletion(sender, instance, using, **kwargs):
    """Keep configured mailing-list audiences from becoming dangling."""
    if _mailing_list_uses_role_key(instance.key, using):
        raise ValidationError(
            f"Cannot delete role '{instance.key}' while a mailing list uses it."
        )


# Group deletion cascades through RoleMetadata and therefore reaches the same
# guard. RoleMetadata.save() separately enforces stable-key immutability.


class MemberNameOrdering(models.TextChoices):
    """How member/pilot names are alphabetized in selection dropdowns."""

    FIRST_NAME = "first_name", "First name"
    LAST_NAME = "last_name", "Last name"


class EmailAlias(models.Model):
    """Forward an individual club address without mailing-list header rewriting."""

    name = models.CharField(
        max_length=100,
        unique=True,
        help_text="Address before @ (e.g., admin for admin@your-club.org).",
    )
    destination = models.EmailField(
        help_text="External mailbox to receive messages sent to this address."
    )
    description = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Email Alias"
        verbose_name_plural = "Email Aliases"

    def __str__(self):
        return self.name

    def clean(self):
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9-])?", self.name or "") or (
            ".." in self.name or self.name.endswith(".")
        ):
            raise ValidationError(
                {
                    "name": "Use a lowercase email local part (letters, digits, . _ -); + is reserved by Postfix."
                }
            )
        if self.name.endswith("-bounces"):
            raise ValidationError(
                {"name": "Bounce addresses are reserved for mailing lists."}
            )
        if MailingList.objects.filter(
            Q(name__iexact=self.name) | Q(name__iexact=f"{self.name}-bounces")
        ).exists():
            raise ValidationError({"name": "This address is already a mailing list."})

        try:
            validate_email(self.destination)
        except ValidationError as exc:
            raise ValidationError(
                {"destination": "Enter a valid destination email."}
            ) from exc

        config = SiteConfiguration.objects.first()
        if config and self.destination.lower().endswith(
            "@" + config.domain_name.strip().lower().rstrip(".")
        ):
            raise ValidationError(
                {"destination": "Forward to an external mailbox to avoid mail loops."}
            )


class SiteConfiguration(models.Model):
    """The club-wide settings for this site; only one row may exist.

    Holds the club's identity and branding, its timezone and canonical URL,
    and the settings and feature switches used by the other apps. Most
    fields carry a ``help_text`` describing what they control.

    Saving or deleting the row clears the cached copies of the configuration.
    Saving with a new or changed ``club_logo`` also regenerates the favicon
    and the PWA icon from it.

    The webcam snapshot URL and the encrypted Turnstile credential are
    sensitive; ``full_clean`` avoids loading them on an instance where they
    are deferred.
    """

    club_name = models.CharField(max_length=200)
    domain_name = models.CharField(
        max_length=200, help_text="Primary domain name (e.g. example.org)"
    )
    canonical_url = models.URLField(
        max_length=255,
        blank=True,
        help_text=(
            "Canonical URL for all outbound email links (e.g., https://www.skylinesoaring.org). "
            "This ensures consistent URLs in emails regardless of which domain users access. "
            "Do NOT include trailing slash. Leave blank to use SITE_URL environment variable."
        ),
        verbose_name="Canonical Email URL",
    )
    club_timezone = models.CharField(
        max_length=64,
        default="UTC",
        help_text=(
            "IANA timezone for club-local operational dates/times "
            "(for example, America/New_York)."
        ),
    )
    club_abbreviation = models.CharField(
        max_length=20, help_text="Short abbreviation (e.g. SSS)"
    )
    club_logo = models.ImageField(upload_to=upload_site_logo, blank=True, null=True)
    club_nickname = models.CharField(
        max_length=40, blank=True, help_text="Nickname or short name (e.g. Skyline)"
    )

    # Contact information
    share_member_email_by_default = models.BooleanField(
        default=True,
        help_text="Share member email addresses by default unless a member changes it.",
    )
    share_member_phone_by_default = models.BooleanField(
        default=True,
        help_text="Share member phone numbers by default unless a member changes it.",
    )
    share_member_address_by_default = models.BooleanField(
        default=True,
        help_text="Share member addresses by default unless a member changes it.",
    )
    member_profile_self_service_enabled = models.BooleanField(
        default=True,
        db_default=True,
        help_text="Allow members to update or request changes to configured profile fields.",
    )
    member_name_ordering = models.CharField(
        max_length=20,
        choices=MemberNameOrdering,
        default=MemberNameOrdering.LAST_NAME,
        help_text="Sort order for member and pilot dropdowns on logsheets.",
    )
    show_today_roster_group = models.BooleanField(
        default=True,
        help_text="Show members scheduled for the logsheet date in a separate dropdown group.",
    )
    member_profile_field_policies = models.JSONField(
        default=default_member_profile_field_policies,
        db_default=default_member_profile_field_policies(),
        validators=[validate_member_profile_field_policies],
        help_text="Per-field member profile policies.",
    )
    contact_welcome_text = models.TextField(
        blank=True,
        default="Interested in learning to fly gliders? Have questions about our club? We'd love to hear from you! Fill out the form below and one of our member managers will get back to you soon.",
        help_text="Welcome text displayed on the contact form page",
    )
    contact_response_info = models.TextField(
        blank=True,
        default="Our member managers will receive your message immediately\nWe typically respond within 24-48 hours\nFor urgent questions, feel free to visit us at the airfield during operations\nAll contact information is kept private and not shared with third parties",
        help_text="Information about what happens after contact form submission (one item per line)",
    )
    contact_spam_keywords = models.TextField(
        blank=True,
        default=(
            "viagra\ncialis\ncasino\nlottery\nwinner\nclick here\nact now\n"
            "limited time\nmake money\nwork from home\nguaranteed\nrisk free"
        ),
        help_text=(
            "Spam keywords for the public contact form, one phrase per line. "
            "Matching is case-insensitive substring search on subject and message."
        ),
    )

    # Cloudflare Turnstile protection for the public contact form (issue #1099).
    # The private secret is stored only as Fernet ciphertext.  Administrators
    # enter it through write-only form fields; it is never rendered or returned
    # to the browser.  The dedicated encryption key comes from deployment
    # settings and is separate from the Django signing key.
    turnstile_contact_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Require a Cloudflare Turnstile verification step on the public "
            "Contact Us form. When enabled, submissions are verified with "
            "Cloudflare before being saved. Requires the widget's public site "
            "key below and a secret entered in the write-only admin field."
        ),
    )
    turnstile_site_key = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Public Cloudflare Turnstile widget site key (safe to expose in "
            "pages). The matching private secret is entered through the "
            "write-only admin field and stored only as ciphertext. Indicators "
            "elsewhere show presence only, not verified-working credentials."
        ),
    )
    turnstile_secret_encrypted = models.TextField(
        blank=True,
        default="",
        editable=False,
        serialize=False,
        help_text=(
            "Encrypted Cloudflare Turnstile secret; managed only through the "
            "write-only admin credential fields."
        ),
    )
    turnstile_allowed_hostnames = models.TextField(
        blank=True,
        help_text=(
            "Optional additional hostnames that serve the Contact Us form, one "
            "per line (for example www.example.org). Normally leave blank: "
            "the primary domain name and canonical URL are checked "
            "automatically. Server-side verification only accepts hostnames "
            "listed here or derived from the fields above -- no automatic "
            "'www.' variants. Blank lines are ignored; each other line must "
            "be a bare hostname (no scheme, path, or port)."
        ),
    )

    # Club location
    club_address_line1 = models.CharField(
        max_length=100, blank=True, help_text="Street address line 1"
    )
    club_address_line2 = models.CharField(
        max_length=100, blank=True, help_text="Street address line 2 (optional)"
    )
    club_city = models.CharField(max_length=50, blank=True, help_text="City")
    club_state = models.CharField(max_length=50, blank=True, help_text="State/Province")
    club_zip_code = models.CharField(
        max_length=20, blank=True, help_text="ZIP/Postal code"
    )
    club_country = models.CharField(
        max_length=50, blank=True, default="USA", help_text="Country"
    )

    # Contact methods
    club_phone = models.CharField(
        max_length=20, blank=True, help_text="Main club phone number (optional)"
    )
    operations_info = models.TextField(
        blank=True,
        default="We typically fly on weekends and some weekdays when weather permits. Check our calendar or contact us for current schedule information.",
        help_text="Information about club operations schedule",
    )

    # Scheduling options
    schedule_instructors = models.BooleanField(
        default=False, help_text="We schedule Instructors ahead of time"
    )
    schedule_tow_pilots = models.BooleanField(
        default=False, help_text="We schedule tow pilots ahead of time"
    )
    schedule_duty_officers = models.BooleanField(
        default=False, help_text="We schedule Duty Officers ahead of time"
    )
    schedule_assistant_duty_officers = models.BooleanField(
        default=False, help_text="We schedule Assistant Duty Officers ahead of time"
    )
    schedule_commercial_pilots = models.BooleanField(
        default=False,
        help_text="We schedule Commercial Pilots ahead of time",
    )
    commercial_rides_enabled = models.BooleanField(
        default=False,
        help_text="Enable commercial ride ticketing and logsheet workflows",
    )
    duty_default_max_assignments_per_month = models.PositiveIntegerField(
        default=8,
        help_text=(
            "Default monthly assignment limit for members without a DutyPreference row. "
            "Set to 0 to disable assignments for members who have not saved preferences."
        ),
    )
    use_ortools_scheduler = models.BooleanField(
        default=False,
        verbose_name="Use OR-Tools Scheduler",
        help_text=(
            "Use OR-Tools constraint programming scheduler instead of legacy weighted-random algorithm. "
            "OR-Tools provides globally optimal solutions, deterministic output, and better constraint handling. "
            "Disable this flag to instantly roll back to legacy scheduler if needed."
        ),
    )
    enable_dynamic_duty_roles = models.BooleanField(
        default=False,
        verbose_name="Enable Dynamic Duty Roles",
        help_text=(
            "Enable the prototype dynamic duty role registry and qualification mapping. "
            "When disabled, the duty roster uses legacy fixed roles and qualification fields."
        ),
    )

    # Duty Roster Announcement (Issue #333) - DEPRECATED as of Issue #551
    # Use DutyRosterMessage model in duty_roster app instead for rich HTML support
    duty_roster_announcement = models.TextField(
        blank=True,
        default="",
        help_text="DEPRECATED: Use the new Duty Roster Message editor at /duty_roster/message/edit/ instead. "
        "This field will be removed in a future release.",
    )

    # Terminology (customizable titles for all roles)
    duty_officer_title = models.CharField(
        max_length=40,
        default="Duty Officer",
        help_text="We refer to the position of Duty Officer as ...",
    )
    assistant_duty_officer_title = models.CharField(
        max_length=40,
        default="Assistant Duty Officer",
        help_text="We refer to the position of Assistant Duty Officer as ...",
    )
    towpilot_title = models.CharField(
        max_length=40,
        default="Tow Pilot",
        help_text="We refer to the position of Tow Pilot as ...",
    )
    surge_towpilot_title = models.CharField(
        max_length=40,
        default="Surge Tow Pilot",
        blank=True,
        help_text="We refer to the position of Surge Tow Pilot as ... (optional)",
    )
    instructor_title = models.CharField(
        max_length=40,
        default="Instructor",
        help_text="We refer to the position of Instructor as ...",
    )
    commercial_pilot_title = models.CharField(
        max_length=40,
        default="Commercial Pilot",
        help_text="We refer to the position of Commercial Pilot as ...",
    )
    secretary_title = models.CharField(
        max_length=40,
        default="Secretary",
        help_text="We refer to the position of Secretary as ...",
    )
    treasurer_title = models.CharField(
        max_length=40,
        default="Treasurer",
        help_text="We refer to the position of Treasurer as ...",
    )
    surge_instructor_title = models.CharField(
        max_length=40,
        default="Surge Instructor",
        blank=True,
        help_text="We refer to the position of Surge Instructor as ... (optional)",
    )

    # Surge thresholds (Issue #403)
    # Note: Both thresholds trigger AT or ABOVE the specified value (e.g., threshold=4 triggers at 4+)
    # This makes both thresholds semantically consistent. Previously, instruction used > 3 (triggering
    # at 4+), while tow used >= 6. Now both use >= logic for clarity and consistency.
    tow_surge_threshold = models.PositiveIntegerField(
        default=6,
        help_text="Surge alerts trigger when tow requests are AT or ABOVE this value (default: 6)",
    )
    instruction_surge_threshold = models.PositiveIntegerField(
        default=4,
        help_text="Surge alerts trigger when instruction requests are AT or ABOVE this value (default: 4)",
    )
    instruction_max_students_per_instructor = models.PositiveIntegerField(
        default=4,
        help_text=(
            "Maximum accepted students per instructor for a duty day (default: 4). "
            "This is separate from the instruction surge threshold, which only controls "
            "when surge help notifications are triggered."
        ),
    )

    # Instruction Request Window (Issue #648)
    restrict_instruction_requests_window = models.BooleanField(
        default=False,
        verbose_name="Restrict instruction request window",
        help_text=(
            "When enabled, students may only request instruction within a configured number of days "
            "before the scheduled date. Disable to allow requests at any time in advance."
        ),
    )
    instruction_request_max_days_ahead = models.PositiveIntegerField(
        default=14,
        verbose_name="Max days ahead for instruction requests",
        help_text=(
            "How many days in advance a student may request instruction. Only applies when "
            "'Restrict instruction request window' is enabled. Default: 14 (2 weeks)."
        ),
    )

    instructors_email = models.EmailField(
        blank=True,
        default="",
        help_text=(
            "Email address to notify when a surge instructor is needed (e.g. your instructors mailing list "
            "address). When a duty instructor has accepted at least the configured instruction surge "
            "threshold of students, and no surge instructor is already assigned and no prior alert has "
            "been sent for that assignment, this address receives a request for a volunteer surge "
            "instructor. Leave blank to suppress the alert."
        ),
    )

    membership_manager_title = models.CharField(
        max_length=40,
        default="Membership Manager",
        help_text="We refer to the person who manages the membership as ...",
    )
    equipment_manager_title = models.CharField(
        max_length=40,
        default="Equipment Manager",
        help_text="We refer to the person who manages the equipment as ...",
    )

    # Reservation options
    allow_glider_reservations = models.BooleanField(
        default=False,
        help_text="We allow members to reserve club gliders ahead of time.",
    )
    allow_two_seater_reservations = models.BooleanField(
        default=False,
        help_text="We allow members to reserve club two seaters ahead of time.",
    )
    max_reservations_per_year = models.PositiveIntegerField(
        default=3,
        help_text=(
            "Maximum number of glider reservations a member can make per "
            "primary reservation limit period (default: 3). Set to 0 for unlimited."
        ),
    )
    reservation_limit_period = models.CharField(
        max_length=20,
        choices=tuple(ReservationLimitPeriod.choices),
        default=ReservationLimitPeriod.YEARLY,
        help_text="Primary reservation limit period. Set to yearly or quarterly. Existing clubs default to yearly.",
    )
    max_reservations_per_month = models.PositiveIntegerField(
        default=0,
        help_text="Maximum number of glider reservations a member can make per calendar month. Set to 0 for unlimited (default: 0).",
    )

    # Towplane rental options
    allow_towplane_rental = models.BooleanField(
        default=False,
        help_text="We allow towplanes to be rented for non-towing purposes (sightseeing flights, flight reviews, aircraft retrieval, etc.).",
    )

    # Retrieve flight fee waivers (Issue #66)
    waive_tow_fee_on_retrieve = models.BooleanField(
        default=False,
        help_text="Don't charge for the aerotow on retrieve flights (some clubs waive the tow fee when retrieving a landed-out glider).",
    )
    waive_rental_fee_on_retrieve = models.BooleanField(
        default=False,
        help_text="Don't charge for glider rental on retrieve flights (some clubs don't charge rental for the ferry flight back).",
    )

    # Membership-based billing rules (Issue #936)
    billing_app_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Enable the member billing ledger, billing views, and automatic "
            "ledger posting for this site. Billing rule settings only apply "
            "when this master switch is enabled."
        ),
    )
    club_accounting_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Enable the treasurer's double-entry club books (chart of accounts, "
            "club ledger, expenses, income, and transfers) under the Club "
            "Finances menu. Requires the billing app."
        ),
    )
    club_accounting_start_date = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "First day covered by the club books. The opening entry must be dated "
            "on this day; every other entry must be dated on or after it."
        ),
    )
    billing_period_close_policy = models.CharField(
        max_length=32,
        choices=tuple(BillingPeriodClosePolicy.choices),
        default=BillingPeriodClosePolicy.MANUAL,
        help_text=(
            "Choose manual close, an Nth weekday, or a number of days before month-end. "
            "Automatic closes occur at 11:59 PM club time."
        ),
    )
    billing_period_close_month_offset = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(0), MaxValueValidator(1)],
        help_text=(
            "Use 0 for the billing month or 1 for the following month when calculating "
            "an automatic close."
        ),
    )
    billing_period_close_week_number = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="Week occurrence (1 through 5) for the Nth-weekday close policy.",
    )
    billing_period_close_weekday = models.PositiveSmallIntegerField(
        choices=Weekday,
        default=Weekday.MONDAY,
        help_text="Weekday for the Nth-weekday close policy.",
    )
    billing_period_close_days_before_month_end = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(27)],
        help_text="Days before the selected month ends for that automatic close policy.",
    )
    billing_rules_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Enable membership-status billing rules for tow discounts and instructor "
            "charge multipliers. When disabled, base pricing applies."
        ),
    )
    instructor_time_charges_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Enable instructor-time billing workflows that can use membership-status "
            "rate multipliers."
        ),
    )
    default_tow_discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("-100.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
        help_text=(
            "Fallback tow discount percentage when billing rules are enabled and no "
            "membership-status-specific rule exists. Positive values are discounts; "
            "negative values are surcharges."
        ),
    )
    default_instructor_rate_multiplier = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("10.00")),
        ],
        help_text=(
            "Fallback instructor charge multiplier when instructor-time charges are "
            "enabled and no membership-status-specific rule exists."
        ),
    )
    billing_pricing_mode = models.CharField(
        max_length=20,
        choices=tuple(BillingPricingMode.choices),
        default=BillingPricingMode.DISCOUNT,
        help_text=(
            "Discount mode applies percentage modifiers. Matrix mode applies "
            "absolute per-status component overrides for tow/rental/instruction."
        ),
    )
    minimum_billable_rental_minutes = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Minimum billable glider rental duration in minutes. Set to 0 to "
            "disable minimum billing floor."
        ),
    )

    # Quick altitude buttons for flight form (Issue #467)
    quick_altitude_buttons = models.CharField(
        max_length=100,
        default="300,1000,1500,2000,3000",
        help_text="Comma-separated list of altitude values (in feet) for quick-select buttons on flight forms. Example: 300,1000,1500,2000,3000",
    )

    # Notification dedupe: number of minutes to suppress duplicate redaction
    # notifications for the same member URL. Editable by the Webmaster in the
    # admin SiteConfiguration UI. If blank/zero, falls back to settings or
    # application default.
    redaction_notification_dedupe_minutes = models.PositiveIntegerField(
        default=60,
        help_text="Dedupe window (minutes) for member redaction notifications.",
    )

    # Operational Calendar Configuration
    operations_start_period = models.CharField(
        max_length=100,
        blank=True,
        default="First weekend of May",
        help_text="When club operations typically start each year. Examples: 'First weekend of May', '1st weekend of Apr', 'Second weekend in March', 'Last weekend Oct'. Supports: first/1st, second/2nd, third/3rd, fourth/4th, last + full month names or abbreviations (Jan, Feb, Mar, Apr, May, Jun, Jul, Aug, Sep, Oct, Nov, Dec)",
    )
    operations_end_period = models.CharField(
        max_length=100,
        blank=True,
        default="Last weekend of October",
        help_text="When club operations typically end each year. Examples: 'Last weekend of October', '2nd weekend of Dec', 'Third weekend in November'. Leave both fields blank to include all dates year-round.",
    )

    # Visiting Pilot Configuration (Issue #209)
    visiting_pilot_enabled = models.BooleanField(
        default=False,
        help_text="Enable quick signup for visiting pilots via QR code",
    )
    visiting_pilot_status = models.CharField(
        max_length=50,
        default="Affiliate Member",
        help_text="Membership status assigned to visiting pilots after quick signup",
    )
    visiting_pilot_welcome_text = models.TextField(
        blank=True,
        default="Welcome, visiting pilot! Complete this quick form to get added to our system so you can fly with us today.",
        help_text="Welcome message displayed on visiting pilot signup page",
    )
    visiting_pilot_require_ssa = models.BooleanField(
        default=True,
        help_text="Require SSA membership number for visiting pilot signup",
    )
    visiting_pilot_require_rating = models.BooleanField(
        default=True,
        help_text="Require glider rating for visiting pilot signup",
    )
    visiting_pilot_auto_approve = models.BooleanField(
        default=True,
        help_text="Automatically approve visiting pilots (they can fly immediately after signup)",
    )
    visiting_pilot_max_visits_per_year = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Maximum number of times a person may check in as a visiting pilot per "
            "calendar year. Set to 0 for unlimited."
        ),
    )
    visiting_pilot_token = models.CharField(
        max_length=20,
        blank=True,
        help_text="Security token for visiting pilot signup URLs (generated on-demand, expires when logsheet finalized)",
    )
    visiting_pilot_token_created = models.DateTimeField(
        blank=True,
        null=True,
        help_text="When the current visiting pilot token was created",
    )

    # Membership Application Settings
    membership_application_enabled = models.BooleanField(
        default=False,
        help_text="Enable the membership application form for new members",
    )
    membership_application_terms = HTMLField(
        blank=True,
        help_text="Terms and conditions text shown on membership application form",
    )
    membership_auto_approve = models.BooleanField(
        default=False,
        help_text="Automatically approve new membership applications (bypass manual review)",
    )
    membership_application_require_emergency_contact = models.BooleanField(
        default=False,
        help_text=(
            "Require applicants to give an emergency contact's name, relationship, "
            "and phone number. When off, the contact is optional, but if any part "
            "is filled in, all three are still required."
        ),
    )
    new_member_status = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text=(
            "Membership status assigned when a membership application is approved "
            "and a new member account is created (#1061). Must be an active "
            "membership status defined for this club. Application approvals fail "
            "closed when this is blank — they never guess a status from display "
            "order — so set it before your club starts approving applications."
        ),
    )

    # Mail Server Configuration
    manual_whitelist = models.TextField(
        blank=True,
        default="",
        help_text="Email addresses allowed to send to mailing lists (one per line). "
        "Use for trusted non-members like former members, vendors, or partners.",
    )

    # -----------------------------------------------------------------------
    # Webcam integration (Issue #625)
    # -----------------------------------------------------------------------
    webcam_snapshot_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        verbose_name="Webcam snapshot URL",
        help_text=(
            "Full URL used server-side to fetch a single JPEG snapshot from the webcam. "
            "May include credentials in the URL (e.g. http://host:9137/cgi-bin/CGIProxy.fcgi"
            "?cmd=snapPicture2&usr=USER&pwd=PASS). "
            "⚠️ This value is NEVER sent to the browser — the Django server fetches it "
            "and proxies the image bytes. Leave blank to disable the webcam feature entirely."
        ),
    )

    def generate_visiting_pilot_token(self):
        """Generate a new secure token for visiting pilot URLs."""
        from django.utils import timezone

        self.visiting_pilot_token = get_random_string(
            12, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        )
        self.visiting_pilot_token_created = timezone.now()
        return self.visiting_pilot_token

    def refresh_visiting_pilot_token(self):
        """Generate and save a new visiting pilot token."""
        self.generate_visiting_pilot_token()
        self.save(
            update_fields=["visiting_pilot_token", "visiting_pilot_token_created"]
        )
        return self.visiting_pilot_token

    def get_or_create_daily_token(self):
        """Get existing token if created today, otherwise generate a new one."""
        from django.db import transaction
        from django.utils import timezone

        # Use select_for_update to prevent race conditions in distributed environments
        with transaction.atomic():
            # Refresh from database with row-level lock to prevent concurrent token generation
            config = SiteConfiguration.objects.select_for_update().get(id=self.id)

            today = timezone.now().date()
            token_date = (
                config.visiting_pilot_token_created.date()
                if config.visiting_pilot_token_created
                else None
            )

            # If no token exists or token is from a previous day, generate new one
            if not config.visiting_pilot_token or token_date != today:
                config.generate_visiting_pilot_token()
                config.save(
                    update_fields=[
                        "visiting_pilot_token",
                        "visiting_pilot_token_created",
                    ]
                )
                # Update current instance to reflect the changes
                self.visiting_pilot_token = config.visiting_pilot_token
                self.visiting_pilot_token_created = config.visiting_pilot_token_created

            return config.visiting_pilot_token

    def retire_visiting_pilot_token(self):
        """Retire the current visiting pilot token (usually called when logsheet finalized)."""
        self.visiting_pilot_token = ""
        self.visiting_pilot_token_created = None
        self.save(
            update_fields=["visiting_pilot_token", "visiting_pilot_token_created"]
        )

    def visiting_pilot_visit_limit_reached(self, member):
        """Return True if `member` has already used up this year's visiting-pilot visit cap."""
        if not self.visiting_pilot_max_visits_per_year:
            return False

        from members.models import VisitingPilotVisit

        return (
            VisitingPilotVisit.visits_this_year(member)
            >= self.visiting_pilot_max_visits_per_year
        )

    def get_quick_altitude_list(self):
        """Return a list of (value, label) tuples for quick altitude buttons.

        Parses the comma-separated quick_altitude_buttons field and returns
        a list of tuples suitable for template rendering.
        Example: "2000,3000" -> [(2000, "2K"), (3000, "3K")]
        """
        altitudes = []
        for alt_str in self.quick_altitude_buttons.split(","):
            alt_str = alt_str.strip()
            if alt_str:
                try:
                    alt_val = int(alt_str)
                    # Format label: 2000 -> "2K", 300 -> "300", 1500 -> "1.5K"
                    if alt_val >= 1000 and alt_val % 1000 == 0:
                        label = f"{alt_val // 1000}K"
                    elif alt_val >= 1000:
                        label = f"{alt_val / 1000:.1f}K".replace(".0K", "K")
                    else:
                        label = str(alt_val)
                    altitudes.append((alt_val, label))
                except ValueError:
                    continue  # Skip invalid entries
        return altitudes

    def get_contact_spam_keywords_list(self):
        """Return normalized contact spam keywords from newline-delimited config."""
        return [
            line.strip().lower()
            for line in self.contact_spam_keywords.splitlines()
            if line.strip()
        ]

    @property
    def turnstile_site_key_configured(self):
        """Whether the public Turnstile site key is present (not validated)."""
        return bool((self.turnstile_site_key or "").strip())

    @property
    def turnstile_secret_configured(self):
        """Whether encrypted Turnstile credential material is present.

        Presence only -- validity and decryptability are checked on the enabled
        verification path.  The ciphertext itself is never displayed.
        """
        from .turnstile_crypto import is_turnstile_secret_configured

        return is_turnstile_secret_configured(self)

    def full_clean(self, exclude=None, validate_unique=True, validate_constraints=True):
        """Validate loaded fields without lazy-loading sensitive values.

        Django's ``clean_fields()`` reads every field with ``getattr``.  On a
        deferred instance that would fetch the webcam URL (which may contain
        credentials) or the encrypted Turnstile credential and populate the
        model, defeating deferred-query and cache safeguards.  Both fields are
        blank and have no additional model validation, so excluding them only
        when deferred preserves validation for loaded values.
        """
        exclude: set[str] = set(exclude or ())
        deferred_fields = self.get_deferred_fields()
        for field_name in ("webcam_snapshot_url", "turnstile_secret_encrypted"):
            if field_name in deferred_fields:
                exclude.add(field_name)
        super().full_clean(
            exclude=exclude,
            validate_unique=validate_unique,
            validate_constraints=validate_constraints,
        )

    def clean(self):
        """Enforce the single-row rule and validate individual settings.

        Raises:
            ValidationError: If another ``SiteConfiguration`` row exists, or
                if a setting is invalid. The checks cover the surge
                thresholds, quick altitude buttons, canonical URL, club
                timezone, accounting (which requires the billing app),
                new-member status, Turnstile hostnames and the operational
                period formats, among others.
        """
        if SiteConfiguration.objects.exclude(id=self.id).exists():
            raise ValidationError("Only one SiteConfiguration instance allowed.")

        # Validate surge thresholds are at least 1 (Issue #403)
        errors = {}
        if self.tow_surge_threshold is not None and self.tow_surge_threshold < 1:
            errors["tow_surge_threshold"] = "Tow surge threshold must be at least 1."
        if (
            self.instruction_surge_threshold is not None
            and self.instruction_surge_threshold < 1
        ):
            errors["instruction_surge_threshold"] = (
                "Instruction surge threshold must be at least 1."
            )
        if (
            self.instruction_max_students_per_instructor is not None
            and self.instruction_max_students_per_instructor < 1
        ):
            errors["instruction_max_students_per_instructor"] = (
                "Instruction max students per instructor must be at least 1."
            )

        # Validate quick altitude buttons (Issue #467)
        if self.quick_altitude_buttons:
            for alt_str in self.quick_altitude_buttons.split(","):
                alt_str = alt_str.strip()
                if alt_str:
                    try:
                        alt_val = int(alt_str)
                        if alt_val < 0:
                            errors["quick_altitude_buttons"] = (
                                f"Altitude values must be positive integers. Invalid value: {alt_str}"
                            )
                            break
                        if alt_val > 7000:
                            errors["quick_altitude_buttons"] = (
                                f"Altitude values must be 7000 feet or less (matching form field range). Invalid value: {alt_str}"
                            )
                            break
                    except ValueError:
                        errors["quick_altitude_buttons"] = (
                            f"Altitude values must be integers. Invalid value: {alt_str}"
                        )
                        break

        # Validate canonical_url is origin-only (no path/query/fragment)
        if self.canonical_url:
            from urllib.parse import urlparse

            parsed = urlparse(self.canonical_url)
            if parsed.path and parsed.path != "/":
                errors["canonical_url"] = (
                    "Canonical URL must be an origin only (e.g., https://www.example.org). "
                    "Do not include a path, query string, or fragment."
                )
            elif parsed.query or parsed.fragment:
                errors["canonical_url"] = (
                    "Canonical URL must be an origin only (e.g., https://www.example.org). "
                    "Do not include a query string or fragment."
                )

        # Validate club timezone as an IANA key.
        if self.club_timezone:
            try:
                ZoneInfo(self.club_timezone)
            except ZoneInfoNotFoundError:
                errors["club_timezone"] = (
                    "Enter a valid IANA timezone (for example, America/New_York)."
                )

        if self.club_accounting_enabled and not self.billing_app_enabled:
            errors["club_accounting_enabled"] = (
                "Club accounting requires the billing app to be enabled."
            )

        # The new-member status must be an ACTIVE status defined for this
        # club: statuses are per-site, so a name that does not exist here (or
        # one that is inactive) would produce unknown or deactivated approvals
        # (#1061 review). Validate only when the value CHANGES: a configured
        # status can be deactivated after the fact, and save() runs
        # full_clean() on every write, so validating unchanged values would
        # make every unrelated SiteConfiguration save fail until someone
        # edits this setting (#1061 review). The approval-time check in
        # members.models_applications.validate_new_member_status() still fails
        # closed if the configured status went inactive before an approval.
        new_member_status = (self.new_member_status or "").strip()
        if new_member_status:
            unchanged = False
            if self.pk is not None:
                stored_status = (
                    SiteConfiguration.objects.filter(pk=self.pk)
                    .values_list("new_member_status", flat=True)
                    .first()
                )
                unchanged = (stored_status or "").strip() == new_member_status
            if not unchanged:
                status_names = dict(
                    MembershipStatus.objects.values_list("name", "is_active")
                )
                if status_names:
                    if new_member_status not in status_names:
                        errors["new_member_status"] = (
                            f"New-member status {new_member_status!r} is not a "
                            "membership status defined for this club. Choose "
                            "an active status defined for this club."
                        )
                    elif not status_names[new_member_status]:
                        errors["new_member_status"] = (
                            f"New-member status {new_member_status!r} is not "
                            "an active membership status for this club. "
                            "Activate it or choose a different active status."
                        )

        # Validate turnstile_allowed_hostnames line by line (issue #1099).
        # This runs through full_clean(), which SiteConfiguration.save() calls
        # explicitly, so every write path that goes through save() is covered
        # (admin form, ORM save, fixture loaders). Raw queryset.update() /
        # bulk_create() bypass save() and are not validated here.
        from utils.turnstile import is_valid_hostname

        for line_number, line in enumerate(
            self.turnstile_allowed_hostnames.splitlines(), start=1
        ):
            candidate = line.strip()
            if not candidate:
                continue
            if not is_valid_hostname(candidate.lower()):
                errors["turnstile_allowed_hostnames"] = (
                    f"Line {line_number}: {candidate!r} is not a valid bare "
                    "hostname (no scheme, path, port, or spaces; for example "
                    "www.example.org)."
                )
                break

        if errors:
            raise ValidationError(errors)

        # Don't auto-generate tokens - they're created on-demand when duty officer needs them

        # Validate operational period formats
        # Local import to avoid circular dependency
        from duty_roster.operational_calendar import parse_operational_period

        if self.operations_start_period:
            try:
                parse_operational_period(self.operations_start_period)
            except ValueError as e:
                raise ValidationError(
                    {"operations_start_period": f"Invalid format: {e}"}
                )

        if self.operations_end_period:
            try:
                parse_operational_period(self.operations_end_period)
            except ValueError as e:
                raise ValidationError({"operations_end_period": f"Invalid format: {e}"})

    def save(self, *args, **kwargs):
        """Validate and save, then refresh caches and logo-derived icons.

        Runs ``full_clean`` first, so an invalid configuration raises
        ``ValidationError`` instead of being saved. Afterwards the cached
        configuration is cleared. If ``club_logo`` is new or has changed, the
        favicon and PWA icon are regenerated from it, and if the logo has been
        removed they are deleted. A missing PWA icon is also generated for an
        existing logo. Errors while reading the logo or generating, writing
        or deleting the icon files are logged rather than raised. Not every
        step is guarded, though: an error clearing the configuration cache
        always propagates, and so do some storage and cache calls made when
        backfilling or removing the icons.
        """
        self.full_clean()
        is_new_logo = False
        if self.pk:
            old = SiteConfiguration.objects.get(pk=self.pk)
            if old.club_logo != self.club_logo:
                is_new_logo = True
        else:
            is_new_logo = bool(self.club_logo)
        super().save(*args, **kwargs)

        # Clear cache when configuration changes
        from django.core.cache import cache

        from utils.favicon import PWA_CLUB_ICON_NAME, generate_pwa_icon_from_logo

        clear_site_configuration_caches()

        # Generate favicon + PWA icon if logo was uploaded/changed
        if self.club_logo and is_new_logo:
            # Read the logo content once into memory so both generation calls
            # share the same in-memory buffer; seeking is cheaper and avoids
            # multiple network round-trips on GCS-backed storage.
            logo_data = None
            try:
                with self.club_logo.open("rb") as logo_file:
                    logo_data = BytesIO(logo_file.read())
            except Exception as e:
                logging.exception(f"Failed to read club_logo from storage: {e}")

            if logo_data is not None:
                # --- favicon.ico (16/32/48 px, .ico format) ---
                try:
                    logo_data.seek(0)
                    outbuf = BytesIO()
                    generate_favicon_from_logo(logo_data, outbuf)
                    outbuf.seek(0)
                    # Delete any previous version so the new one takes its place;
                    # some storage backends (e.g. GCS) generate a new name instead
                    # of overwriting, leaving the old file served indefinitely.
                    if default_storage.exists("favicon.ico"):
                        default_storage.delete("favicon.ico")
                    default_storage.save("favicon.ico", outbuf)
                except Exception as e:
                    logging.exception(
                        f"Failed to save favicon.ico to default_storage: {e}"
                    )

                # --- pwa-icon-club.png (192×192 PNG for PWA / Apple touch icon) ---
                try:
                    logo_data.seek(0)
                    outbuf = BytesIO()
                    generate_pwa_icon_from_logo(logo_data, outbuf)
                    outbuf.seek(0)
                    # Delete any previous version so the new one takes its place
                    if default_storage.exists(PWA_CLUB_ICON_NAME):
                        default_storage.delete(PWA_CLUB_ICON_NAME)
                    default_storage.save(PWA_CLUB_ICON_NAME, outbuf)
                    # Invalidate the cached icon URL so requests immediately pick
                    # up the new club-branded icon
                    cache.delete("pwa_club_icon_url")
                except Exception as e:
                    logging.exception(
                        f"Failed to save {PWA_CLUB_ICON_NAME} to default_storage: {e}"
                    )

        # Backfill: if a club logo already exists but the PWA icon was never
        # generated (e.g. pre-existing installations before this feature was
        # deployed), generate it now without requiring a re-upload.
        elif self.club_logo and not is_new_logo:
            if not default_storage.exists(PWA_CLUB_ICON_NAME):
                try:
                    with self.club_logo.open("rb") as logo_file:
                        logo_data = BytesIO(logo_file.read())
                    logo_data.seek(0)
                    outbuf = BytesIO()
                    generate_pwa_icon_from_logo(logo_data, outbuf)
                    outbuf.seek(0)
                    default_storage.save(PWA_CLUB_ICON_NAME, outbuf)
                    cache.delete("pwa_club_icon_url")
                except Exception as e:
                    logging.exception(
                        f"Failed to backfill {PWA_CLUB_ICON_NAME} to default_storage: {e}"
                    )

        # Logo removal: delete derived assets when the logo is cleared.
        elif not self.club_logo and is_new_logo:
            for _filename in ["favicon.ico", PWA_CLUB_ICON_NAME]:
                if default_storage.exists(_filename):
                    try:
                        default_storage.delete(_filename)
                    except Exception as e:
                        logging.exception(
                            "Failed to delete %s from default_storage: %s",
                            _filename,
                            e,
                        )
            cache.delete("pwa_club_icon_url")

    def delete(self, *args, **kwargs) -> tuple[int, dict[str, int]]:
        """Override delete to clear cache."""
        clear_site_configuration_caches()
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"Site Configuration for {self.club_name}"


class MembershipStatus(models.Model):
    """
    Configurable membership statuses for the club.
    This replaces the hardcoded membership status lists in members.constants.
    """

    key = models.CharField(
        max_length=100,
        unique=True,
        blank=True,
        editable=False,
        help_text="Immutable stable identifier used by status-role provenance.",
    )
    name = models.CharField(
        max_length=50,
        unique=True,
        help_text="The display name for this membership status (e.g., 'Full Member')",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether members with this status are considered 'active' and can access member features",
    )
    can_be_pilot = models.BooleanField(
        default=False,
        help_text="Members with this status may be selected as a pilot on flights.",
    )
    can_be_passenger = models.BooleanField(
        default=True,
        help_text="Members with this status may be selected as a passenger on flights.",
    )
    sort_order = models.PositiveIntegerField(
        default=100,
        help_text="Sort order for display in dropdowns and lists (lower numbers appear first)",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description of what this membership status means",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Membership Status"
        verbose_name_plural = "Membership Statuses"
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Preserve the stable key while allowing the display name to change."""
        using = kwargs.get("using") or self._state.db
        with transaction.atomic(using=using):
            if self.pk and (
                kwargs.get("update_fields") is None or "name" in kwargs["update_fields"]
            ):
                previous_name = (
                    type(self)
                    .objects.using(using)
                    .filter(pk=self.pk)
                    .values_list("name", flat=True)
                    .first()
                )
                if previous_name and previous_name != self.name:
                    from members.models import Member

                    # Match the reconciler's member-before-status lock order.
                    list(
                        Member.objects.using(using)
                        .select_for_update()
                        .filter(membership_status=previous_name)
                        .order_by("pk")
                        .values_list("pk", flat=True)
                    )
            return self._save_status(*args, **kwargs)

    def _save_status(self, *args, **kwargs):
        using = kwargs.get("using") or self._state.db
        previous_is_active = None
        previous_name = None
        if self.pk:
            previous = (
                type(self)
                .objects.using(using)
                .select_for_update()
                .filter(pk=self.pk)
                .values("is_active", "name")
                .first()
            )
            if previous:
                previous_is_active = previous["is_active"]
                previous_name = previous["name"]
        if self.pk:
            persisted_key = (
                type(self)
                .objects.using(using)
                .filter(pk=self.pk)
                .values_list("key", flat=True)
                .first()
            )
            if persisted_key and self.key != persisted_key:
                raise ValidationError({"key": "Status keys cannot be changed."})
            self.key = persisted_key or self.key
        elif not self.key:
            self.key = slugify(self.name)

        if not self.key or ":" in self.key or self.key != slugify(self.key):
            raise ValidationError(
                {
                    "key": (
                        "Status keys must be non-empty normalized identifiers "
                        "and may not contain ':'."
                    )
                }
            )
        self.full_clean()
        result = super().save(*args, **kwargs)
        renamed = (
            previous_name is not None
            and previous_name != self.name
            and (
                kwargs.get("update_fields") is None or "name" in kwargs["update_fields"]
            )
        )
        if renamed:
            from members.models import Member

            Member.objects.using(using).filter(membership_status=previous_name).update(
                membership_status=self.name
            )
            # SiteConfiguration.new_member_status and visiting_pilot_status
            # store this status's display name, so a rename must move the
            # settings too. Otherwise every approval after the rename would
            # fail validation against the stale name (#1061 review), and
            # visiting pilots would be given a status name that no longer
            # exists (#1309). Uses .update() to bypass
            # SiteConfiguration.save()/full_clean(); the new name is a valid
            # status by definition, so no re-validation is needed.
            settings_moved = 0
            for setting in ("new_member_status", "visiting_pilot_status"):
                settings_moved += (
                    SiteConfiguration.objects.using(using)
                    .filter(**{setting: previous_name})
                    .update(**{setting: self.name})
                )
            if settings_moved:
                # .update() also bypasses the cache clearing in save(). Clear
                # now for later reads in this transaction, and again on
                # commit, because a request that reads the configuration
                # before the commit caches the old name again.
                clear_site_configuration_caches()
                transaction.on_commit(clear_site_configuration_caches, using=using)
        from members.utils.membership import clear_active_membership_statuses_cache

        # Invalidate immediately so later writes in the same transaction see
        # the new status policy; on_commit covers requests after a commit too.
        clear_active_membership_statuses_cache()
        transaction.on_commit(clear_active_membership_statuses_cache, using=using)
        if renamed or (
            previous_is_active is not None and previous_is_active != self.is_active
        ):
            _schedule_status_role_reconciliation(self.pk, using or self._state.db)
        return result

    def delete(self, *args, **kwargs) -> tuple[int, dict[str, int]]:
        """Override delete to prevent deletion if members are using this status."""
        # Import here to avoid circular imports
        try:
            from django.core.exceptions import ValidationError

            from members.models import Member

            member_count = Member.objects.filter(membership_status=self.name).count()
            if member_count > 0:
                raise ValidationError(
                    f'Cannot delete membership status "{self.name}" - '
                    f"{member_count} members currently have this status. "
                    f"Change their status first, then delete this membership status."
                )
        except ImportError:
            # During migrations, Member model might not be available
            pass

        # SiteConfiguration.new_member_status stores this status's display
        # name, so deleting the status would otherwise leave the setting
        # pointing at a name that no longer exists — every later approval
        # would then fail validation against the dangling name. The cleanup
        # (and cache invalidation) lives in siteconfig/signals.py as a
        # post_delete receiver so queryset-level deletes — which bypass this
        # override entirely — are covered too (#1061 review).
        result = super().delete(*args, **kwargs)
        return result

    @classmethod
    def get_active_statuses(cls):
        """Get all membership statuses that are marked as active."""
        return cls.objects.filter(is_active=True).values_list("name", flat=True)

    @classmethod
    def get_all_status_choices(cls):
        """Get all membership statuses as Django field choices."""
        return [
            (status.name, status.name)
            for status in cls.objects.all().order_by("sort_order", "name")
        ]

    @classmethod
    def get_active_status_choices(cls):
        """Get ACTIVE membership statuses as Django field choices (sorted)."""
        return [
            (status.name, status.name)
            for status in cls.objects.filter(is_active=True).order_by(
                "sort_order", "name"
            )
        ]


class MembershipStatusRoleMapping(models.Model):
    """An explicit, administratively configured status-to-role mapping."""

    membership_status = models.ForeignKey(
        MembershipStatus,
        on_delete=models.PROTECT,
        related_name="role_mappings",
    )
    role = models.ForeignKey(
        "auth.Group",
        on_delete=models.PROTECT,
        related_name="membership_status_role_mappings",
    )
    enabled = models.BooleanField(
        default=True,
        help_text="Only enabled mappings grant status-owned role assignments.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Membership status role mapping"
        verbose_name_plural = "Membership status role mappings"
        constraints = [
            models.UniqueConstraint(
                fields=("membership_status", "role"),
                name="unique_membership_status_role_mapping",
            )
        ]
        ordering = ("membership_status__sort_order", "membership_status__name", "pk")

    def clean(self):
        super().clean()
        if self.role_id:
            from members.models import RoleMetadata

            metadata = (
                RoleMetadata.objects.filter(group_id=self.role_id).values("key").first()
            )
            if metadata is None:
                raise ValidationError(
                    {"role": "Status mappings may target only metadata-backed roles."}
                )
            if not metadata["key"] or ":" in metadata["key"]:
                raise ValidationError(
                    {"role": "The target role has an invalid stable key."}
                )

    def save(self, *args, **kwargs):
        using = kwargs.get("using") or self._state.db
        with transaction.atomic(using=using):
            previous_status_id = (
                type(self)
                .objects.using(using)
                .select_for_update()
                .filter(pk=self.pk)
                .values_list("membership_status_id", flat=True)
                .first()
                if self.pk
                else None
            )
            self.full_clean()
            result = super().save(*args, **kwargs)
            if (
                previous_status_id is not None
                and previous_status_id != self.membership_status_id
                and (
                    kwargs.get("update_fields") is None
                    or "membership_status" in kwargs["update_fields"]
                    or "membership_status_id" in kwargs["update_fields"]
                )
            ):
                _schedule_status_role_reconciliation(previous_status_id, using)
            return result

    def __str__(self):
        return f"{self.membership_status} → {self.role}"


class MembershipStatusRoleMappingEventQuerySet(models.QuerySet):
    """Prevent ordinary bulk APIs from bypassing audit immutability."""

    _ALLOWED_FK_CLEARS = {"mapping", "actor"}

    def update(self, **kwargs):
        if (
            kwargs
            and set(kwargs) <= self._ALLOWED_FK_CLEARS
            and all(value is None for value in kwargs.values())
        ):
            return super().update(**kwargs)
        raise ValidationError("Membership status mapping audit events are immutable.")

    def bulk_create(self, *args, **kwargs):
        raise ValidationError(
            "Membership status mapping audit events must be appended individually."
        )

    def delete(self):
        raise ValidationError(
            "Membership status mapping audit events cannot be deleted."
        )


class MembershipStatusRoleMappingEvent(models.Model):
    """Append-only audit snapshot for status-role mapping configuration."""

    ACTION_CHOICES = (
        ("created", "Created"),
        ("updated", "Updated"),
        ("deleted", "Deleted"),
    )

    mapping = models.ForeignKey(
        MembershipStatusRoleMapping,
        on_delete=models.SET_NULL,
        null=True,
        related_name="audit_events",
    )
    mapping_id_snapshot = models.PositiveBigIntegerField()
    status_key = models.CharField(max_length=100)
    status_name = models.CharField(max_length=50)
    role_key = models.CharField(max_length=100, blank=True)
    role_name = models.CharField(max_length=150)
    enabled = models.BooleanField()
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        "members.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="membership_status_mapping_events",
    )
    actor_username = models.CharField(max_length=150, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        base_manager_name = "objects"
        ordering = ("timestamp", "pk")

    objects = models.Manager.from_queryset(MembershipStatusRoleMappingEventQuerySet)()

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError(
                "Membership status mapping audit events are immutable."
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Membership status mapping audit events cannot be deleted."
        )


@receiver(post_save, sender=MembershipStatusRoleMapping)
def reconcile_members_after_status_role_mapping_save(sender, instance, using, **kwargs):
    _schedule_status_role_reconciliation(instance.membership_status_id, using)

    _record_status_role_mapping_event(
        instance, "created" if kwargs.get("created") else "updated", using
    )


@receiver(post_delete, sender=MembershipStatusRoleMapping)
def reconcile_members_after_status_role_mapping_delete(
    sender, instance, using, **kwargs
):
    _schedule_status_role_reconciliation(instance.membership_status_id, using)

    _record_status_role_mapping_event(instance, "deleted", using)


def _record_status_role_mapping_event(instance, action, using):
    from siteconfig.audit import get_actor

    status = (
        MembershipStatus.objects.using(using)
        .filter(pk=instance.membership_status_id)
        .first()
    )
    if status is None:
        status_key = getattr(instance, "_audit_status_key", "")
        status_name = getattr(instance, "_audit_status_name", "")
    else:
        status_key = status.key
        status_name = status.name

    from members.models import RoleMetadata

    role_name = Group.objects.using(using).filter(pk=instance.role_id).values_list(
        "name", flat=True
    ).first() or getattr(instance, "_audit_role_name", "")
    role_key = RoleMetadata.objects.using(using).filter(
        group_id=instance.role_id
    ).values_list("key", flat=True).first() or getattr(instance, "_audit_role_key", "")
    actor = get_actor()
    MembershipStatusRoleMappingEvent.objects.using(using).create(
        mapping_id=instance.pk if action != "deleted" else None,
        mapping_id_snapshot=instance.pk,
        status_key=status_key,
        status_name=status_name,
        role_key=role_key,
        role_name=role_name,
        enabled=instance.enabled,
        action=action,
        actor_id=getattr(actor, "pk", None),
        actor_username=(actor.get_username() if actor is not None else ""),
    )


@receiver(pre_delete, sender=MembershipStatusRoleMapping)
def snapshot_status_role_mapping_for_delete(sender, instance, using, **kwargs):
    status = (
        MembershipStatus.objects.using(using)
        .filter(pk=instance.membership_status_id)
        .first()
    )
    instance._audit_status_key = getattr(status, "key", "")
    instance._audit_status_name = getattr(status, "name", "")
    instance._audit_role_name = (
        Group.objects.using(using)
        .filter(pk=instance.role_id)
        .values_list("name", flat=True)
        .first()
        or ""
    )
    from members.models import RoleMetadata

    instance._audit_role_key = (
        RoleMetadata.objects.using(using)
        .filter(group_id=instance.role_id)
        .values_list("key", flat=True)
        .first()
        or ""
    )


class MembershipBillingRule(models.Model):
    """Per-membership-status billing modifiers for tow and instructor charges."""

    membership_status = models.OneToOneField(
        MembershipStatus,
        on_delete=models.CASCADE,
        related_name="billing_rule",
        help_text="Membership status this billing rule applies to.",
    )
    tow_discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("-100.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
        help_text=(
            "Tow discount percentage for this membership status. Positive values are "
            "discounts; negative values are surcharges."
        ),
    )
    instructor_rate_multiplier = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("10.00")),
        ],
        help_text=(
            "Instructor-time charge multiplier for this membership status "
            "(for example, 0.80 = 20% discount)."
        ),
    )
    tow_hookup_fee_override = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=(
            "Optional absolute tow hookup fee override used in matrix mode. "
            "Leave blank to use the towplane scheme hookup fee."
        ),
    )
    tow_rate_per_1000ft_override = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=(
            "Optional absolute tow altitude rate override used in matrix mode. "
            "Calculated as ceil(altitude/1000) * rate."
        ),
    )
    glider_rental_rate_per_hour_override = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=(
            "Optional absolute glider rental hourly rate override used in matrix mode."
        ),
    )
    instruction_flat_fee_per_flight = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=(
            "Flat instruction fee per flight used in matrix mode when "
            "instruction charging is enabled for this status."
        ),
    )
    charge_instruction_per_instructed_flight = models.BooleanField(
        default=False,
        help_text=(
            "When enabled, applies the flat instruction fee to flights where an "
            "instructor is recorded."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive rules are ignored during billing calculations.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Membership Billing Rule"
        verbose_name_plural = "Membership Billing Rules"
        ordering = ["membership_status__sort_order", "membership_status__name"]

    def __str__(self):
        return f"{self.membership_status.name} billing rule"

    @classmethod
    def get_for_membership_status(cls, membership_status_name):
        """Return active rule for a membership status name, if present."""
        if not membership_status_name:
            return None

        return (
            cls.objects.select_related("membership_status")
            .filter(
                membership_status__name=membership_status_name,
                is_active=True,
            )
            .first()
        )

    @staticmethod
    def apply_tow_discount(base_cost, discount_percent):
        """Apply tow discount/surcharge percentage to a base cost."""
        if base_cost is None:
            return None

        factor = Decimal("1.00") - (Decimal(str(discount_percent)) / Decimal("100.00"))
        adjusted = Decimal(str(base_cost)) * factor
        return adjusted.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class MembershipGliderRentalRule(models.Model):
    """Optional status+glider rental override for matrix billing mode."""

    membership_status = models.ForeignKey(
        MembershipStatus,
        on_delete=models.CASCADE,
        related_name="glider_rental_rules",
        help_text="Membership status this glider-specific rental override applies to.",
    )
    glider = models.ForeignKey(
        "logsheet.Glider",
        on_delete=models.CASCADE,
        related_name="membership_rental_rules",
        help_text="Glider this rental override applies to.",
    )
    hourly_rate_override = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Absolute hourly rental rate for this membership status + glider.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive rules are ignored during rental calculations.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Membership Glider Rental Rule"
        verbose_name_plural = "Membership Glider Rental Rules"
        ordering = [
            "membership_status__sort_order",
            "membership_status__name",
            "glider__n_number",
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["membership_status", "glider"],
                name="uniq_membership_status_glider_rental_rule",
            )
        ]

    def __str__(self):
        return (
            f"{self.membership_status.name} / {self.glider}"
            f" (${self.hourly_rate_override:.2f}/hr)"
        )

    @classmethod
    def get_for_membership_status_and_glider(cls, membership_status_name, glider_id):
        """Return active status+glider override, if present."""
        if not membership_status_name or not glider_id:
            return None

        return (
            cls.objects.select_related("membership_status", "glider")
            .filter(
                membership_status__name=membership_status_name,
                glider_id=glider_id,
                is_active=True,
            )
            .first()
        )


class ChargeableItem(models.Model):
    """
    Catalog of purchasable items and service charges.

    Used for both merchandise (t-shirts, logbooks) and service charges
    (aerotow retrieves, instruction materials, etc.). Webmaster maintains
    the catalog; duty officers can add charges to members.

    Issue #66: Aerotow retrieve fees
    Issue #413: Miscellaneous charges
    """

    class UnitType(models.TextChoices):
        EACH = "each", "Each"
        HOUR = "hour", "Per Hour"

    name = models.CharField(
        max_length=100,
        help_text="Display name for the item (e.g., 'T-Shirt Large', 'Aerotow Retrieve')",
    )
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Unit price in dollars",
    )
    unit = models.CharField(
        max_length=10,
        choices=UnitType.choices,
        default=UnitType.EACH,
        help_text="Pricing unit - 'Each' for items, 'Per Hour' for time-based charges like retrieve tach time",
    )
    allows_decimal_quantity = models.BooleanField(
        default=False,
        help_text="Allow decimal quantities (e.g., 1.8 hours for tach time). Leave unchecked for whole-number items like t-shirts.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive items won't appear in the charge dropdown",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this item",
    )
    sort_order = models.PositiveIntegerField(
        default=100,
        help_text="Sort order for display (lower numbers appear first)",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Chargeable Item"
        verbose_name_plural = "Chargeable Items"
        ordering = ["sort_order", "name"]

    def __str__(self):
        unit_display = "/hour" if self.unit == self.UnitType.HOUR else ""
        return f"{self.name} (${self.price:.2f}{unit_display})"
