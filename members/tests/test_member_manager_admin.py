"""Issue 1211: member administration authority is scoped to club responsibilities."""

import pytest
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.test import RequestFactory
from django.urls import reverse
from tablib import Dataset

from members.admin import MemberAdmin
from members.models import Member, MemberRoleAssignmentEvent, RoleMetadata
from members.resources import SafeMemberImportResource
from members.role_audit import actor_scope
from members.services.member_administration import CLUB_ROLES
from members.utils.membership import clear_active_membership_statuses_cache
from siteconfig.models import MembershipStatus, MembershipStatusRoleMapping

pytestmark = pytest.mark.django_db


@pytest.fixture
def manager():
    for name, active in (("Full Member", True), ("Inactive", False)):
        MembershipStatus.objects.get_or_create(
            name=name, defaults={"is_active": active}
        )
    clear_active_membership_statuses_cache()
    user = Member.objects.create_user(
        username="manager1211", membership_status="Full Member", member_manager=True
    )
    user._sync_groups()
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="members", codename="change_member"
        )
    )
    return user


@pytest.fixture
def target(manager):
    return Member.objects.create_user(
        username="ordinary1211", membership_status="Full Member"
    )


def edit(manager, target, **fields):
    request = RequestFactory().post("/admin/")
    request.user = manager
    model_admin = MemberAdmin(Member, admin.site)
    form_class = model_admin.get_form(request, target, change=True)
    data = {
        "username": target.username,
        "membership_status": target.membership_status,
        "date_joined_0": target.date_joined.strftime("%Y-%m-%d"),
        "date_joined_1": target.date_joined.strftime("%H:%M:%S"),
        "glider_rating": target.glider_rating,
        "contact_visibility_email": "inherit",
        "contact_visibility_phone": "inherit",
        "contact_visibility_address": "inherit",
        **fields,
    }
    form = form_class(data=data, instance=target)
    assert form.is_valid(), form.errors
    model_admin.save_model(request, form.save(commit=False), form, True)
    model_admin.save_related(request, form, [], True)


@pytest.mark.parametrize("role", sorted(CLUB_ROLES))
def test_grant_and_revoke(manager, target, role, django_capture_on_commit_callbacks):
    for enabled in (True, False):
        with django_capture_on_commit_callbacks(execute=True):
            edit(manager, target, **({role: "on"} if enabled else {}))
        target.refresh_from_db()
        assert getattr(target, role) is enabled
    if role in {"member_manager", "stats_monger"}:
        events = MemberRoleAssignmentEvent.objects.filter(
            member=target, source="legacy", source_key=role
        )
        assert list(events.values_list("actor_id", flat=True)) == [
            manager.pk,
            manager.pk,
        ]


def test_forged_platform_fields(manager, target):
    edit(
        manager,
        target,
        webmaster="on",
        is_staff="on",
        is_superuser="on",
        groups=["1"],
        user_permissions=["1"],
        first_name="Updated",
    )
    target.refresh_from_db()
    assert target.first_name == "Updated"
    assert not (target.webmaster or target.is_staff or target.is_superuser)
    assert not target.groups.exists() and not target.user_permissions.exists()


def test_protected_identity_and_reactivation(manager, target):
    target.webmaster = True
    target.membership_status = "Inactive"
    target.save()
    edit(
        manager,
        target,
        username="other",
        email="other@example.org",
        membership_status="Full Member",
        is_active="on",
    )
    dataset = Dataset(headers=["id", "username", "email"])
    dataset.append((str(target.pk), target.username, "changed@example.org"))
    result = SafeMemberImportResource().import_data(dataset, user=manager)
    assert result.has_validation_errors()
    target.refresh_from_db()
    assert not target.is_active and target.webmaster
    assert target.username == "ordinary1211" and not target.email


def change_status(client, target, status):
    return client.post(
        reverse("admin:members_member_changelist"),
        {
            "_save": "Save",
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-0-id": str(target.pk),
            "form-0-membership_status": status,
        },
    )


