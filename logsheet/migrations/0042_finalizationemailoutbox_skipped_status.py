from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("logsheet", "0041_merge_roles_and_private_stats_storage"),
    ]

    operations = [
        migrations.AlterField(
            model_name="finalizationemailoutbox",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("sent", "Sent"),
                    ("failed", "Failed"),
                    ("skipped", "Skipped"),
                ],
                db_index=True,
                default="pending",
                max_length=16,
            ),
        ),
    ]
