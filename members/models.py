"""Models for the members app, including the ``Member`` user model.

``Member`` is the project's ``AUTH_USER_MODEL``. Around it are the profile
models (biographies, emergency contacts, badges and badge awards, tags), the
role models (metadata for auth groups, role-assignment provenance rows and
their audit events), the kiosk token and access-log models, safety reports and
the visiting-pilot visit log. Membership applications are in
``members.models_applications``.

Saving a member does more than write the row. ``Member.save`` canonicalizes a
new or changed e-mail address and checks that no other account holds it. It
turns ``is_staff`` on for superusers and for some role flags. For a member who
is not a superuser it turns ``is_active`` off when the membership status is not
an active one, and turns it back on when a saved member's status changes from
a non-active to an active one, unless ``update_fields`` names ``is_active``.
When there is no profile photo it generates an identicon in default storage
and points ``profile_photo`` at it, except under ``settings.TESTING``. Last,
it reconciles the member's auth groups with the role flags and, after a status
change, calls ``reconcile_member`` from
``members.services.status_role_reconciliation``; this step runs at once when a
``members.role_audit`` actor scope is open and otherwise from
``transaction.on_commit``.

The role-assignment and audit-event models are append-only by design: their
``save`` methods and managers refuse ordinary updates, and audit events refuse
deletion as well. Manual role changes go through
``members.services.role_assignments``.

The receivers for these models are in ``members.signals``. They append an audit
event when a role-assignment row is created or deleted, log a warning when
``Member.groups`` is written outside the internal scope, and notify member
managers when an account is created with the visiting-pilot status while that
feature is enabled.
"""

import logging
import os
from datetime import date
from typing import Any, cast

from django.conf import settings
from django.contrib.auth.models import AbstractUser, Group
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import Q, Value
from django.db.models.functions import Lower, NullIf
from tinymce.models import HTMLField

from members.constants.locations import US_STATE_CHOICES
from members.constants.membership import MEMBERSHIP_STATUS_CHOICES
from members.email_identity import (
    EMAIL_WHITESPACE,
    TrimEmail,
    canonical_email,
    normalize_email,
    validate_email_available,
)
from utils.upload_entropy import (
    upload_badge_image,
    upload_biography,
    upload_profile_photo,
    upload_profile_photo_medium,
    upload_profile_photo_small,
)

from .managers import MemberManager
from .role_audit import get_actor, internal_group_write_scope

# Membership application models are in models_applications.py to avoid circular imports
from .utils.avatar_generator import generate_identicon

logger = logging.getLogger(__name__)


def _reconcile_saved_member(member_id, using):
    """Reconcile one member using the saved status on the same database."""
    from members.services.status_role_reconciliation import reconcile_member

    member = Member.objects.using(using).filter(pk=member_id).first()
    if member is not None:
        reconcile_member(member, using=using)


def get_membership_status_choices():
    """
    Get membership status choices dynamically from the MembershipStatus model.
    Falls back to hardcoded choices during migrations or if MembershipStatus doesn't exist.
    """
    try:
        from siteconfig.models import MembershipStatus

        return MembershipStatus.get_all_status_choices()
    except (ImportError, Exception):
        # Fallback to hardcoded choices during migrations or if table doesn't exist
        return MEMBERSHIP_STATUS_CHOICES


# Kept for migrations/0001_initial.py. New biography uploads use
# utils.upload_entropy.upload_biography and member-ID-based paths.
def biography_upload_path(instance, filename):
    return f"biography/{instance.member.username}/{filename}"


