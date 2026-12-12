"""Interactive member administration policy, independent of CSV field selection."""

from copy import copy

from django.core.exceptions import ValidationError
from django.db.models import Q

from members.models import RoleMetadata
from members.role_definitions import CANONICAL_ROLES, legacy_sync_group_names
from members.services.status_role_reconciliation import plan
from members.utils.membership import get_active_membership_statuses

CLUB_ROLES = frozenset(
    {
        "instructor",
        "towpilot",
        "duty_officer",
        "assistant_duty_officer",
        "director",
        "secretary",
        "treasurer",
        "rostermeister",
        "safety_officer",
        "member_manager",
        "stats_monger",
    }
)
MANAGED_FIELDS = CLUB_ROLES | {"membership_status"}
ACCOUNT_FIELDS = frozenset(
    {
        "is_active",
        "is_staff",
        "is_superuser",
        "groups",
        "user_permissions",
        "webmaster",
        "password",
    }
)
IDENTITY_FIELDS = frozenset({"username", "email", "legacy_username"})
CLUB_GROUPS = {
    role.key: role.group_name
    for role in CANONICAL_ROLES
    if role.legacy_flag in CLUB_ROLES
} | {"stats_mongers": "Stats Mongers"}


def can_manage_members(actor):
    return actor.is_active and (
        actor.is_superuser
        or (
            actor.has_perm("members.change_member")
            and (
                actor.member_manager
                or actor.groups.filter(
                    Q(role_metadata__key="member_managers")
                    | Q(name="Member Managers", role_metadata__isnull=True)
                ).exists()
            )
        )
    )


def has_protected_authority(member):
    """Accounts with authority beyond the managed club roles."""
    return (
        member.is_superuser
        or member.webmaster
        or (member.is_staff and not member.is_active)
        or member.groups.exclude(
            Q(role_metadata__key__in=CLUB_GROUPS)
            | Q(
                role_metadata__isnull=True,
                name__in=CLUB_GROUPS.values(),
            )
        ).exists()
        or member.groups.filter(name="Webmasters").exists()
        or member.user_permissions.exists()
    )


def protected_identity(member):
    return (
        member.is_staff
        or any(getattr(member, field) for field in CLUB_ROLES)
        or member.is_superuser
        or member.webmaster
        or member.user_permissions.exists()
        or member.groups.exists()
    )


def restricted_fields(actor, member):
    if actor.is_superuser:
        return frozenset()
    fields = ACCOUNT_FIELDS
    if (
        actor.pk == member.pk
        or not can_manage_members(actor)
        or has_protected_authority(member)
    ):
        fields |= MANAGED_FIELDS
    if protected_identity(member):
        fields |= IDENTITY_FIELDS
    return fields


def validate_role_groups(member, changes):
    """Legacy sync uses Group names. Refuse ambiguous names or renamed roles."""
    flags = legacy_sync_group_names()
    flags["Stats Mongers"] = "stats_monger"
    names = {
        name
        for name, flag in flags.items()
        if flag in CLUB_ROLES and changes.get(flag, getattr(member, flag))
    }
    if not names:
        return
    keys = {key for key, name in CLUB_GROUPS.items() if name in names}
    metadata = (
        RoleMetadata.objects.using(member._state.db)
        .filter(Q(group__name__in=names) | Q(key__in=keys))
        .values_list("key", "group__name")
    )
    if any(CLUB_GROUPS.get(key) != name for key, name in metadata):
        raise ValidationError(
            "A club role conflicts with its configured group. Contact a superuser."
        )


def validate_changes(actor, member, changes):
    """Validate proposed values against the persisted account before saving."""
    if actor.is_superuser:
        return
    if restricted_fields(actor, member).intersection(changes):
        raise ValidationError("You cannot change these account fields.")
    validate_role_groups(member, changes)
    if "membership_status" not in changes:
        return
    # An inactive account with active membership was disabled independently.
    # Do not allow a trip through an inactive status to clear that suspension.
    if (
        not member.is_active
        and member.membership_status in get_active_membership_statuses()
    ):
        raise ValidationError("A disabled account requires superuser review.")
    proposed = copy(member)
    proposed.membership_status = changes["membership_status"]
    transition = plan(proposed)
    targets = (*transition.grants, *transition.revokes)
    names = dict(
        RoleMetadata.objects.using(member._state.db)
        .filter(group_id__in=[target.group_id for target in targets])
        .values_list("group_id", "group__name")
    )
    if not transition.can_apply or any(
        target.role_key not in CLUB_GROUPS
        or names.get(target.group_id) != CLUB_GROUPS[target.role_key]
        for target in targets
    ):
        raise ValidationError("This membership status requires superuser review.")


def validate_new_member(member):
    """Adding an account must not implicitly assign a mapped role."""
    from siteconfig.models import MembershipStatusRoleMapping

    if (
        MembershipStatusRoleMapping.objects.using(member._state.db)
        .filter(
            membership_status__name=member.membership_status,
            membership_status__is_active=True,
            enabled=True,
        )
        .exists()
    ):
        raise ValidationError(
            "The default membership status grants roles. Contact a superuser."
        )
