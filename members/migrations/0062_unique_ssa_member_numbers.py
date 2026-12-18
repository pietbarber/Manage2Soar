from django.db import migrations, models
from django.db.models.functions import Lower, NullIf

from members.email_identity import TrimEmail


def reject_duplicate_ssa_numbers(apps, schema_editor):
    Member = apps.get_model("members", "Member")
    groups = {}
    for pk, username, number, normalized in (
        Member.objects.using(schema_editor.connection.alias)
        .annotate(normalized=Lower(TrimEmail("SSA_member_number")))
        .values_list("pk", "username", "SSA_member_number", "normalized")
        .order_by("pk")
        .iterator()
    ):
        if normalized:
            groups.setdefault(normalized, []).append((pk, username, number))
    conflicts = {number: rows for number, rows in groups.items() if len(rows) > 1}
    if conflicts:
        details = "\n".join(
            f"{number}: {rows!r}" for number, rows in sorted(conflicts.items())
        )
        raise RuntimeError(
            "Cannot enforce unique SSA member numbers in database "
            f"{schema_editor.connection.alias!r}. "
            "Ask membership staff to resolve these conflicts (ID, username, SSA number), "
            "then rerun the migration. No accounts were changed.\n"
            + details
        )


class Migration(migrations.Migration):
    dependencies = [("members", "0061_application_member_account_to_fk")]
    operations = [
        migrations.RunPython(
            reject_duplicate_ssa_numbers, migrations.RunPython.noop
        ),
        migrations.AddConstraint(
            model_name="member",
            constraint=models.UniqueConstraint(
                NullIf(Lower(TrimEmail("SSA_member_number")), models.Value("")),
                name="member_unique_nonblank_ssa_member_number_ci",
            ),
        ),
    ]