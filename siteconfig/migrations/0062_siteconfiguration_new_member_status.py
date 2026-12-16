from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("siteconfig", "0061_merge_20261116_2317"),
    ]

    operations = [
        migrations.AddField(
            model_name="siteconfiguration",
            name="new_member_status",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "Membership status assigned when a membership application is approved "
                    "and a new member account is created (#1061). Must be an active "
                    "membership status defined for this club; leave blank to use the "
                    "club's first active status."
                ),
                max_length=50,
            ),
        ),
    ]