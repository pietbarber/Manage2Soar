from django.db import migrations, models


def populate_receipts(apps, schema_editor):
    oil_addition = apps.get_model("logsheet", "OilAddition")
    receipt = apps.get_model("logsheet", "CloseoutOilReceipt")
    database = schema_editor.connection.alias
    entry_ids = (
        oil_addition.objects.using(database)
        .filter(closeout_entry_id__isnull=False)
        .values_list("closeout_entry_id", flat=True)
    )
    receipt.objects.using(database).bulk_create(
        (receipt(id=entry_id) for entry_id in entry_ids),
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("logsheet", "0048_oiladdition_closeout_entry_id")]

    operations = [
        migrations.CreateModel(
            name="CloseoutOilReceipt",
            fields=[
                (
                    "id",
                    models.UUIDField(editable=False, primary_key=True, serialize=False),
                ),
                ("consumed_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.RunPython(populate_receipts, migrations.RunPython.noop),
    ]
