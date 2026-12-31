"""Join the independent tow scheme and operational permission migrations."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("logsheet", "0050_alter_towplanechargescheme_is_active"),
        ("logsheet", "0051_retire_maintenance_deadline_permission"),
    ]

    operations = []
