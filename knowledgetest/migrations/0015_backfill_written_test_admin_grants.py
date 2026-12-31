"""Replace written-test staff and role shortcuts with explicit grants."""

from importlib import import_module

from django.db import migrations

STAFF_PERMISSIONS = (
    ("writtentesttemplate", "start_unassigned_written_test"),
    ("writtentestattempt", "delete_any_written_test_attempt"),
    ("writtentestattempt", "view_recent_written_tests"),
    ("writtentestassignment", "delete_any_pending_written_test_assignment"),
)
OTHER_PERMISSIONS = (
    ("testpreset", "can_manage_test_presets"),
    ("testpreset", "can_delete_test_presets"),
    ("question", "can_manage_question_bank"),
)


def backfill_grants(apps, schema_editor):
    alias = schema_editor.connection.alias
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    Member = apps.get_model("members", "Member")

    permissions = {}
    for model_name, codename in (*STAFF_PERMISSIONS, *OTHER_PERMISSIONS):
        content_type, _ = (
            apps.get_model("contenttypes", "ContentType")
            .objects.using(alias)
            .get_or_create(app_label="knowledgetest", model=model_name)
        )
        permissions[codename], _ = Permission.objects.using(alias).get_or_create(
            content_type=content_type,
            codename=codename,
            defaults={"name": codename.replace("_", " ").capitalize()},
        )

    Role = apps.get_model("members", "RoleMetadata")
    Assignment = apps.get_model("members", "MemberRoleAssignment")
    name = "Written Test Administrators"
    key = "written_test_administrators"
    if Role.objects.using(alias).filter(key=key, is_builtin=True).exists():
        return
    if Role.objects.using(alias).filter(key=key).exists():
        raise RuntimeError(f"Review existing role key {key} before migrating.")
    if Group.objects.using(alias).filter(name=name).exists():
        raise RuntimeError(f"Review existing group {name} before migrating.")
    staff_group = Group.objects.using(alias).create(name=name)
    Role.objects.using(alias).create(
        group=staff_group,
        key=key,
        display_name=name,
        is_builtin=True,
        is_protected=True,
        is_system_managed=False,
        is_assignable=True,
    )
    # Staff only had the four attempt/assignment workflows, never question
    # bank or preset administration by virtue of staff status alone.
    staff_group.permissions.add(*(permissions[code] for _, code in STAFF_PERMISSIONS))
    for member in Member.objects.using(alias).filter(is_staff=True).iterator():
        member.groups.add(staff_group)
        Assignment.objects.using(alias).create(
            member=member, group=staff_group, source="manual", source_key="migration"
        )
    audit = import_module(
        "members.migrations.0059_backfill_missing_role_assignment_events"
    )
    webmaster = (
        Role.objects.using(alias)
        .select_related("group")
        .filter(key="webmasters")
        .first()
    )
    if webmaster:
        webmaster.group.permissions.add(*permissions.values())
        for member in Member.objects.using(alias).filter(webmaster=True).iterator():
            member.groups.add(webmaster.group)
            Assignment.objects.using(alias).get_or_create(
                member=member,
                group=webmaster.group,
                source="legacy",
                source_key="webmaster",
            )
    audit.backfill_missing_grant_events(apps, schema_editor)
    cfi = Group.objects.using(alias).filter(name="Chief Flight Instructor").first()
    if cfi:
        cfi.permissions.add(permissions["can_manage_test_presets"])


class Migration(migrations.Migration):
    dependencies = [
        ("knowledgetest", "0014_questionidsequence"),
        ("members", "0063_operational_access_groups"),
    ]

    operations = [migrations.RunPython(backfill_grants, migrations.RunPython.noop)]
