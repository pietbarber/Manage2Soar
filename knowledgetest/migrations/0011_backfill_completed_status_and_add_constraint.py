# Generated for issue #1193 — PR 1 (test lifecycle + historical integrity)
#
# Data migration + constraint. Every pre-existing WrittenTestAttempt was
# created at submit time under the old flow, i.e. it was already final: mark
# it 'completed' (preserving score, pass/fail, date_taken; snapshot stays
# NULL). Only after the backfill do we add the partial unique constraint, so
# historical duplicate (template, student) retakes cannot violate it.

from django.db import migrations, models


def backfill_completed_status(apps, schema_editor):
    WrittenTestAttempt = apps.get_model("knowledgetest", "WrittenTestAttempt")
    WrittenTestAttempt.objects.all().update(status="completed")


def noop_reverse(apps, schema_editor):
    # Reverting to the pre-lifecycle schema is destructive (in-progress
    # attempts would lose their status), so the reverse is a no-op.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("knowledgetest", "0010_attempt_lifecycle_schema"),
    ]

    operations = [
        migrations.RunPython(
            backfill_completed_status,
            noop_reverse,
        ),
        migrations.AddConstraint(
            model_name="writtentestattempt",
            constraint=models.UniqueConstraint(
                condition=models.Q(status="in_progress"),
                fields=("template", "student"),
                name="uniq_in_progress_attempt_per_template_student",
            ),
        ),
    ]
