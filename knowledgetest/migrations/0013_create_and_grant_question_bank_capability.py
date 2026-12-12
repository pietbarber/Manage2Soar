"""Create ``knowledgetest.can_manage_question_bank`` before granting it.

Migration 0012 declares the permission through model options, but Django
materializes option-defined permissions from ``post_migrate``, which runs
after migrations.  Follow the pattern established by
0008_create_and_grant_written_test_capabilities: explicitly
get_or_create the ContentType/Permission rows before granting them to the
canonical "Instructor Admins" group.

Preset permissions (``can_manage_test_presets`` / ``can_delete_test_presets``)
are deliberately untouched — question-bank management is a separate,
narrowly-scoped capability.
"""

from django.db import migrations

QUESTION_BANK_PERMISSIONS = [
    (
        "question",
        "can_manage_question_bank",
        "Can create, edit, and retire question bank questions",
    ),
]


def create_and_grant_question_bank_capability(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    ContentType = apps.get_model("contenttypes", "ContentType")

    permissions = []
    for model_name, codename, name in QUESTION_BANK_PERMISSIONS:
        content_type, _ = ContentType.objects.using(db_alias).get_or_create(
            app_label="knowledgetest",
            model=model_name,
        )
        permission, _ = Permission.objects.using(db_alias).get_or_create(
            content_type=content_type,
            codename=codename,
            defaults={"name": name},
        )
        permissions.append(permission)

    # Later role metadata migrations attach metadata to this stable Group
    # name; creating it here is safe and idempotent.
    group, _ = Group.objects.using(db_alias).get_or_create(
        name="Instructor Admins"
    )
    group.permissions.db_manager(db_alias).add(*permissions)


def revoke_question_bank_capability(apps, schema_editor):
    # Rollback preserves the grant: this migration cannot distinguish its
    # grants from later explicit tenant grants, and revoking could cause
    # authorization loss.  Upgrades remain forward-only for this seed
    # permission, matching 0008.
    return


class Migration(migrations.Migration):

    dependencies = [
        ("knowledgetest", "0012_alter_question_options_question_is_retired"),
    ]

    operations = [
        migrations.RunPython(
            create_and_grant_question_bank_capability,
            revoke_question_bank_capability,
        ),
    ]