def test_status_transitions_and_self_protection(client, manager, target):
    client.force_login(manager)
    for status, active in (("Inactive", False), ("Full Member", True)):
        response = change_status(client, target, status)
        assert response.status_code == 302
        target.refresh_from_db()
        assert target.is_active is active and target.membership_status == status
    change_status(client, manager, "Inactive")
    manager.refresh_from_db()
    assert manager.is_active


def test_block_status_mapping_and_suspension(client, manager, target):
    client.force_login(manager)
    status = MembershipStatus.objects.create(name="Restricted status", is_active=True)
    group, _ = Group.objects.get_or_create(name="Webmasters")
    RoleMetadata.objects.get_or_create(
        group=group, defaults={"key": "webmasters", "display_name": group.name}
    )
    MembershipStatusRoleMapping.objects.create(membership_status=status, role=group)
    assert change_status(client, target, status.name).status_code == 200
    target.refresh_from_db()
    assert target.membership_status == "Full Member"
    target.is_active = False
    target.save()
    change_status(client, target, "Inactive")
    target.refresh_from_db()
    assert target.membership_status == "Full Member" and not target.is_active


def test_bulk_rejects_entire_selection(client, manager, target):
    client.force_login(manager)
    url = reverse("admin:members_member_changelist")
    for selected, active in (([manager.pk, target.pk], True), ([target.pk], False)):
        response = client.post(
            url, {"action": "mark_inactive", "_selected_action": selected}
        )
        assert response.status_code == 302
        target.refresh_from_db()
        assert target.is_active is active


def test_no_restoring_account_snapshots(manager, target):
    from django.core.exceptions import PermissionDenied

    request = RequestFactory().post("/admin/")
    request.user = manager
    model_admin = MemberAdmin(Member, admin.site)
    with pytest.raises(PermissionDenied):
        model_admin.revision_view(request, str(target.pk), "1")
    with pytest.raises(PermissionDenied):
        model_admin.recover_view(request, "1")


def test_status_role_audit_and_independent_grant(
    client, manager, target, django_capture_on_commit_callbacks
):
    from members.models import MemberRoleAssignment
    from members.services.role_assignments import set_manual_role

    group, _ = Group.objects.get_or_create(name="Secretary")
    RoleMetadata.objects.get_or_create(
        group=group, defaults={"key": "secretary", "display_name": group.name}
    )
    status = MembershipStatus.objects.create(name="Club Secretary", is_active=True)
    MembershipStatusRoleMapping.objects.create(membership_status=status, role=group)
    admin_user = Member.objects.create_user(username="admin1211", is_superuser=True)
    set_manual_role(target, group, enabled=True, actor=admin_user)
    client.force_login(manager)
    for name in (status.name, "Full Member"):
        with django_capture_on_commit_callbacks(execute=True):
            assert change_status(client, target, name).status_code == 302
    events = MemberRoleAssignmentEvent.objects.filter(
        member=target, source="status", group=group
    )
    assert list(events.values_list("actor_id", flat=True)) == [manager.pk, manager.pk]
    assert target.groups.filter(pk=group.pk).exists()
    assert list(
        MemberRoleAssignment.objects.filter(member=target, group=group).values_list(
            "source", flat=True
        )
    ) == ["manual"]


def test_manager_cannot_assign_own_roles(manager):
    edit(manager, manager, instructor="on", stats_monger="on")
    manager.refresh_from_db()
    assert (
        manager.member_manager and not manager.instructor and not manager.stats_monger
    )


def test_group_authority_and_generic_editor(manager, target):
    manager.member_manager = False
    manager.save()
    manager._sync_groups()
    edit(manager, target, membership_status="Inactive", secretary="on")
    target.refresh_from_db()
    assert target.is_active and not target.secretary
    group, _ = Group.objects.get_or_create(name="Member Managers")
    manager.groups.add(group)
    edit(manager, target, membership_status="Inactive", secretary="on")
    target.refresh_from_db()
    assert not target.is_active and target.secretary


