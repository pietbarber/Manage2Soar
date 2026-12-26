"""Report blank and duplicate member e-mail addresses in one database.

Read-only. It prints what ``members.email_identity.email_audit`` finds in the
database chosen with ``--database`` and raises ``CommandError`` when a
non-blank address is shared by more than one account. Accounts with a blank
address are listed but are not an error.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections

from members.email_identity import email_audit
from members.models import Member


class Command(BaseCommand):
    help = (
        "Read-only audit of duplicate and blank member emails in one tenant database."
    )

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS, choices=connections)

    def handle(self, *args, **options):
        alias = options["database"]
        conflicts, blanks = email_audit(Member.objects.using(alias).all())
        self.stdout.write(f"Database: {alias}")
        self.stdout.write(f"Blank email accounts: {len(blanks)} (permitted)")
        for row in blanks:
            self.stdout.write(f"  Blank: id={row['pk']} username={row['username']!r}")
        self.stdout.write(f"Conflicting nonblank addresses: {len(conflicts)}")
        for email, rows in sorted(conflicts.items()):
            self.stdout.write(f"Email: {email}")
            for row in rows:
                self.stdout.write(
                    f"  id={row['pk']} username={row['username']!r} email={row['email']!r} "
                    f"active={row['is_active']} superuser={row['is_superuser']}"
                )
        if conflicts:
            raise CommandError(
                "Duplicate emails found. Staff must resolve conflicts before migration; "
                "no accounts were changed."
            )
        self.stdout.write(self.style.SUCCESS("No conflicting nonblank emails found."))
