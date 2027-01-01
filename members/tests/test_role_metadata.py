from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps as django_apps
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from members.authorization import has_role_admin_access
from members.models import Member, RoleMetadata
from siteconfig.models import MailingListCriterion

role_metadata_migration = import_module("members.migrations.0034_role_metadata")

CANONICAL_ROLES = {
    "Instructor Admins": "instructor_admins",
    "Webmasters": "webmasters",
    "Member Managers": "member_managers",
    "Rostermeisters": "rostermeisters",
    "Secretary": "secretary",
    "Treasurer": "treasurer",
}

CANONICAL_MAILING_LIST_CRITERIA = {
    "Instructor Admins": MailingListCriterion.INSTRUCTOR,
    "Webmasters": MailingListCriterion.WEBMASTER,
    "Member Managers": MailingListCriterion.MEMBER_MANAGER,
    "Rostermeisters": MailingListCriterion.ROSTERMEISTER,
    "Secretary": MailingListCriterion.SECRETARY,
    "Treasurer": MailingListCriterion.TREASURER,
}


class _FakeQuerySet(list):
    def using(self, _alias):
        return self

    def filter(self, **filters):
        return _FakeQuerySet(
            item
            for item in self
            if all(getattr(item, field) == value for field, value in filters.items())
        )

    def order_by(self, _field):
        return _FakeQuerySet(sorted(self, key=lambda item: item.pk))

    def first(self):
        return self[0] if self else None


class _FakeManager(_FakeQuerySet):
    pass


def _fake_migration_apps(groups, metadata=()):
    group_model = SimpleNamespace(objects=_FakeManager(groups))
    metadata_model = SimpleNamespace(objects=_FakeManager(metadata))

    def get_model(app_label, model_name):
        if (app_label, model_name) == ("auth", "Group"):
            return group_model
        if (app_label, model_name) == ("members", "RoleMetadata"):
            return metadata_model
        raise AssertionError((app_label, model_name))

    return SimpleNamespace(get_model=get_model)


def _fake_schema_editor():
    return SimpleNamespace(connection=SimpleNamespace(alias="default"))


def _fake_canonical_groups():
    return [
        SimpleNamespace(pk=index, name=name)
        for index, name in enumerate(CANONICAL_ROLES, start=1)
    ]


def _ensure_current_canonical_role_metadata():
    """Restore migration-seeded rows after a transaction test flushes them."""
    for group_name in CANONICAL_ROLES:
        Group.objects.get_or_create(name=group_name)
    role_metadata_migration.seed_canonical_role_metadata(
        django_apps, SimpleNamespace(connection=connection)
    )
    RoleMetadata.objects.filter(key__in=CANONICAL_ROLES.values()).update(
        admin_access=True
    )


def test_metadata_seed_fails_for_missing_canonical_group():
    groups = _fake_canonical_groups()[:-1]

    with pytest.raises(RuntimeError, match="Treasurer.*missing"):
        role_metadata_migration.seed_canonical_role_metadata(
            _fake_migration_apps(groups), _fake_schema_editor()
        )


def test_metadata_seed_fails_for_duplicate_canonical_group():
    groups = _fake_canonical_groups()
    groups.append(SimpleNamespace(pk=99, name="Treasurer"))

    with pytest.raises(RuntimeError, match="Treasurer.*duplicate"):
        role_metadata_migration.seed_canonical_role_metadata(
            _fake_migration_apps(groups), _fake_schema_editor()
        )


def test_metadata_seed_fails_for_stable_key_collision():
    collision = SimpleNamespace(pk=101, group_id=999, key="instructor_admins")

    with pytest.raises(RuntimeError, match="instructor_admins.*already used"):
        role_metadata_migration.seed_canonical_role_metadata(
            _fake_migration_apps(_fake_canonical_groups(), [collision]),
            _fake_schema_editor(),
        )