class Biography(models.Model):
    """A member's biography: optional HTML ``content`` and an optional image.

    Each member has at most one biography.
    """

    member = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    content = HTMLField(blank=True, null=True)
    uploaded_image = models.ImageField(
        upload_to=upload_biography, blank=True, null=True
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Biographies"

    def __str__(self):
        return f"Biography of {self.member.get_full_name()}"


class RoleMetadata(models.Model):
    """Stable, user-facing metadata for a Django authentication Group."""

    group = models.OneToOneField(
        Group,
        on_delete=models.CASCADE,
        related_name="role_metadata",
    )
    key = models.CharField(max_length=100, unique=True)
    display_name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    is_builtin = models.BooleanField(default=False)
    is_protected = models.BooleanField(default=False)
    is_system_managed = models.BooleanField(default=False)
    is_assignable = models.BooleanField(default=True)
    mailing_list_eligible = models.BooleanField(default=False)
    admin_access = models.BooleanField(
        default=False,
        help_text=(
            "Allow members with this role to enter and see the administrative "
            "site. This does not grant model or application permissions."
        ),
    )
    qualification_permission_bundle = models.BooleanField(
        default=False,
        help_text=(
            "Allow this Group to be selected as a permission bundle for a "
            "current member qualification."
        ),
    )
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ("sort_order", "display_name", "pk")

    def __str__(self):
        return self.display_name

    def clean(self):
        super().clean()
        if self.pk:
            using = self._state.db or router.db_for_read(type(self), instance=self)
            persisted_key = (
                type(self)
                .objects.using(using)
                .filter(pk=self.pk)
                .values_list("key", flat=True)
                .first()
            )
            if persisted_key is not None and persisted_key != self.key:
                raise ValidationError(
                    {"key": "Role keys are stable and cannot be changed."}
                )
        if self.qualification_permission_bundle and (
            self.is_protected or self.is_system_managed or self.is_builtin
        ):
            raise ValidationError(
                {
                    "qualification_permission_bundle": (
                        "Protected, system-managed, and built-in roles cannot "
                        "be qualification permission bundles."
                    )
                }
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class MemberRoleAssignmentQuerySet(models.QuerySet):
    """Require the provenance service for bulk mutations."""

    _ALLOWED_FK_CLEARS = {"actor"}

    def bulk_create(self, objs, *args, **kwargs):
        raise ValidationError(
            "Use set_manual_role() or the role-assignment service to create "
            "provenance rows."
        )

    def bulk_update(self, objs, fields, *args, **kwargs):
        raise ValidationError(
            "Role assignment provenance rows are immutable; use the "
            "role-assignment service."
        )

    def update(self, **kwargs):
        # Django's deletion collector clears ``SET_NULL`` foreign keys through
        # a queryset update.  Permit only that exact operation so deleting a
        # granting Member does not abort; provenance and timestamps stay fixed.
        if (
            kwargs
            and set(kwargs) <= self._ALLOWED_FK_CLEARS
            and all(value is None for value in kwargs.values())
        ):
            return super().update(**kwargs)
        raise ValidationError(
            "Role assignment provenance rows are immutable; use the "
            "role-assignment service."
        )


class MemberRoleAssignment(models.Model):
    """An auditable reason a member belongs to an auth Group."""

    SOURCE_CHOICES = (
        ("manual", "Manual"),
        ("status", "Status"),
        ("legacy", "Legacy role flag"),
    )

    member = models.ForeignKey(
        "Member", on_delete=models.CASCADE, related_name="role_assignments"
    )
    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name="member_role_assignments"
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    source_key = models.CharField(max_length=201)
    actor = models.ForeignKey(
        "Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="role_assignments_made",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = MemberRoleAssignmentQuerySet.as_manager()

    class Meta:
        default_permissions = ()
        # Keep the immutability guard on related-object and generic ORM access
        # too; ``_base_manager`` would otherwise bypass it.
        base_manager_name = "objects"
        constraints = [
            models.UniqueConstraint(
                fields=("member", "group", "source", "source_key"),
                name="unique_member_role_assignment_provenance",
            )
        ]

    def __str__(self):
        return f"{self.member} - {self.group} ({self.source}:{self.source_key})"

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValidationError(
                "Role assignment provenance rows are immutable; use the "
                "role-assignment service."
            )
        return super().save(*args, **kwargs)


class MemberRoleAssignmentEventQuerySet(models.QuerySet):
    """Keep ordinary bulk ORM APIs from bypassing event immutability."""

    _ALLOWED_FK_CLEARS = {"member", "group", "actor"}

    def update(self, **kwargs):
        # Django's deletion collector clears SET_NULL foreign keys through a
        # queryset update.  Permit only that exact operation; the snapshot
        # fields remain untouched and the event keeps its audit identity.
        if (
            kwargs
            and set(kwargs) <= self._ALLOWED_FK_CLEARS
            and all(value is None for value in kwargs.values())
        ):
            return super().update(**kwargs)
        raise ValidationError("Role assignment audit events are immutable.")

    def bulk_create(self, *args, **kwargs):
        raise ValidationError(
            "Role assignment audit events must be appended individually."
        )

    def delete(self):
        raise ValidationError("Role assignment audit events cannot be deleted.")


class MemberRoleAssignmentEvent(models.Model):
    """Append-only audit record for a provenance-aware role change.

    The nullable foreign keys are conveniences for navigating current rows;
    the snapshot fields are the audit record.  In particular, deleting a
    Group or assignment must not make the event lose the role's identity.
    Database administrators can still bypass model methods, so immutability
    here is an application-level guarantee rather than a database-admin one.
    The only bulk update allowed through the default/base manager is clearing
    the nullable convenience foreign keys, which Django's deletion collector
    needs for ``SET_NULL``; the snapshot fields remain immutable.
    """

    ACTION_CHOICES = (("grant", "Grant"), ("revoke", "Revoke"))

    member = models.ForeignKey(
        "Member",
        on_delete=models.SET_NULL,
        null=True,
        related_name="role_assignment_events",
    )
    member_id_snapshot = models.PositiveBigIntegerField()
    member_username = models.CharField(max_length=150)
    group = models.ForeignKey(
        Group,
        on_delete=models.SET_NULL,
        null=True,
        related_name="role_assignment_events",
    )
    group_id_snapshot = models.PositiveBigIntegerField()
    group_name = models.CharField(max_length=150)
    role_key = models.CharField(max_length=100, blank=True)
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        "Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="role_assignment_events_made",
    )
    actor_id_snapshot = models.PositiveBigIntegerField(null=True, blank=True)
    actor_username = models.CharField(max_length=150, blank=True)
    source = models.CharField(max_length=20)
    source_key = models.CharField(max_length=201)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        ordering = ("timestamp", "pk")
        # Make the guard apply through related-object and generic ORM access
        # too; ``_base_manager`` would otherwise be a plain Django manager.
        base_manager_name = "objects"

    objects = models.Manager.from_queryset(MemberRoleAssignmentEventQuerySet)()

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError("Role assignment audit events are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Role assignment audit events cannot be deleted.")

    def __str__(self):
        return f"{self.action} {self.member_id_snapshot} -> {self.group_name}"


class MemberTag(models.Model):
    """A permissionless, reusable label that may be assigned to members.

    This first slice intentionally supports only manually managed assignments.
    Template variables, audience resolution, aircraft-derived instances, and
    profile visibility are follow-up work and are not represented here.
    """

    key = models.CharField(
        max_length=100,
        unique=True,
        help_text="Stable identifier for this tag; changing it is discouraged.",
    )
    display_label = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    members = models.ManyToManyField(
        "Member",
        through="MemberTagAssignment",
        related_name="member_tags",
    )

    class Meta:
        ordering = ("sort_order", "display_label", "pk")
        default_permissions = ()

    def __str__(self):
        return self.display_label


####################################################
# Member model
####################################################
class Member(AbstractUser):
    """A club member, and the site's user account (``AUTH_USER_MODEL``).

    Extends Django's ``AbstractUser`` with the member's name details, contact
    and mailing address, SSA number, glider rating, membership status and the
    club role flags (``instructor``, ``towpilot``, ``duty_officer``,
    ``treasurer`` and so on).

    ``save()`` does more than store the row:

    - The e-mail address is canonicalised and checked for availability when
      it is new or changed, so ``save()`` itself can raise
      ``ValidationError``. ``member_unique_nonblank_email_ci`` enforces one
      account per non-blank address, ignoring case and surrounding
      whitespace. The SSA number has the same kind of constraint.
    - ``is_staff`` is forced on for superusers, and switched on for
      instructors, member managers, rostermeisters, webmasters, secretaries
      and treasurers. It is never switched off here.
    - ``is_active`` follows ``membership_status`` for everyone but
      superusers: a status that is not one of the active statuses (configured
      in ``siteconfig.MembershipStatus``) disables the account. Moving from
      an inactive to an active status re-enables the account, whatever
      disabled it, unless the save names ``is_active`` in ``update_fields``.
      Otherwise an active status never switches a disabled account back on.
    - A member with no ``profile_photo`` gets a generated identicon (skipped
      under ``settings.TESTING``). A failure to generate it is logged and
      does not fail the save.
    - The role flags that map to a Django group (see
      ``role_definitions.legacy_sync_group_names``, plus ``stats_monger``;
      not ``towpilot`` or the duty-officer flags) are reconciled into those
      groups through ``MemberRoleAssignment`` rows with ``source="legacy"``;
      groups held through any other assignment row, and groups no flag
      maps to, are left alone. When the member is new or the membership
      status changed, the status-driven roles are reconciled as well. Both
      run on commit, or immediately when an actor scope is set.

    ``public_notes`` is shown on the member profile page to active members;
    ``private_notes`` appears only in the Django admin and the member CSV
    import/export. ``contact_visibility`` holds the member's per-field
    share/hide choices (see ``members.utils.permissions``); ``redact_contact``
    is the older all-or-nothing flag, which is folded into
    ``contact_visibility`` when visibility is next evaluated.
    ``legacy_username`` links records imported from the old system. Badges
    earned are ``MemberBadge`` rows (``member.badges``).
    """

    objects = MemberManager()

    @classmethod
    def find_by_normalized_ssa(cls, number, exclude_pk=None):
        """Return the Member whose SSA member number matches ``number``.

        The comparison mirrors the ``member_unique_nonblank_ssa_member_number_ci``
        constraint: Unicode whitespace is trimmed and both sides are
        lowercased, so a stored ``" 1061 "`` matches ``"1061"`` (#1061
        review). Inactive and historical members are deliberately included:
        a caller checking availability must see every row the unique index
        protects. Returns None for blank input or no match.
        """
        number = (number or "").strip(EMAIL_WHITESPACE)
        if not number:
            return None
        queryset = cls.objects.alias(
            ssa_identity=Lower(TrimEmail("SSA_member_number"))
        ).filter(ssa_identity=number.lower())
        if exclude_pk is not None:
            queryset = queryset.exclude(pk=exclude_pk)
        # Unique per member, so the ordering only makes any legacy duplicate
        # rows deterministic.
        return queryset.order_by("pk").first()

    pilot_certificate_number = models.CharField(
        max_length=32,
        blank=True,
        null=True,
        help_text="FAA pilot certificate number (optional, but required for instructors giving instruction)",
    )
    private_glider_checkride_date = models.DateField(
        blank=True,
        null=True,
        help_text="Date member passed practical checkride for Private Pilot Glider.",
    )
    # Here are the legacy codes from the old database,
    # Legacy status codes:
    # M = Full Member
    # U = Student Member
    # Q = Family Member
    # F = Founding Member
    # H = Honorary Member
    # E = Introductory Member
    # C = SSEF Member (Scholarship)
    # I = Inactive
    # N = Non-Member
    # P = Probationary Member
    # T = Transient Member
    # A = FAST Member
    # S = Service Member

    membership_status = models.CharField(
        max_length=50,  # Increased length to accommodate longer status names
        choices=cast(Any, get_membership_status_choices),
        default="Non-Member",
        blank=True,
        null=True,
    )

    NAME_SUFFIX_CHOICES = [
        ("", "—"),  # blank default
        ("Jr.", "Jr."),
        ("Sr.", "Sr."),
        ("II", "II"),
        ("III", "III"),
        ("IV", "IV"),
        ("V", "V"),
    ]

    # Additional name-related fields
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="member_profile",
        null=True,
        blank=True,
    )
    middle_initial = models.CharField(max_length=2, blank=True, null=True)
    nickname = models.CharField(max_length=50, blank=True, null=True)
    name_suffix = models.CharField(
        max_length=10,
        choices=NAME_SUFFIX_CHOICES,
        blank=True,
        null=True,
    )

    # Additional contact information fields

    SSA_member_number = models.CharField(
        max_length=20, unique=True, blank=True, null=True
    )
    ssa_url = models.URLField(
        max_length=300,
        blank=True,
        null=True,
        help_text="Direct link to this member's SSA page for badges and achievements.",
    )
    legacy_username = models.CharField(
        max_length=50, unique=True, blank=True, null=True
    )
    phone = models.CharField(max_length=20, blank=True, null=True)
    mobile_phone = models.CharField(max_length=20, blank=True, null=True)
    country = models.CharField(max_length=2, blank=True, null=True, default="US")
    address = models.TextField(blank=True, null=True)
    city = models.CharField(max_length=50, blank=True, null=True)
    state_code = models.CharField(
        max_length=2, choices=US_STATE_CHOICES, blank=True, null=True
    )
    state_freeform = models.CharField(max_length=50, blank=True, null=True)
    zip_code = models.CharField(max_length=10, blank=True, null=True)
    profile_photo = models.ImageField(
        upload_to=upload_profile_photo, blank=True, null=True
    )
    # Thumbnail fields for efficient display in lists and navbars
    profile_photo_medium = models.ImageField(
        upload_to=upload_profile_photo_medium,
        blank=True,
        null=True,
        help_text="200x200 square thumbnail for profile views",
    )
    profile_photo_small = models.ImageField(
        upload_to=upload_profile_photo_small,
        blank=True,
        null=True,
        help_text="64x64 square thumbnail for navbar and lists",
    )
    GLIDER_RATING_CHOICES = [
        ("none", "None"),
        ("student", "Student"),
        ("sport", "Sport Pilot"),
        ("transition", "Transition"),
        ("private", "Private"),
        ("commercial", "Commercial"),
    ]
    glider_rating = models.CharField(
        max_length=10, choices=GLIDER_RATING_CHOICES, default="student"
    )

    instructor = models.BooleanField(default=False)
    stats_monger = models.BooleanField(
        default=False,
        db_column="is_stats_monger",
        help_text="Allows the member to export raw flight statistics CSV dumps.",
    )
    towpilot = models.BooleanField(default=False)
    duty_officer = models.BooleanField(default=False)
    assistant_duty_officer = models.BooleanField(default=False)
    secretary = models.BooleanField(default=False)
    treasurer = models.BooleanField(default=False)
    webmaster = models.BooleanField(default=False)
    director = models.BooleanField(default=False)
    member_manager = models.BooleanField(default=False)
    rostermeister = models.BooleanField(default=False)
    safety_officer = models.BooleanField(
        default=False,
        help_text="Safety Officer/Coach - receives safety reports from members",
    )

    joined_club = models.DateField(blank=True, null=True)
    emergency_contact = models.TextField(blank=True, null=True)
    home_club = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Home soaring club or organization for visiting pilots",
    )

    public_notes = HTMLField(blank=True, null=True)
    private_notes = HTMLField(blank=True, null=True)

    last_updated_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True
    )
    # When True, personal contact details are hidden from non-privileged viewers
    redact_contact = models.BooleanField(
        default=False,
        help_text="If set, personal contact details (address, phones, email, QR) are hidden from non-privileged viewers.",
    )
    contact_visibility = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-field contact sharing preferences: inherit, share, or hide.",
    )
    pending_email = models.EmailField(
        blank=True,
        default="",
        db_default="",
        help_text="Email address awaiting member confirmation.",
    )
    pending_email_requested_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="When the pending email confirmation was requested.",
    )

    @property
    def profile_image_url(self):
        from django.urls import reverse

        if self.profile_photo:
            # If it's a FieldFile, it has .url; if it's a str, build a URL
            if hasattr(self.profile_photo, "url"):
                return self.profile_photo.url  # type: ignore[attr-defined]
            # Fallback for string paths
            return f"{settings.MEDIA_URL}{self.profile_photo}"
        if not self.pk:
            return ""
        return reverse("pydenticon", kwargs={"member_id": self.pk})

    @property
    def profile_image_url_medium(self):
        """
        Return URL for medium (200x200) thumbnail.
        Falls back to full image if thumbnail not available, then pydenticon.
        """
        if self.profile_photo_medium:
            if hasattr(self.profile_photo_medium, "url"):
                return self.profile_photo_medium.url
            return f"{settings.MEDIA_URL}{self.profile_photo_medium}"
        # Fallback to full image
        return self.profile_image_url

    @property
    def profile_image_url_small(self):
        """
        Return URL for small (64x64) thumbnail.
        Falls back to medium, then full image, then pydenticon.
        """
        if self.profile_photo_small:
            if hasattr(self.profile_photo_small, "url"):
                return self.profile_photo_small.url
            return f"{settings.MEDIA_URL}{self.profile_photo_small}"
        # Fallback chain: medium -> full -> pydenticon
        if self.profile_photo_medium:
            return self.profile_image_url_medium
        return self.profile_image_url

    ##################################
    # full_display_name
    #
    # Return the member's display name for UI usage.
    # If a nickname exists, use it in place of the first name.
    # Example: 'Sam Gilbert' instead of 'Bret "Sam" Gilbert'
    #
    @property
    def full_display_name(self):
        if self.nickname:
            first = f"{self.nickname}"
        else:
            first = self.first_name

        name = f"{first} {self.middle_initial or ''} {self.last_name}".strip()

        if self.name_suffix:
            name = f"{name}, {self.name_suffix}"
        if self.membership_status == "Deceased":
            name += "†"
        return " ".join(name.split())  # Normalize spaces

    #################
    # is_active_member(self)
    # Returns True if the member's membership_status is in the configured active statuses.
    # Active statuses are configured via siteconfig.MembershipStatus in Django admin.
    # Used for filtering members in operational roles and UI.

    def is_active_member(self):
        """Check if this member has an active membership status.

        Active statuses are determined by siteconfig.MembershipStatus model.
        This uses the centralized helper from members.utils.membership.

        Returns:
            bool: True if member's status is in active statuses list.
        """
        from .utils.membership import get_active_membership_statuses

        return self.membership_status in get_active_membership_statuses()

    def _desired_group_names(self):
        names = []
        if self.rostermeister:
            names.append("Rostermeisters")
        if self.instructor:
            names.append("Instructor Admins")
        if self.member_manager:
            names.append("Member Managers")
        if self.webmaster:
            names.append("Webmasters")
        if self.secretary:
            names.append("Secretary")
        if self.treasurer:
            names.append("Treasurer")
        if self.director:
            names.append("Directors")
        if self.stats_monger:
            names.append("Stats Mongers")
        return names

    def _sync_groups(self, using=None):
        """Reconcile role-flag assignments without touching other grants."""
        if not self.pk:
            return
        using = (
            using or self._state.db or router.db_for_write(type(self), instance=self)
        )
        with transaction.atomic(using=using):
            # Save callbacks can run after a newer in-memory instance has
            # changed (and several callbacks can be queued in one request).
            # Lock and re-read the row so this reconciliation is serialized
            # with set_manual_role and always reflects committed values.
            locked_member = (
                type(self).objects.using(using).select_for_update().get(pk=self.pk)
            )
            from members.role_definitions import (
                LEGACY_SYNC_ROLES,
                OPERATIONAL_ACCESS_FLAGS,
            )

            group_ids = dict(
                RoleMetadata.objects.using(using).values_list("key", "group_id")
            )
            desired = {}
            for role in LEGACY_SYNC_ROLES:
                if not getattr(locked_member, role.legacy_flag):
                    continue
                group_id = group_ids.get(role.key)
                if group_id is None:
                    # Compatibility for databases predating role metadata.
                    group, _ = Group.objects.using(using).get_or_create(
                        name=role.group_name
                    )
                    group_id = group.pk
                desired[role.legacy_flag] = group_id
            if locked_member.stats_monger:
                group, _ = Group.objects.using(using).get_or_create(
                    name="Stats Mongers"
                )
                desired["stats_monger"] = group.pk
            for key, flag in OPERATIONAL_ACCESS_FLAGS.items():
                if key in group_ids and getattr(locked_member, flag):
                    desired[flag] = group_ids[key]

            for source_key, group_id in desired.items():
                MemberRoleAssignment.objects.using(using).get_or_create(
                    member=locked_member,
                    group_id=group_id,
                    source="legacy",
                    source_key=source_key,
                )

            stale = MemberRoleAssignment.objects.using(using).filter(
                member_id=locked_member.pk, source="legacy"
            )
            for assignment in stale.select_related("group"):
                if desired.get(assignment.source_key) == assignment.group_id:
                    continue
                assignment.delete(using=using)
                if (
                    not MemberRoleAssignment.objects.using(using)
                    .filter(member_id=locked_member.pk, group_id=assignment.group_id)
                    .exists()
                ):
                    with internal_group_write_scope():
                        locked_member.groups.db_manager(using).remove(assignment.group)

            # Existing and newly-created provenance rows must be reflected in
            # the M2M table, but this deliberately never replaces the member's groups.
            with internal_group_write_scope():
                locked_member.groups.db_manager(using).add(
                    *Group.objects.using(using)
                    .filter(member_role_assignments__member_id=locked_member.pk)
                    .distinct()
                )

    @classmethod
    def get_membership_status_choices(cls):
        """Get dynamic membership status choices for forms."""
        return get_membership_status_choices()

    def clean(self):
        original_email = self.email
        super().clean()
        members = type(self).objects.using(
            self._state.db or router.db_for_write(type(self), instance=self)
        )
        if self.pk and members.filter(pk=self.pk, email=original_email).exists():
            # Unrelated forms must not rewrite a historical address or invalidate tokens.
            self.email = original_email
            return
        self.email = normalize_email(self.email)

    def clean_fields(self, exclude=None):
        super().clean_fields(exclude=exclude)
        if not exclude or "email" not in exclude:
            validate_email_available(
                type(self).objects.using(
                    self._state.db or router.db_for_write(type(self), instance=self)
                ),
                self.email,
                exclude_pk=self.pk,
            )

    def save(self, *args, **kwargs):
        using = (
            kwargs.get("using")
            or self._state.db
            or router.db_for_write(type(self), instance=self)
        )
        update_fields = kwargs.get("update_fields")
        previous_email = None
        previous_status = None
        persisted_member = False
        if self.pk:
            persisted_member = (
                type(self).objects.using(using).filter(pk=self.pk).exists()
            )
            if persisted_member:
                previous_status, previous_email = (
                    type(self)
                    .objects.using(using)
                    .filter(pk=self.pk)
                    .values_list("membership_status", "email")
                    .get()
                )
        if (update_fields is None or "email" in update_fields) and (
            not persisted_member or self.email != previous_email
        ):
            self.email = canonical_email(self.email, using=using)
            validate_email_available(
                type(self).objects.using(using), self.email, exclude_pk=self.pk
            )
        status_changed = (
            not persisted_member and self._state.adding and self.membership_status
        ) or (
            persisted_member
            and previous_status != self.membership_status
            and (update_fields is None or "membership_status" in update_fields)
        )

        # 1) pre-save flags
        # Always allow superusers to access admin
        if self.is_superuser:
            self.is_staff = True
        else:
            # If is_staff has been explicitly set (for example in tests via
            # create_user(is_staff=True)), preserve that explicit value. Only
            # auto-derive is_staff when it is currently False.
            if not self.is_staff:
                # Grant staff status to instructors, member managers, rostermeisters, webmasters, secretaries, or treasurers
                self.is_staff = (
                    self.instructor
                    or self.member_manager
                    or self.rostermeister
                    or self.webmaster
                    or self.secretary
                    or self.treasurer
                )

        # 2) Sync is_active with membership status
        # An active membership cannot override an explicit account deactivation.
        # Inactive membership still always disables the Django account.
        if not self.is_superuser:  # Don't override superuser active status
            from members.utils.membership import get_active_membership_statuses

            active_statuses = get_active_membership_statuses()
            active_membership = self.membership_status in active_statuses
            if (
                status_changed
                and persisted_member
                and previous_status not in active_statuses
                and active_membership
                and (update_fields is None or "is_active" not in update_fields)
            ):
                # Restore accounts disabled by the previous membership status.
                # An explicit account-status update still wins.
                self.is_active = True
            self.is_active = self.is_active and active_membership
            if update_fields is not None and status_changed:
                kwargs["update_fields"] = set(update_fields) | {"is_active"}

        # 3) persist first so generated media can use the member's immutable PK
        super().save(*args, **kwargs)

        # 4) Generate an avatar only for members without a profile photo. Existing
        # generated avatars are migrated by copying their bytes, never regenerated.
        if not self.profile_photo and not (
            hasattr(settings, "TESTING") and settings.TESTING
        ):
            file_path = os.path.join(
                "generated_avatars", "by-member-id", f"profile_{self.pk}.png"
            )
            from django.core.files.storage import default_storage

            try:
                if not default_storage.exists(file_path):
                    generate_identicon(self.username, file_path)
            except Exception:
                # Avatar generation is ancillary to member creation. The member
                # remains usable and the avatar can be generated on a later save.
                logger.exception("Failed to generate avatar for member %s", self.pk)
            else:
                # Let DB errors propagate so transaction state is not silently
                # marked rollback-only under admin atomic blocks.
                updated = (
                    type(self)
                    .objects.filter(
                        Q(pk=self.pk)
                        & (Q(profile_photo__isnull=True) | Q(profile_photo=""))
                    )
                    .update(profile_photo=file_path)
                )
                if updated == 1:
                    self.profile_photo = file_path
                else:
                    # Preserve in-memory state when another writer set a photo
                    # concurrently between super().save() and this update.
                    self.profile_photo = (
                        type(self)
                        .objects.only("profile_photo")
                        .get(pk=self.pk)
                        .profile_photo
                    )

        def sync_roles():
            self._sync_groups(using=using)
            if status_changed:
                _reconcile_saved_member(self.pk, using)

        # Admin saves hold the member row lock and actor scope until both
        # reconciliations finish. A later writer cannot inherit this actor.
        if get_actor() is not None:
            sync_roles()
        else:
            transaction.on_commit(sync_roles, using=using)

    # Django treats each model's Meta as declarative options; inheriting
    # AbstractUser.Meta here could also inherit its abstract setting.
    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        verbose_name = "user"
        verbose_name_plural = "users"
        constraints = [
            models.UniqueConstraint(
                NullIf(Lower(TrimEmail("email")), Value("")),
                name="member_unique_nonblank_email_ci",
            ),
            # SSA numbers are matched case/whitespace-insensitively by
            # find_member_by_ssa_number() during application approval (#1061);
            # this constraint keeps concurrent writers from committing two
            # variants that differ only in case or surrounding whitespace.
            # The name deliberately contains "ssa_member_number" so the
            # IntegrityError backstop in models_applications still matches
            # database violation messages on both PostgreSQL and SQLite.
            models.UniqueConstraint(
                NullIf(Lower(TrimEmail("SSA_member_number")), Value("")),
                name="member_unique_nonblank_ssa_member_number_ci",
            ),
        ]
        permissions = [
            ("import_member", "Can import member profiles"),
        ]

    ##################################
    #  def __str__
    # Returns a readable name for the member, (the full display name)
    # Used in admin dropdowns and member selectors.

    def __str__(self):
        return self.full_display_name


