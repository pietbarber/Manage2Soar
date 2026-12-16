"""
One-time reconciliation of a membership application against duplicate
member records created by the SSA-number conflict incident (#1061).

Scenario: an application was approved after the coordinator removed the
applicant's SSA member number because the approval failed with a raw
uniqueness error. That created a duplicate Member for a person who already
had a record (possibly with years of flight history). This command relinks
the application to the survivor record and retires the duplicate.

Defaults to a dry run; pass --apply to make changes. The dry run prints the
full plan, including every related object on both member records. --apply is
refused while the duplicate still holds activity that must be reviewed or
migrated first (flights, billing, social-auth associations, etc.); only
inert profile metadata is ignored by that check.
"""

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.fields.reverse_related import OneToOneRel

from members.models import Member
from members.models_applications import MembershipApplication

RETIREMENT_STATUS = "Non-Member"

# Reverse accessors on Member whose contents may safely stay on a retired
# duplicate: inert profile metadata or bookkeeping that holds no flight /
# billing activity and no credentials, or that the approval flow re-syncs
# onto the survivor record anyway. Anything NOT listed here (flights,
# logsheet payments, billing ledger, social-auth/Google associations, role
# assignments, ...) blocks --apply until the operator reviews or migrates
# it — fail closed, because this command deactivates an account.
_NON_BLOCKING_ACCESSORS = frozenset(
    {
        "biography",  # profile blurb
        "member_profile",  # self-referential profile extension
        "emergency_contacts",  # re-synced onto the survivor during relink
        "membership_applications",  # the application being reconciled itself
        "member_tags",  # inert labels
        "log_entries",  # Django admin audit log, not member activity
    }
)


