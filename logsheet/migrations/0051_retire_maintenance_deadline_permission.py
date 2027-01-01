"""Retire the obsolete deadline grant without migrating existing assignments."""

from django.db import migrations


def _set_permission_name(apps, schema_editor, name):
    permission = apps.get_model("auth", "Permission")
    permission.objects.using(schema_editor.connection.alias).filter(
        content_type__app_label="logsheet",
        content_type__model="maintenanceissue",
        codename="can_update_maintenance_deadline",
    ).update(name=name)


def retire_obsolete_permission(apps, schema_editor):
    _set_permission_name(
        apps, schema_editor, "Retired: can update maintenance deadline"
    )


def restore_permission_label(apps, schema_editor):
    _set_permission_name(apps, schema_editor, "Can update maintenance deadline")


class Migration(migrations.Migration):
    dependencies = [("logsheet", "0050_maintenance_oil_and_operational_permissions")]

    operations = [
        migrations.RunPython(retire_obsolete_permission, restore_permission_label)
    ]