class EmergencyContact(models.Model):
    """A member's optional emergency contact."""

    class PreferredContactMethod(models.TextChoices):
        HOME_PHONE = "home_phone", "Home phone"
        MOBILE_PHONE = "mobile_phone", "Mobile phone"
        EMAIL = "email", "Email"
        OTHER = "other", "Other"

    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="emergency_contacts"
    )
    name = models.CharField(max_length=200)
    relationship = models.CharField(max_length=100, blank=True)
    home_phone = models.CharField(max_length=20, blank=True)
    mobile_phone = models.CharField(max_length=20, blank=True)
    preferred_contact_method = models.CharField(
        max_length=20,
        choices=PreferredContactMethod.choices,
        blank=True,
    )
    preferred_contact_details = models.CharField(max_length=200, blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name} ({self.member})"


####################################################
# Badge model
####################################################
class Badge(models.Model):
    """A badge a member can earn, such as an SSA badge or a club award.

    ``parent_badge`` marks a badge as a leg of a larger one (for example
    Silver Duration as a leg of FAI Silver); the legs are reachable from the
    parent as ``legs``. A member who holds the parent is not listed under
    its legs on the badge board or on their profile. Only one level is
    recognised: a leg that has legs of its own does not hide them. Deleting
    a parent leaves its legs in place with no parent.

    Badges are listed in ``order``. Members are linked through
    ``MemberBadge``.
    """

    name = models.CharField(max_length=100, unique=True)
    image = models.ImageField(upload_to=upload_badge_image, blank=True, null=True)
    description = HTMLField(blank=True)
    order = models.PositiveIntegerField(default=0)
    parent_badge = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legs",
        help_text="Parent badge (e.g., FAI Silver for Silver Duration leg). "
        "When a member has earned the parent, legs are hidden on the badge board.",
    )

    class Meta:
        ordering = ["order"]

    def __str__(self):
        return self.name

    @property
    def is_leg(self):
        """Return True if this badge is a leg (has a parent badge)."""
        return self.parent_badge is not None


