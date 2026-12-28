"""Separate operational page audiences from the member fields that seed them."""

from importlib import import_module

from django.db import migrations


def seed_access_groups(apps, schema_editor):
    db = schema_editor.connection.alias
    Role = apps.get_model("members", "RoleMetadata")
    Member = apps.get_model("members", "Member")
    Assignment = apps.get_model("members", "MemberRoleAssignment")
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    ContentType = apps.get_model("contenttypes", "ContentType")
    visit, _ = ContentType.objects.using(db).get_or_create(
        app_label="members", model="visitingpilotvisit"
    )
    permission, _ = Permission.objects.using(db).get_or_create(
        content_type=visit,
        codename="can_manage_visiting_pilots",
        defaults={"name": "Can manage visiting pilots"},
    )
    for key, name, flag in (
        ("towpilots", "Towpilots", "towpilot"),
        ("duty_officers", "Duty Officers", "duty_officer"),
        (
            "assistant_duty_officers",
            "Assistant Duty Officers",
            "assistant_duty_officer",
        ),
        ("visiting_pilot_managers", "Visiting Pilot Managers", "is_staff"),
    ):
        if Role.objects.using(db).filter(key=key, is_builtin=True).exists():
            continue
        # Never attach permissions to an unrelated tenant group with a matching label.
        if (
            Role.objects.using(db).filter(key=key).exists()
            or Group.objects.using(db).filter(name=name).exists()
        ):
            raise RuntimeError(
                f"Review existing role {key} or group {name} before migrating."
            )
        group = Group.objects.using(db).create(name=name)
        manual = flag == "is_staff"
        Role.objects.using(db).create(
            group=group,
            key=key,
            display_name=name,
            is_builtin=True,
            is_protected=True,
            is_system_managed=not manual,
            is_assignable=manual,
        )
        if flag in ("duty_officer", "is_staff"):
            group.permissions.add(permission)
        users = Member.objects.using(db).filter(**{flag: True})
        for member in users.iterator():
            member.groups.add(group)
            Assignment.objects.using(db).create(
                member=member,
                group=group,
                source="manual" if manual else "legacy",
                source_key="migration" if manual else flag,
            )
    audit = import_module(
        "members.migrations.0059_backfill_missing_role_assignment_events"
    )
    audit.backfill_missing_grant_events(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("members", "0062_unique_ssa_member_numbers")]
    operations = [
        migrations.AlterModelOptions(
            name="visitingpilotvisit",
            options={
                "ordering": ["-visit_date", "-created_at"],
                "verbose_name": "Visiting Pilot Visit",
                "verbose_name_plural": "Visiting Pilot Visits",
                "permissions": [
                    ("can_manage_visiting_pilots", "Can manage visiting pilots")
                ],
            },
        ),
        migrations.RunPython(seed_access_groups, migrations.RunPython.noop),
    ]