@pytest.mark.django_db
def test_canonical_groups_have_stable_role_metadata():
    # A preceding transaction=True migration test can flush data migrations
    # without changing the recorded schema state.  Re-establish the same
    # migration output so this test does not depend on file order.
    _ensure_current_canonical_role_metadata()
    metadata = (
        RoleMetadata.objects.select_related("group")
        .filter(key__in=CANONICAL_ROLES.values())
        .order_by("sort_order")
    )

    assert metadata.count() == len(CANONICAL_ROLES)
    assert [(item.group.name, item.key) for item in metadata] == list(
        CANONICAL_ROLES.items()
    )
    assert all(item.display_name == item.group.name for item in metadata)
    assert all(item.is_builtin for item in metadata)
    assert all(item.is_protected for item in metadata)
    assert all(item.is_system_managed for item in metadata)
    assert all(item.is_assignable for item in metadata)
    assert all(item.mailing_list_eligible for item in metadata)
    assert all(item.admin_access for item in metadata)
    assert set(CANONICAL_MAILING_LIST_CRITERIA.values()) == {
        criterion.value for criterion in MailingListCriterion
    } - {
        MailingListCriterion.ACTIVE_MEMBER,
        MailingListCriterion.TOWPILOT,
        MailingListCriterion.DUTY_OFFICER,
        MailingListCriterion.ASSISTANT_DUTY_OFFICER,
        MailingListCriterion.DIRECTOR,
        MailingListCriterion.SAFETY_OFFICER,
        MailingListCriterion.PRIVATE_GLIDER_OWNER,
    }


@pytest.mark.django_db
def test_role_metadata_is_one_to_one_and_key_is_unique():
    group = Group.objects.create(name="Custom role")
    metadata = RoleMetadata.objects.create(
        group=group,
        key="custom_role",
        display_name="Custom role",
    )

    assert group.role_metadata == metadata
    with pytest.raises(ValidationError):
        RoleMetadata.objects.create(
            group=group,
            key="another_custom_role",
            display_name="Another custom role",
        )
    with pytest.raises(ValidationError):
        RoleMetadata.objects.create(
            group=Group.objects.create(name="Another role"),
            key="custom_role",
            display_name="Another custom role",
        )
    group.delete()
    assert not RoleMetadata.objects.filter(pk=metadata.pk).exists()


@pytest.mark.django_db
def test_admin_access_is_explicit_and_separate_from_role_permissions():
    member = Member.objects.create_user(username="role-admin-access")
    group = Group.objects.create(name="Admin-capable role")
    metadata = RoleMetadata.objects.create(
        group=group,
        key="admin_capable_role",
        display_name="Admin-capable role",
        admin_access=True,
    )

    member.groups.add(group)
    Member.objects.filter(pk=member.pk).update(is_active=True)
    member.refresh_from_db()

    assert metadata.admin_access is True
    assert has_role_admin_access(member) is True


@pytest.mark.django_db
def test_custom_roles_do_not_get_admin_access_by_default():
    member = Member.objects.create_user(username="non-admin-role")
    group = Group.objects.create(name="Non-admin role")
    RoleMetadata.objects.create(
        group=group,
        key="non_admin_role",
        display_name="Non-admin role",
    )

    member.groups.add(group)

    assert has_role_admin_access(member) is False