####################################################
# MemberBadge model
####################################################
class MemberBadge(models.Model):
    """A badge earned by a member.

    ``date_awarded`` is required. A member can hold a given badge only once
    (``member`` and ``badge`` are unique together).
    """

    member = models.ForeignKey(
        "Member", on_delete=models.CASCADE, related_name="badges"
    )
    badge = models.ForeignKey(Badge, on_delete=models.CASCADE)
    date_awarded = models.DateField()
    notes = models.TextField(blank=True)

    class Meta:
        unique_together = ("member", "badge")

    def __str__(self):
        return f"{self.member} - {self.badge.name}"


class MemberTagAssignment(models.Model):
    """Manual membership of a member in a permissionless :class:`MemberTag`."""

    tag = models.ForeignKey(
        MemberTag,
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="tag_assignments",
    )

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=("tag", "member"),
                name="unique_member_tag_assignment",
            )
        ]
        ordering = ("member__last_name", "member__first_name", "pk")

    def __str__(self):
        return f"{self.member} - {self.tag.display_label}"


####################################################
# KioskToken model
####################################################
class KioskToken(models.Model):
    """Token for passwordless kiosk device authentication (Issue #364).

    Lets a dedicated device such as the club laptop sign in as a role account
    (``user``) through a magic URL containing ``token``, which is generated on
    first save. The token is bound to the first device that uses it: a hash
    of the device's characteristics is stored in ``device_fingerprint``, and
    later sign-ins must present the same fingerprint. Clearing ``is_active``
    revokes the token for further sign-ins (a session already open is not
    ended); ``regenerate_token`` issues a new URL and clears the binding.

    ``landing_page`` is where the device is sent after signing in.
    """

    LANDING_PAGE_CHOICES = [
        ("logsheet:today", "Today's Logsheet"),
        ("logsheet:index", "All Logsheets"),
        ("duty_roster:my_duties", "Duty Roster"),
        ("members:member_list", "Member List"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="kiosk_tokens",
        help_text="The role account this token authenticates as",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        editable=False,
        help_text="Cryptographic token for magic URL (auto-generated, 64 chars = ~288 bits entropy from secrets.token_urlsafe(48))",
    )
    name = models.CharField(
        max_length=100,
        help_text="Human-readable name (e.g., 'Club Laptop', 'Field Tablet')",
    )
    device_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        null=True,
        help_text="SHA-256 hash of device characteristics (set on first use)",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Uncheck to immediately revoke this token",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(blank=True, null=True)
    last_used_ip = models.GenericIPAddressField(blank=True, null=True)
    landing_page = models.CharField(
        max_length=50,
        choices=LANDING_PAGE_CHOICES,
        default="logsheet:index",
        help_text="Page to redirect to after authentication",
    )
    notes = models.TextField(
        blank=True,
        help_text="Admin notes about this token/device",
    )

    class Meta:
        verbose_name = "Kiosk Token"
        verbose_name_plural = "Kiosk Tokens"
        ordering = ["-created_at"]

    def __str__(self):
        status = "Active" if self.is_active else "Revoked"
        return f"{self.name} ({status})"

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = self._generate_token()
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_token():
        """Generate a cryptographically secure token."""
        import secrets

        return secrets.token_urlsafe(48)

    def regenerate_token(self):
        """Generate a new token, invalidating the old URL."""
        self.token = self._generate_token()
        self.device_fingerprint = None  # Require re-binding
        self.save()
        return self.token

    def get_magic_url(self):
        """Return the magic URL for this token."""
        from django.urls import reverse

        return reverse("members:kiosk_login", kwargs={"token": self.token})

    def bind_device(self, fingerprint):
        """Bind this token to a specific device fingerprint."""
        self.device_fingerprint = fingerprint
        self.save(update_fields=["device_fingerprint"])

    def is_device_bound(self):
        """Check if token is bound to a device."""
        return bool(self.device_fingerprint)

    def should_allow_fingerprint(self, fingerprint):
        """
        Determine whether this token should be accepted for the given device
        fingerprint.

        Returns True if:
        - the token is not yet bound (first use; caller may bind the device), or
        - the stored fingerprint matches the provided fingerprint.
        """
        if not self.device_fingerprint:
            return True  # Not yet bound, will be bound on this request
        return self.device_fingerprint == fingerprint

    def validate_fingerprint(self, fingerprint):
        """
        Backwards-compatible wrapper for should_allow_fingerprint().

        This method historically both validated fingerprints for already-bound
        devices and allowed the first binding when no fingerprint was stored.
        New code should prefer should_allow_fingerprint() for clarity.

        DEPRECATED: Use should_allow_fingerprint() instead for clearer semantics.
        This method will be maintained for backwards compatibility but may be
        removed in a future major version.
        """
        return self.should_allow_fingerprint(fingerprint)

    def record_usage(self, ip_address=None):
        """Record that this token was used."""
        from django.utils import timezone

        self.last_used_at = timezone.now()
        if ip_address:
            self.last_used_ip = ip_address
        self.save(update_fields=["last_used_at", "last_used_ip"])


class KioskAccessLog(models.Model):
    """Audit log for kiosk token access attempts."""

    STATUS_CHOICES = [
        ("success", "Success"),
        ("invalid_token", "Invalid Token"),
        ("inactive_token", "Inactive Token"),
        ("fingerprint_mismatch", "Fingerprint Mismatch"),
        ("bound", "Device Bound"),
    ]

    kiosk_token = models.ForeignKey(
        KioskToken,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="access_logs",
    )
    token_value = models.CharField(
        max_length=64,
        help_text="Token value attempted (for failed lookups)",
    )
    timestamp = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True)
    device_fingerprint = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    details = models.TextField(blank=True)

    class Meta:
        verbose_name = "Kiosk Access Log"
        verbose_name_plural = "Kiosk Access Logs"
        ordering = ["-timestamp"]

    def __str__(self):
        return f"{self.timestamp} - {self.status}"


