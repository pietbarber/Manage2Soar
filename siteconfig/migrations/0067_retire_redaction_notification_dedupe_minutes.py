from django.db import migrations, models


class Migration(migrations.Migration):
    """Retire ``SiteConfiguration.redaction_notification_dedupe_minutes``.

    The field leaves the model state, but its column stays and gains a
    database default. A deployment replaces application pods one at a time,
    and the previous version selects this column on every
    ``SiteConfiguration`` read, so dropping it here would break those pods
    until the rollout finished. With the default both versions run: the old
    one goes on reading and writing the column, and a row the new one
    inserts without it gets 60, which the old one's validation accepts.

    The column can be dropped by a later migration, once no running version
    refers to it (issue #1307). That migration has to be written by hand:
    the field is no longer in the model state, so ``makemigrations`` will
    not generate it.
    """

    dependencies = [
        (
            "siteconfig",
            "0066_alter_siteconfiguration_turnstile_contact_enabled_and_more",
        ),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="siteconfiguration",
                    name="redaction_notification_dedupe_minutes",
                ),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="siteconfiguration",
                    name="redaction_notification_dedupe_minutes",
                    field=models.PositiveIntegerField(
                        default=60,
                        db_default=60,
                        help_text="Dedupe window (minutes) for member redaction notifications.",
                    ),
                ),
            ],
        ),
    ]
