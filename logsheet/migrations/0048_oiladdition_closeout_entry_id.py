from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("logsheet", "0047_merge_20261221_1639"),
    ]

    operations = [
        migrations.AddField(
            model_name="oiladdition",
            name="closeout_entry_id",
            field=models.UUIDField(
                blank=True,
                editable=False,
                help_text="Closeout submission ID; matches CloseoutOilReceipt.id.",
                null=True,
                unique=True,
            ),
        ),
    ]
