from django.db import migrations, models
from django.db.models.functions import Lower, NullIf

from members.email_identity import TrimEmail
from members.managers import MemberManager


def reject_duplicate_emails(apps, schema_editor):
    Member = apps.get_model("members", "Member")
    groups = {}
    for pk, username, email, normalized in (
        Member.objects.using(schema_editor.connection.alias)
        .annotate(normalized=Lower(TrimEmail("email")))
        .values_list("pk", "username", "email", "normalized")
        .order_by("pk")
        .iterator()
    ):
        if normalized:
            groups.setdefault(normalized, []).append((pk, username, email))
    conflicts = {email: rows for email, rows in groups.items() if len(rows) > 1}
    if conflicts:
        details = "\n".join(
            f"{email}: {rows!r}" for email, rows in sorted(conflicts.items())
        )
        raise RuntimeError(
            "Cannot enforce unique member emails in database "
            f"{schema_editor.connection.alias!r}. "
            "Ask membership staff to resolve these conflicts (ID, username, email), "
            "then rerun audit_member_emails and migrate. No accounts were changed.\n"
            + details
        )


class Migration(migrations.Migration):
    dependencies = [("members", "0059_backfill_missing_role_assignment_events")]
    operations = [
        migrations.AlterModelManagers(
            name="member", managers=[("objects", MemberManager())]
        ),
        migrations.RunPython(reject_duplicate_emails, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="member",
            constraint=models.UniqueConstraint(
                NullIf(Lower(TrimEmail("email")), models.Value("")),
                name="member_unique_nonblank_email_ci",
            ),
        ),
    ]