@pytest.mark.django_db(transaction=True)
def test_metadata_migration_preserves_groups_memberships_and_permissions():
    """0034 only adds metadata; it must not rewrite existing Group state."""
    executor = MigrationExecutor(connection)
    original_leaf_targets = executor.loader.graph.leaf_nodes()
    before = ("members", "0033_member_manager_emergency_contact_permissions")
    after = ("members", "0034_role_metadata")

    try:
        # Rewinding through 0034 drops role metadata but preserves auth groups.
        # Keep later built-ins outside the historical registry so restoring the
        # leaf migrations cannot mistake them for tenant-created name collisions.
        for role in RoleMetadata.objects.filter(
            key__in=(
                "towpilots",
                "duty_officers",
                "assistant_duty_officers",
                "visiting_pilot_managers",
                "written_test_administrators",
            ),
            is_builtin=True,
        ):
            Group.objects.filter(pk=role.group_id).update(
                name=f"test-reserved-{role.pk}"
            )
        executor.migrate([before])
        old_apps = executor.loader.project_state([before]).apps
        OldGroup = old_apps.get_model("auth", "Group")
        OldMember = old_apps.get_model("members", "Member")
        OldPermission = old_apps.get_model("auth", "Permission")

        # 0034 is deliberately strict about these rows.  They are normally
        # seeded by an earlier migration, but transaction=True tests can flush
        # that data while leaving the migration state at 0033.
        for group_name in CANONICAL_ROLES:
            OldGroup.objects.get_or_create(name=group_name)

        legacy_group = OldGroup.objects.create(name="Legacy custom group")
        equipment_group = OldGroup.objects.create(name="Club Equipment Coordinators")
        member = OldMember.objects.create(username="legacy-group-member")
        second_member = OldMember.objects.create(username="legacy-equipment-member")
        permission_rows = list(OldPermission.objects.order_by("pk")[:2])
        assert len(permission_rows) == 2
        legacy_group.user_set.add(member, second_member)
        equipment_group.user_set.add(second_member)
        legacy_group.permissions.add(permission_rows[0])
        equipment_group.permissions.add(permission_rows[1])

        def snapshot():
            return {
                group.name: {
                    "members": set(group.user_set.values_list("pk", flat=True)),
                    "permissions": set(group.permissions.values_list("pk", flat=True)),
                }
                for group in OldGroup.objects.order_by("pk")
            }

        group_snapshot = snapshot()

        # MigrationExecutor caches applied migrations; refresh it after moving
        # to the historical state before calculating the forward plan.
        executor = MigrationExecutor(connection)
        executor.migrate([after])
        new_apps = MigrationExecutor(connection).loader.project_state([after]).apps
        NewRoleMetadata = new_apps.get_model("members", "RoleMetadata")

        assert snapshot() == group_snapshot
        assert set(NewRoleMetadata.objects.values_list("key", flat=True)) == set(
            CANONICAL_ROLES.values()
        )
        assert set(
            NewRoleMetadata.objects.values_list("group__name", flat=True)
        ) == set(CANONICAL_ROLES)
        assert not NewRoleMetadata.objects.filter(
            group__name__in=(legacy_group.name, equipment_group.name)
        ).exists()
    finally:
        MigrationExecutor(connection).migrate(original_leaf_targets)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key,flag", [("directors", "director"), ("duty_officers", "duty_officer")]
)
def test_group_sync_follows_renamed_role_and_revokes_legacy_source(key, flag):
    role = RoleMetadata.objects.get(key=key)
    old_name = role.group.name
    Group.objects.filter(pk=role.group_id).update(name=f"Renamed {key}")
    member = Member.objects.create_user(username=f"sync-{key}", **{flag: True})
    member._sync_groups()
    assert member.groups.filter(pk=role.group_id).exists()
    assert not Group.objects.filter(name=old_name).exists()
    Member.objects.filter(pk=member.pk).update(**{flag: False})
    member._sync_groups()
    assert not member.groups.filter(pk=role.group_id).exists()


@pytest.mark.django_db
def test_operational_group_seed_grants_visiting_pilot_access():
    apps = MigrationExecutor(connection).loader.project_state().apps
    role = apps.get_model("members", "RoleMetadata")
    old_member = apps.get_model("members", "Member")
    assignment = apps.get_model("members", "MemberRoleAssignment")
    for key in ("duty_officers", "visiting_pilot_managers"):
        role.objects.get(key=key).group.delete()
    staff = old_member.objects.create(username="legacy-visiting-staff", is_staff=True)
    duty_officer = old_member.objects.create(
        username="legacy-visiting-duty-officer", duty_officer=True
    )
    migration = import_module("members.migrations.0063_operational_access_groups")

    migration.seed_access_groups(apps, SimpleNamespace(connection=connection))

    for member, key, source, source_key in (
        (staff, "visiting_pilot_managers", "manual", "migration"),
        (duty_officer, "duty_officers", "legacy", "duty_officer"),
    ):
        group = role.objects.get(key=key, is_builtin=True).group
        assert member.groups.filter(pk=group.pk).exists()
        assert group.permissions.filter(
            content_type__app_label="members",
            codename="can_manage_visiting_pilots",
        ).exists()
        assert assignment.objects.filter(
            member_id=member.pk, group=group, source=source, source_key=source_key
        ).exists()


@pytest.mark.django_db
def test_operational_group_seed_rejects_a_tenant_name_collision():
    from django.db import transaction

    apps = MigrationExecutor(connection).loader.project_state().apps
    role = apps.get_model("members", "RoleMetadata")
    group = apps.get_model("auth", "Group")
    assignment = apps.get_model("members", "MemberRoleAssignment")
    role.objects.get(key="towpilots").group.delete()
    existing = role.objects.get(key="duty_officers")
    role.objects.filter(pk=existing.pk).update(
        key="tenant_duty_officers", is_builtin=False
    )
    Member.objects.filter(pk=Member.objects.create_user(username="tow-seed").pk).update(
        towpilot=True
    )
    migration = import_module("members.migrations.0063_operational_access_groups")

    with pytest.raises(RuntimeError, match="duty_officers"), transaction.atomic():
        migration.seed_access_groups(apps, SimpleNamespace(connection=connection))

    assert role.objects.filter(pk=existing.pk, key="tenant_duty_officers").exists()
    assert not role.objects.filter(key__in=["towpilots", "duty_officers"]).exists()
    assert not group.objects.filter(name="Towpilots").exists()
    assert not assignment.objects.filter(source_key="towpilot").exists()
