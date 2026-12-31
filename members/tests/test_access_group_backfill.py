"""Exercise the data migrations with existing accounts, including reapplication."""

from importlib import import_module
from types import SimpleNamespace

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from members.models import Member
from members.services.member_administration import has_protected_authority


@pytest.mark.django_db
def test_access_group_backfill_preserves_existing_workflows():
    apps = MigrationExecutor(connection).loader.project_state().apps
    editor = SimpleNamespace(connection=connection)
    role = apps.get_model("members", "RoleMetadata")
    group = apps.get_model("auth", "Group")
    # Simulate the pre-upgrade registry inside the rollback-only test transaction.
    for key in (
        "towpilots",
        "duty_officers",
        "assistant_duty_officers",
        "visiting_pilot_managers",
        "written_test_administrators",
    ):
        row = role.objects.get(key=key)
        group.objects.filter(pk=row.group_id).update(name=f"reserved-{key}")
        role.objects.filter(pk=row.pk).update(key=f"reserved_{key}")

    webmaster = Member.objects.create_user(username="existing-webmaster")
    Member.objects.filter(pk=webmaster.pk).update(webmaster=True, is_active=True)
    webmaster.refresh_from_db()
    assert not webmaster.groups.exists()
    cfi, _ = group.objects.get_or_create(name="Chief Flight Instructor")
    staff = Member.objects.create_user(username="existing-staff", is_staff=True)
    duty = Member.objects.create_user(username="existing-do", duty_officer=True)
    Member.objects.filter(pk=staff.pk).update(is_staff=True, is_active=True)
    Member.objects.filter(pk=duty.pk).update(is_staff=False, is_active=True)
    staff.refresh_from_db()
    duty.refresh_from_db()
    for _ in range(2):
        import_module(
            "members.migrations.0063_operational_access_groups"
        ).seed_access_groups(apps, editor)
        import_module(
            "knowledgetest.migrations.0015_backfill_written_test_admin_grants"
        ).backfill_grants(apps, editor)
        import_module(
            "logsheet.migrations.0050_maintenance_oil_and_operational_permissions"
        ).grant_permissions(apps, editor)

    assert cfi.permissions.filter(codename="can_manage_test_presets").exists()
    assert not cfi.permissions.filter(codename="can_delete_test_presets").exists()
    assert webmaster.has_perm("logsheet.can_manage_maintenance_deadlines")
    assert webmaster.has_perm("logsheet.can_manage_oil_changes")
    assert webmaster.has_perm("knowledgetest.can_manage_question_bank")
    assert webmaster.has_perm("knowledgetest.can_manage_test_presets")
    assert (
        webmaster.role_assignments.filter(
            source="legacy", source_key="webmaster"
        ).count()
        == 1
    )
    assert staff.has_perm("members.can_manage_visiting_pilots")
    assert staff.has_perm("knowledgetest.view_recent_written_tests")
    assert not staff.has_perm("knowledgetest.can_manage_question_bank")
    assert not staff.has_perm("knowledgetest.can_manage_test_presets")
    assert not has_protected_authority(staff)
    assert staff.role_assignments.filter(source_key="migration").count() == 2
    assert duty.has_perm("members.can_manage_visiting_pilots")
    assert duty.has_perm("logsheet.can_issue_commercial_tickets")
    assert duty.has_perm("logsheet.add_membercharge")
    assert not duty.has_perm("knowledgetest.view_recent_written_tests")
    Member.objects.filter(pk=duty.pk).update(duty_officer=False)
    duty._sync_groups()
    assert not Member.objects.get(pk=duty.pk).has_perm(
        "logsheet.can_issue_commercial_tickets"
    )


@pytest.mark.django_db
def test_written_test_grant_backfill_reports_reserved_role_key():
    apps = MigrationExecutor(connection).loader.project_state().apps
    role = apps.get_model("members", "RoleMetadata")
    group = apps.get_model("auth", "Group")
    written_test_role = role.objects.get(key="written_test_administrators")
    group.objects.filter(pk=written_test_role.group_id).update(
        name="Club's Custom Role"
    )
    role.objects.filter(pk=written_test_role.pk).update(is_builtin=False)
    migration = import_module(
        "knowledgetest.migrations.0015_backfill_written_test_admin_grants"
    )

    with pytest.raises(
        RuntimeError, match="existing role key written_test_administrators"
    ):
        migration.backfill_grants(apps, SimpleNamespace(connection=connection))

    assert not group.objects.filter(name="Written Test Administrators").exists()
