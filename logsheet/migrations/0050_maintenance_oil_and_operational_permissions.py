from django.db import migrations

PERMISSIONS_BY_GROUP = {
    "webmasters": (
        "can_manage_maintenance_deadlines",
        "can_manage_oil_changes",
    ),
    "duty_officers": ("can_issue_commercial_tickets",),
    "towpilots": ("can_view_tow_logbook",),
}


def grant_permissions(apps, schema_editor):
    Role = apps.get_model("members", "RoleMetadata")
    Permission = apps.get_model("auth", "Permission")
    ContentType = apps.get_model("contenttypes", "ContentType")
    db = schema_editor.connection.alias
    content_type = ContentType.objects.using(db).get(
        app_label="logsheet", model="logsheet"
    )
    labels = {
        "can_manage_maintenance_deadlines": "Can manage maintenance deadlines fleet-wide",
        "can_manage_oil_changes": "Can manage towplane oil changes fleet-wide",
        "can_issue_commercial_tickets": "Can issue and manage commercial tickets",
        "can_view_tow_logbook": "Can view tow pilot logbooks",
    }
    for codename, name in labels.items():
        Permission.objects.using(db).get_or_create(
            content_type=content_type, codename=codename, defaults={"name": name}
        )
    for role_key, codenames in PERMISSIONS_BY_GROUP.items():
        role = (
            Role.objects.using(db)
            .select_related("group")
            .filter(key=role_key, is_builtin=True)
            .first()
        )
        if role is None:
            raise RuntimeError(
                f"Missing built-in role {role_key}; restore it before migrating."
            )
        group = role.group
        permissions = Permission.objects.using(db).filter(
            content_type=content_type, codename__in=codenames
        )
        group.permissions.add(*permissions)
        if role_key == "duty_officers":
            charge, _ = ContentType.objects.using(db).get_or_create(
                app_label="logsheet", model="membercharge"
            )
            add_charge, _ = Permission.objects.using(db).get_or_create(
                content_type=charge,
                codename="add_membercharge",
                defaults={"name": "Can add Member Charge"},
            )
            group.permissions.add(add_charge)


class Migration(migrations.Migration):
    dependencies = [
        ("logsheet", "0049_closeoutoilreceipt"),
        ("members", "0063_operational_access_groups"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="logsheet",
            options={
                "permissions": (
                    ("can_manage_logsheet_finances", "Can manage logsheet finances"),
                    ("can_export_logsheet_finances", "Can export logsheet finances"),
                    ("can_export_stats_dump", "Can export raw flight statistics"),
                    (
                        "can_manage_maintenance_deadlines",
                        "Can manage maintenance deadlines fleet-wide",
                    ),
                    (
                        "can_manage_oil_changes",
                        "Can manage towplane oil changes fleet-wide",
                    ),
                    (
                        "can_issue_commercial_tickets",
                        "Can issue and manage commercial tickets",
                    ),
                    ("can_view_tow_logbook", "Can view tow pilot logbooks"),
                ),
            },
        ),
        migrations.RunPython(grant_permissions, migrations.RunPython.noop),
    ]
