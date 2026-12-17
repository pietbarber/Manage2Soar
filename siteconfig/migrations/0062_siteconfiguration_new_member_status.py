from django.db import migrations, models

DEFAULT_NEW_MEMBER_STATUS = "Probationary Member"


def backfill_new_member_status(apps, schema_editor):
    """Give existing configs the pre-feature default explicitly.

    Before this field existed, approval always assigned ``Probationary
    Member`` (the hardcoded default). Leaving existing rows blank would
    silently switch them to "first display-ordered active status", which is
    a different status on any club whose display order differs. Set the
    historical default where it is still a defined, active status; clubs
    without it keep the blank (first-active) behaviour (#1061 review).
    """
    SiteConfiguration = apps.get_model("siteconfig", "SiteConfiguration")
    MembershipStatus = apps.get_model("siteconfig", "MembershipStatus")
    if not MembershipStatus.objects.filter(
        name=DEFAULT_NEW_MEMBER_STATUS, is_active=True
    ).exists():
        return
    SiteConfiguration.objects.filter(new_member_status="").update(
        new_member_status=DEFAULT_NEW_MEMBER_STATUS
    )


def noop_reverse(apps, schema_editor):
    # Blanking the field again would change approval behaviour back to
    # "first active status"; leave the value in place.
    pass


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
        migrations.RunPython(
            backfill_new_member_status,
            noop_reverse,
        ),
    ]