####################################################
# SafetyReport model
####################################################
class SafetyReport(models.Model):
    """Safety observation report submitted by club members.

    Members can report safety-related observations anonymously or with
    their identity attached. Reports are visible to safety officers
    for review and to facilitate club safety meetings.

    Added for Issue #554 (a safety report form open to any active member).
    """

    STATUS_CHOICES = [
        ("new", "New"),
        ("reviewed", "Reviewed"),
        ("in_progress", "In Progress"),
        ("resolved", "Resolved"),
        ("closed", "Closed"),
    ]

    # Who submitted the report (null if anonymous)
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="safety_reports_submitted",
        help_text="Member who submitted the report (null if anonymous)",
    )

    # Flag to indicate if report was submitted anonymously
    is_anonymous = models.BooleanField(
        default=False,
        help_text="If true, reporter identity is hidden from all viewers",
    )

    # The report content - rich text for detailed descriptions
    observation = HTMLField(
        help_text="What did you observe? Describe the safety concern in detail.",
    )

    # Optional: Date when the observation occurred
    observation_date = models.DateField(
        blank=True,
        null=True,
        help_text="Date when the observation occurred (optional)",
    )

    # Optional: Location where observation occurred
    location = models.CharField(
        max_length=200,
        blank=True,
        help_text="Location where the observation occurred (optional)",
    )

    # Tracking fields
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="new",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Safety officer who reviewed the report
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="safety_reports_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    # Safety officer notes (not visible to reporter)
    officer_notes = HTMLField(
        blank=True,
        null=True,
        help_text="Internal notes for safety officers (not visible to reporter)",
    )

    # Optional follow-up actions taken
    actions_taken = HTMLField(
        blank=True,
        null=True,
        help_text="Description of actions taken to address the concern",
    )

    class Meta:
        verbose_name = "Safety Report"
        verbose_name_plural = "Safety Reports"
        ordering = ["-created_at"]
        permissions = [
            ("access_safety_reports", "Can access safety reports"),
        ]

    def __str__(self):
        if self.is_anonymous:
            reporter_name = "Anonymous"
        elif self.reporter:
            reporter_name = self.reporter.get_full_name() or self.reporter.username
        else:
            reporter_name = "Unknown"
        return f"Safety Report #{self.pk} by {reporter_name} ({self.created_at.strftime('%Y-%m-%d')})"

    def get_reporter_display(self):
        """Return display name for reporter, respecting anonymity."""
        if self.is_anonymous:
            return "Anonymous"
        if self.reporter:
            return self.reporter.get_full_name() or self.reporter.username
        return "Unknown"


class VisitingPilotVisit(models.Model):
    """Log of each visiting-pilot check-in, used to enforce a per-year visit cap (Issue #1017)."""

    member = models.ForeignKey(
        "Member",
        on_delete=models.CASCADE,
        related_name="visiting_pilot_visits",
    )
    visit_date = models.DateField(default=date.today)
    logsheet = models.ForeignKey(
        "logsheet.Logsheet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="visiting_pilot_visits",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [("can_manage_visiting_pilots", "Can manage visiting pilots")]
        verbose_name = "Visiting Pilot Visit"
        verbose_name_plural = "Visiting Pilot Visits"
        ordering = ["-visit_date", "-created_at"]

    def __str__(self):
        return f"{self.member} - {self.visit_date}"

    @classmethod
    def visits_this_year(cls, member, year=None):
        """Count visiting-pilot check-ins for `member` in the given (or current) calendar year."""
        year = year or date.today().year
        return cls.objects.filter(member=member, visit_date__year=year).count()


# Import MembershipApplication model from separate file to keep models.py manageable
