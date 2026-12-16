"""
One-time reconciliation of a membership application against duplicate
member records created by the SSA-number conflict incident (#1061).

Scenario: an application was approved after the coordinator removed the
applicant's SSA member number because the approval failed with a raw
uniqueness error. That created a duplicate Member for a person who already
had a record (possibly with years of flight history). This command relinks
the application to the survivor record and retires the duplicate.

Defaults to a dry run; pass --apply to make changes.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from members.models import Member
from members.models_applications import MembershipApplication

RETIREMENT_STATUS = "Non-Member"


class Command(BaseCommand):
    help = (
        "Relink a membership application to the survivor member record and "
        "retire the duplicate member created during the SSA-conflict incident "
        "(#1061). Dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--application-id",
            required=True,
            help="application_id (uuid) of the membership application to reconcile",
        )
        parser.add_argument(
            "--keep-member-id",
            type=int,
            required=True,
            help="pk of the member record that survives (the historical record)",
        )
        parser.add_argument(
            "--retire-member-id",
            type=int,
            required=True,
            help="pk of the duplicate member record to retire",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually make the changes (default is a dry run)",
        )

    def _describe_member(self, member):
        return (
            f"Member #{member.pk}: {member.get_full_name()} "
            f"(username={member.username}, email={member.email})\n"
            f"    membership_status={member.membership_status!r}, "
            f"is_active={member.is_active}, "
            f"SSA_member_number={member.SSA_member_number!r}"
        )

    def _related_object_counts(self, member):
        """Count objects related *to* this member (reverse FK/O2O relations).

        Only auto-created (reverse) relations are counted, so forward
        self-references on Member itself are skipped.
        """
        counts = {}
        for field in Member._meta.get_fields():
            remote_field = getattr(field, "remote_field", None)
            if not getattr(field, "auto_created", False) or remote_field is None:
                continue
            if remote_field.model is not Member:
                continue
            manager_name = field.get_accessor_name()
            if not manager_name:
                continue
            try:
                related = getattr(member, manager_name)
                count = related.count() if hasattr(related, "count") else 0
            except Exception:  # noqa: BLE001 - reverse accessor not resolvable
                continue
            if count:
                related_model = getattr(field, "related_model", None)
                model_name = related_model.__name__ if related_model else "related"
                counts[f"{model_name}.{manager_name}"] = count
        return counts

    def handle(self, *args, **options):
        application = MembershipApplication.objects.filter(
            application_id=options["application_id"]
        ).first()
        if application is None:
            raise CommandError(
                f"No membership application with application_id "
                f"{options['application_id']!r}."
            )

        keep = Member.objects.filter(pk=options["keep_member_id"]).first()
        retire = Member.objects.filter(pk=options["retire_member_id"]).first()
        if keep is None or retire is None:
            missing = [
                label
                for label, member in (
                    ("--keep-member-id", keep),
                    ("--retire-member-id", retire),
                )
                if member is None
            ]
            raise CommandError(f"No member found for {', '.join(missing)}.")
        if keep.pk == retire.pk:
            raise CommandError("--keep-member-id and --retire-member-id must differ.")

        # This command reconciles applications that were approved against a
        # member record (the #1061 incident). It must not approve applications
        # in any other state.
        if application.status != "approved":
            raise CommandError(
                f"Application {application.application_id} has status "
                f"{application.status!r}, not 'approved'. This command only "
                "reconciles approved applications; it will not change an "
                "application's review status."
            )

        if application.member_account_id not in (
            None,
            keep.pk,
            retire.pk,
        ):
            raise CommandError(
                f"Application {application.application_id} is linked to member "
                f"#{application.member_account_id}, which is neither the keep "
                f"nor the retire record. Refusing to reconcile."
            )

        self.stdout.write("Application:")
        self.stdout.write(
            f"    {application.application_id} — {application.full_name} "
            f"(status={application.status!r}, "
            f"member_account={application.member_account_id})"
        )
        self.stdout.write("")
        self.stdout.write("KEEP: " + self._describe_member(keep))
        for label, count in sorted(self._related_object_counts(keep).items()):
            self.stdout.write(f"    related: {label} = {count}")
        self.stdout.write("")
        self.stdout.write("RETIRE: " + self._describe_member(retire))
        for label, count in sorted(self._related_object_counts(retire).items()):
            self.stdout.write(f"    related: {label} = {count}")

        if not options["apply"]:
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "Dry run — no changes made. Re-run with --apply to "
                    "relink the application to the KEEP member and retire "
                    "the RETIRE member."
                )
            )
            return

        with transaction.atomic():
            # In the incident scenario the application was already approved
            # against the duplicate. Unlink it first so the approval logic
            # relinks it to the survivor instead of short-circuiting on the
            # existing (wrong) linkage.
            if application.member_account_id == retire.pk:
                application.member_account = None
                application.save(update_fields=["member_account"])

            # Relink the application using the same approval logic as the
            # review page (contact refresh, status, reactivation).
            application._approve_into_existing_member(keep, reviewed_by=None)

            # Retire the duplicate account.
            retire.is_active = False
            retire.membership_status = RETIREMENT_STATUS
            retire.save(update_fields=["is_active", "membership_status"])

            # Idempotent audit trail: re-running the command after a
            # successful apply must not append the note a second time.
            if "Reconciled SSA-conflict duplicate" not in (
                application.admin_notes or ""
            ):
                application.admin_notes = (
                    (application.admin_notes or "").strip()
                    + ("\n" if application.admin_notes else "")
                    + f"Reconciled SSA-conflict duplicate (#1061): application "
                    f"relinked to Member #{keep.pk}; duplicate Member "
                    f"#{retire.pk} retired as {RETIREMENT_STATUS!r} and deactivated."
                )
                application.save(update_fields=["admin_notes"])

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Applied: application {application.application_id} relinked "
                f"to Member #{keep.pk}; duplicate Member #{retire.pk} "
                f"deactivated and set to {RETIREMENT_STATUS!r}."
            )
        )
