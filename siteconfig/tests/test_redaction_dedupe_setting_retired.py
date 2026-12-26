"""The obsolete ``redaction_notification_dedupe_minutes`` setting is retired
(issue #1307).

It is gone from the model and the admin. Its database column is kept for now,
with a database default, so that application versions that still select or
write it keep working while a deployment rolls out; a later migration can
drop it.
"""

import pytest
from django.core.exceptions import FieldDoesNotExist
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from siteconfig.admin import SiteConfigurationAdmin
from siteconfig.models import SiteConfiguration

FIELD = "redaction_notification_dedupe_minutes"
BEFORE = (
    "siteconfig",
    "0066_alter_siteconfiguration_turnstile_contact_enabled_and_more",
)
AFTER = ("siteconfig", "0067_retire_redaction_notification_dedupe_minutes")


def column(name):
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(
            cursor, SiteConfiguration._meta.db_table
        )
    return next(col for col in description if col.name == name)


def test_model_no_longer_has_the_field():
    with pytest.raises(FieldDoesNotExist):
        SiteConfiguration._meta.get_field(FIELD)


def test_admin_no_longer_offers_the_field():
    offered = [
        name
        for _title, options in SiteConfigurationAdmin.fieldsets or ()
        for name in options["fields"]
    ]
    assert FIELD not in offered


@pytest.mark.django_db
def test_column_is_kept_and_accepts_rows_written_without_it():
    assert not column(FIELD).null_ok

    # Current code no longer writes the column; the database fills it in, so
    # a previous version of the application can still validate and save the row.
    config = SiteConfiguration.objects.create(
        club_name="Retired Setting Club",
        domain_name="retired.example",
        club_abbreviation="RSC",
    )
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {FIELD} FROM {SiteConfiguration._meta.db_table} WHERE id = %s",
            [config.pk],
        )
        assert cursor.fetchone() == (60,)


@pytest.mark.django_db(transaction=True)
def test_migration_keeps_existing_values_and_reverses_cleanly():
    leaf_targets = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        executor = MigrationExecutor(connection)
        executor.migrate([BEFORE])
        OldConfig = executor.loader.project_state([BEFORE]).apps.get_model(
            "siteconfig", "SiteConfiguration"
        )
        existing = OldConfig.objects.create(
            club_name="Existing Club",
            domain_name="existing.example",
            club_abbreviation="EC",
            redaction_notification_dedupe_minutes=120,
        )
        assert column(FIELD).default is None

        executor = MigrationExecutor(connection)
        executor.migrate([AFTER])
        NewConfig = executor.loader.project_state([AFTER]).apps.get_model(
            "siteconfig", "SiteConfiguration"
        )
        assert NewConfig.objects.filter(pk=existing.pk).exists()
        assert not column(FIELD).null_ok
        assert column(FIELD).default is not None
        # A version of the application from before the change still works:
        # the value it stored is there, and it can go on writing the column.
        assert (
            OldConfig.objects.get(pk=existing.pk).redaction_notification_dedupe_minutes
            == 120
        )
        later = NewConfig.objects.create(
            club_name="Later Club", domain_name="later.example", club_abbreviation="LC"
        )
        # ... including a row the new version created: the old model's own
        # validation accepts it.
        OldConfig.objects.get(pk=later.pk).clean_fields()

        # Reversing removes the database default again.
        executor = MigrationExecutor(connection)
        executor.migrate([BEFORE])
        assert not column(FIELD).null_ok
        assert column(FIELD).default is None
        assert set(OldConfig.objects.values_list(FIELD, flat=True)) == {120, 60}
    finally:
        MigrationExecutor(connection).migrate(leaf_targets)