def test_disabled_staff_cannot_be_reactivated(manager, target):
    target.is_staff = True
    target.membership_status = "Inactive"
    target.save()
    edit(manager, target, membership_status="Full Member", instructor="on")
    target.refresh_from_db()
    assert not target.is_active and not target.instructor


def test_bulk_superuser_deactivation_disables_login(client, manager, target):
    manager.is_superuser = True
    manager.save()
    target.is_superuser = True
    target.save()
    client.force_login(manager)
    response = client.post(
        reverse("admin:members_member_changelist"),
        {"action": "mark_inactive", "_selected_action": [target.pk]},
    )
    assert response.status_code == 302
    target.refresh_from_db()
    assert not target.is_active and target.membership_status == "Inactive"


def test_conflicting_legacy_group_cannot_grant_webmaster(manager, target):
    from django.core.exceptions import ValidationError

    from members.services.member_administration import validate_changes

    group, _ = Group.objects.get_or_create(name="Stats Mongers")
    metadata, _ = RoleMetadata.objects.get_or_create(
        key="webmasters", defaults={"group": group, "display_name": "Webmasters"}
    )
    metadata.group = group
    metadata.save()
    with pytest.raises(ValidationError, match="conflicts"):
        validate_changes(manager, target, {"stats_monger": True})


def test_attribution_is_recorded_before_next_admin_save(manager, target):
    other = Member.objects.create_user(
        username="second-manager", is_superuser=True, membership_status="Full Member"
    )
    # Both saves happen before on_commit callbacks are released.
    edit(manager, target, instructor="on")
    events = MemberRoleAssignmentEvent.objects.filter(
        member=target, source="legacy", action="grant"
    )
    assert events.get(source_key="instructor").actor_id == manager.pk

    with actor_scope(other):
        target.secretary = True
        target.save(update_fields=["secretary"])
    assert events.get(source_key="secretary").actor_id == other.pk
    assert events.get(source_key="instructor").actor_id == manager.pk


def test_profile_csv_preserves_protected_alias(manager, target):
    target.webmaster = True
    target.legacy_username = "historical"
    target.SSA_member_number = "121132"
    target.save()
    dataset = Dataset(headers=["id", "username", "first_name"])
    dataset.append((str(target.pk), target.username, "Updated"))
    result = SafeMemberImportResource().import_data(dataset, user=manager)
    assert not result.has_errors() and not result.has_validation_errors()
    target.refresh_from_db()
    assert target.first_name == "Updated"
    assert target.legacy_username == "historical"
    assert target.SSA_member_number == "121132"

    dataset = Dataset(headers=["id", "legacy_username"])
    dataset.append((str(target.pk), ""))
    result = SafeMemberImportResource().import_data(dataset, user=manager)
    assert result.has_validation_errors()
    target.refresh_from_db()
    assert target.legacy_username == "historical"


def test_metadata_backed_stats_monger_grant_and_revoke(manager, target):
    group, _ = Group.objects.get_or_create(name="Stats Mongers")
    RoleMetadata.objects.create(
        group=group, key="stats_mongers", display_name=group.name
    )
    for enabled in (True, False):
        edit(manager, target, **({"stats_monger": "on"} if enabled else {}))
        target.refresh_from_db()
        assert target.stats_monger is enabled
        assert target.groups.filter(pk=group.pk).exists() is enabled