def _reconciled_note(keep_pk, retire_pk):
    """Audit note appended to the application, and the pair marker it
    embeds. Built in one place so the idempotency/retry check below cannot
    drift from the text that is actually written."""
    pair_marker = (
        f"relinked to Member #{keep_pk}; duplicate Member #{retire_pk} retired"
    )
    note = (
        f"Reconciled SSA-conflict duplicate (#1061): application {pair_marker} "
        f"as {RETIREMENT_STATUS!r} and deactivated."
    )
    return pair_marker, note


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
        """Count objects related *to* this member (reverse FK/M2M/O2O).

        Enumerates the reverse relations on ``Member._meta`` directly. For a
        reverse relation ``remote_field.model`` is the *declaring* model
        (e.g. Flight), not Member, so filtering on it silently skipped every
        reverse relation; forward fields defined on Member are excluded via
        ``auto_created`` instead. A present reverse one-to-one counts as one
        (``getattr`` raises rather than returning a queryset).

        Returns a list of ``(label, accessor, count)`` triples.
        """
        results = []
        for field in Member._meta.get_fields():
            # Reverse relations are auto-created and non-concrete; forward
            # fields (including Member's self-referential member_profile
            # one-to-one) are concrete and excluded.
            if getattr(field, "concrete", False) or not getattr(
                field, "auto_created", False
            ):
                continue
            accessor = field.get_accessor_name()
            if not accessor:
                continue
            related_model = getattr(field, "related_model", None)
            label = (
                f"{related_model.__name__}.{accessor}"
                if related_model is not None
                else accessor
            )
            try:
                if isinstance(field, OneToOneRel):
                    try:
                        getattr(member, accessor)
                    except ObjectDoesNotExist:
                        continue
                    results.append((label, accessor, 1))
                else:
                    count = getattr(member, accessor).count()
                    if count:
                        results.append((label, accessor, count))
            except Exception:  # noqa: BLE001 - accessor not resolvable here
                continue
        return results

    def _blocking_activity(self, counts):
        """Subset of ``_related_object_counts`` output that must be reviewed
        or migrated before the member can be retired."""
        return [
            (label, count)
            for label, accessor, count in counts
            if accessor not in _NON_BLOCKING_ACCESSORS
        ]

    def _print_counts(self, counts):
        for label, accessor, count in sorted(counts):
            marker = "" if accessor in _NON_BLOCKING_ACCESSORS else "  [blocks --apply]"
            self.stdout.write(f"    related: {label} = {count}{marker}")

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

        # The application may legitimately be linked to: nothing (not yet
        # reconciled), the retire record (the incident state — the whole
        # point of the command), or the keep record from a *previous*
        # reconciliation of this exact keep/retire pair (idempotent retry).
        # Any other linkage — including a mistyped --retire-member-id on a
        # retry — must be refused, or the retry would deactivate an unrelated
        # member.
        pair_marker, audit_note = _reconciled_note(keep.pk, retire.pk)
        linked = application.member_account_id
        if linked not in (None, retire.pk):
            previous_reconciliation = linked == keep.pk and pair_marker in (
                application.admin_notes or ""
            )
            if not previous_reconciliation:
                raise CommandError(
                    f"Application {application.application_id} is linked to "
                    f"member #{linked}, which is neither the retire record "
                    f"(#{retire.pk}) nor the keep record (#{keep.pk}) from a "
                    "previous reconciliation of this exact pair. Refusing to "
                    "reconcile — deactivating a linked member on a mistyped "
                    "ID is exactly the failure this command must avoid."
                )

        keep_counts = self._related_object_counts(keep)
        retire_counts = self._related_object_counts(retire)
        retire_blocking = self._blocking_activity(retire_counts)

        self.stdout.write("Application:")
        self.stdout.write(
            f"    {application.application_id} — {application.full_name} "
            f"(status={application.status!r}, "
            f"member_account={application.member_account_id})"
        )
        self.stdout.write("")
        self.stdout.write("KEEP: " + self._describe_member(keep))
        self._print_counts(keep_counts)
        self.stdout.write("")
        self.stdout.write("RETIRE: " + self._describe_member(retire))
        self._print_counts(retire_counts)
        self.stdout.write("")
        self.stdout.write("Plan:")
        self.stdout.write(
            f"    1. Relink application {application.application_id} to the "
            f"KEEP member (re-running the approval's contact refresh)."
        )
        self.stdout.write(
            f"    2. Deactivate the RETIRE member and set its status to "
            f"{RETIREMENT_STATUS!r}."
        )
        self.stdout.write("    3. Append an audit note recording the KEEP/RETIRE pair.")
        if retire_blocking:
            self.stdout.write("")
            self.stdout.write(
                self.style.ERROR(
                    "The RETIRE member still has activity that must be "
                    "reviewed or migrated first:"
                )
            )
            for label, count in sorted(retire_blocking):
                self.stdout.write(f"    {label} = {count}")
            self.stdout.write(
                self.style.WARNING(
                    "Resolve the items above (or list them as intentionally "
                    "left behind) before running with --apply."
                )
            )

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

        if retire_blocking:
            raise CommandError(
                "Refusing to retire Member "
                f"#{retire.pk}: it still has related activity "
                f"({', '.join(label for label, _ in sorted(retire_blocking))}). "
                "Review or migrate it first; see the plan above."
            )

        with transaction.atomic():
            # The application's current email may still sit on the duplicate
            # (the incident created it from the application's data). Free it
            # on the duplicate so the survivor record can adopt it during
            # the relink; otherwise the password-setup/contact email would
            # stay on a deactivated account.
            from members.email_identity import email_matches, normalize_email

            application_email = normalize_email(application.email)
            if application_email and (
                application_email.casefold() != (keep.email or "").casefold()
            ):
                owns_on_retire = (
                    email_matches(Member.objects.all(), application_email)
                    .filter(pk=retire.pk)
                    .exists()
                )
                if owns_on_retire:
                    # Bypass Member.save(): this is deliberate surgery on an
                    # account being retired in the same transaction, and
                    # Member.save() would run its full status-sync machinery.
                    Member.objects.filter(pk=retire.pk).update(email="")
                    retire.email = ""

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
            if audit_note not in (application.admin_notes or ""):
                application.admin_notes = (
                    (application.admin_notes or "").strip()
                    + ("\n" if application.admin_notes else "")
                    + audit_note
                )
                application.save(update_fields=["admin_notes"])

        if getattr(application, "_member_email_conflict", False):
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "The application's email address is owned by a member "
                    "account other than the KEEP record (and was not on the "
                    "duplicate), so it was NOT applied during the relink. "
                    "Review the email change manually."
                )
            )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Applied: application {application.application_id} relinked "
                f"to Member #{keep.pk}; duplicate Member #{retire.pk} "
                f"deactivated and set to {RETIREMENT_STATUS!r}."
            )
        )
