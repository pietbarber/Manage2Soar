"""Report membership applications whose SSA or FAA number is not digits-only.

Read-only. For each application it checks ``ssa_member_number`` and
``pilot_certificate_number`` after stripping whitespace, skips blank values,
and prints the primary key, application id, field name and value of each one
that fails.
"""

import re

from django.core.management.base import BaseCommand

from members.models_applications import MembershipApplication


class Command(BaseCommand):
    help = (
        "Report-only audit of membership-application identifier fields "
        "(issue #1227): lists rows whose ssa_member_number or "
        "pilot_certificate_number is non-empty and fails the digits-only "
        "rule (0-9), so reviewers can correct them explicitly. Changes "
        "nothing."
    )

    def handle(self, *args, **options):
        offenders = []
        for application in MembershipApplication.objects.order_by("pk"):
            for field_name in ("ssa_member_number", "pilot_certificate_number"):
                value = (getattr(application, field_name) or "").strip()
                if value and not re.fullmatch(r"[0-9]+", value):
                    offenders.append((application, field_name, value))

        self.stdout.write("=== audit_application_identifiers (report only) ===")
        if not offenders:
            self.stdout.write(
                "No membership applications with invalid identifier values."
            )
            return

        self.stdout.write(
            f"{len(offenders)} invalid identifier value(s) found "
            f"across {len({a.pk for a, _, _ in offenders})} application(s):"
        )
        for application, field_name, value in offenders:
            self.stdout.write(
                f"  pk={application.pk}  id={application.application_id}  "
                f"{field_name}={value!r}"
            )
        self.stdout.write(
            "\nThese rows are reported, not changed. Correct them via the "
            "review page (Save Corrections) so approval is not blocked."
        )