def test_superuser_changelist_status_grant_is_not_manual(client, manager, target):
    from members.models import MemberRoleAssignment

    manager.is_superuser = True
    manager.save()
    client.force_login(manager)
    group = Group.objects.create(name="Status only 1213")
    RoleMetadata.objects.create(
        group=group, key="status_only_1213", display_name=group.name
    )
    status = MembershipStatus.objects.create(name="Status only 1213", is_active=True)
    MembershipStatusRoleMapping.objects.create(membership_status=status, role=group)
    assert change_status(client, target, status.name).status_code == 302
    assignments = MemberRoleAssignment.objects.filter(member=target, group=group)
    assert assignments.get().source == "status"
    assert change_status(client, target, "Full Member").status_code == 302
    assert not assignments.exists()


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize(
    ("username", "email"),
    [
        ("LegacyPilot", "legacy@example.org"),
        ("legacy.pilot", "  LegacyPilot@example.org  "),
    ],
)
def test_profile_only_import_preserves_historical_identity(
    manager, target, protected, username, email
):
    # Simulate records predating normalization on Member.save().
    Member.objects.filter(pk=target.pk).update(
        username=username, email=email, webmaster=protected
    )
    dataset = Dataset(headers=["id", "first_name"])
    dataset.append((str(target.pk), "Updated"))
    result = SafeMemberImportResource().import_data(dataset, user=manager)
    assert not result.has_errors() and not result.has_validation_errors()
    target.refresh_from_db()
    assert target.first_name == "Updated"
    assert target.username == username
    assert target.email == email


@pytest.mark.parametrize("extra", ["permission", "source"])
def test_delegated_operational_authority_is_protected(target, extra):
    from members.services.member_administration import has_protected_authority

    target.duty_officer = True
    target.save()
    target._sync_groups()
    group = target.groups.get(role_metadata__key="duty_officers")
    assert not has_protected_authority(target)
    if extra == "permission":
        group.permissions.add(
            Permission.objects.get(
                content_type__app_label="members", codename="change_member"
            )
        )
    else:
        target.role_assignments.create(group=group, source="manual", source_key="extra")
    assert has_protected_authority(target)


def test_renamed_role_allows_manager_edits(manager, target):
    from members.services.member_administration import validate_changes

    Group.objects.filter(role_metadata__key="directors").update(name="Club Board")
    validate_changes(manager, target, {"director": True})


@pytest.mark.parametrize(
    ("role_key", "flag"),
    [("duty_officers", "duty_officer"), ("towpilots", "towpilot")],
)
def test_manager_cannot_assign_operational_group_with_extra_authority(
    client, manager, target, role_key, flag
):
    group = Group.objects.get(role_metadata__key=role_key)
    group.permissions.add(
        Permission.objects.get(
            content_type__app_label="members", codename="change_member"
        )
    )
    client.force_login(manager)
    url = reverse("admin:members_member_change", args=[target.pk])
    page = client.get(url)
    assert page.status_code == 200
    data = {
        "username": target.username,
        "membership_status": target.membership_status,
        "glider_rating": target.glider_rating,
        "date_joined_0": target.date_joined.strftime("%Y-%m-%d"),
        "date_joined_1": target.date_joined.strftime("%H:%M:%S"),
        "contact_visibility_email": "inherit",
        "contact_visibility_phone": "inherit",
        "contact_visibility_address": "inherit",
        flag: "on",
        "_save": "Save",
    }
    for inline in page.context["inline_admin_formsets"]:
        prefix = inline.formset.prefix
        data[f"{prefix}-TOTAL_FORMS"] = 0
        data[f"{prefix}-INITIAL_FORMS"] = 0

    response = client.post(url, data)

    assert response.status_code == 200
    form = response.context["adminform"].form
    assert form.non_field_errors() == [
        "This operational role requires superuser review."
    ]
    target.refresh_from_db()
    assert not getattr(target, flag)
    assert not target.groups.filter(pk=group.pk).exists()
    assert not target.role_assignments.filter(group=group).exists()


def test_manager_cannot_attach_unreconciled_protected_role(manager, target):
    group = Group.objects.get(role_metadata__key="duty_officers")
    group.permissions.add(
        Permission.objects.get(
            content_type__app_label="members", codename="change_member"
        )
    )
    Member.objects.filter(pk=target.pk).update(duty_officer=True)
    target.refresh_from_db()
    assert not target.groups.filter(pk=group.pk).exists()

    with pytest.raises(AssertionError, match="requires superuser review"):
        edit(manager, target, first_name="Updated", duty_officer="on")

    target.refresh_from_db()
    assert target.first_name != "Updated"
    assert not target.groups.filter(pk=group.pk).exists()
    assert not target.role_assignments.filter(group=group).exists()
