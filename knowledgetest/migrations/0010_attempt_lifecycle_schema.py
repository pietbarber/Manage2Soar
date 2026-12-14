# Generated for issue #1193 — PR 1 (test lifecycle + historical integrity)
#
# Schema-only migration. The partial unique constraint on in-progress attempts
# is added in 0011 AFTER the backfill of pre-existing rows to 'completed';
# adding it here would fail on a populated database because every existing
# row receives the 'in_progress' default and historical retakes would then
# violate the constraint.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("knowledgetest", "0009_test_preset_action_permissions"),
    ]

    operations = [
        migrations.AlterField(
            model_name="question",
            name="last_updated",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="writtentestattempt",
            name="status",
            field=models.CharField(
                choices=[("in_progress", "In progress"), ("completed", "Completed")],
                default="in_progress",
                help_text="In-progress attempts are resumable; completed attempts are final.",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="writtentestattempt",
            name="question_snapshot",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Immutable copy of the test's questions captured when the attempt "
                    "was started. NULL on legacy attempts created before snapshots "
                    "existed."
                ),
                null=True,
            ),
        ),
    ]
