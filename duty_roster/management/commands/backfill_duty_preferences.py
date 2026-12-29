"""Management command that creates default ``DutyPreference`` rows.

For each member with ``is_active`` set and no ``DutyPreference``, creates one
whose role percentages are an even split over the roles the member may set on
the preference page: roles the member holds that the club schedules. The split
and the rules it has to satisfy come from ``duty_roster.utils.preference_policy``,
which ``DutyPreferenceForm`` also uses, so the member's own form accepts the
row as stored (one role is 100, three are 33 each, unheld or unscheduled roles
are 0).

A member with no such role gets no row and is counted in the output, because
there is nothing to derive. An existing row is never changed, so the command
can be run again.

A new row's ``max_assignments_per_month`` is the tenant default the member was
already scheduled under, limited to the field's range
(``roster_generator.default_rate_for_new_preference``), so a tenant default
of 0 does not become a positive rate. It is then a saved per-member rate and
no longer follows changes to the tenant default. Every other field gets its
model default.

There is no ``--dry-run``. Built on plain ``BaseCommand``.
"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand

from duty_roster.models import DutyPreference
from duty_roster.roster_generator import default_rate_for_new_preference
from duty_roster.utils.preference_policy import (
    even_split_role_percentages,
    percent_total_is_valid,
    scheduled_preference_roles,
)
from members.models import Member
from siteconfig.models import SiteConfiguration


class Command(BaseCommand):
    help = (
        "Create a DutyPreference for each active member who has none, splitting "
        "duty evenly over the scheduled roles the member holds and copying the "
        "site's default assignment rate. Existing preferences are never changed."
    )

    def handle(self, *args, **options):
        scheduled_roles = scheduled_preference_roles(SiteConfiguration.objects.first())
        new_row_rate = default_rate_for_new_preference()
        created = 0
        skipped_no_role = 0
        skipped_invalid = 0

        members = Member.objects.filter(
            is_active=True, dutypreference__isnull=True
        ).order_by("pk")
        for member in members:
            percentages = even_split_role_percentages(member, scheduled_roles)
            if not any(percentages.values()):
                skipped_no_role += 1
                continue

            preference = DutyPreference(
                member=member, max_assignments_per_month=new_row_rate, **percentages
            )
            try:
                # The form's total rule is not a model validator, so check it
                # here; a split the form would reject is never stored.
                if not percent_total_is_valid(sum(percentages.values())):
                    raise ValidationError(
                        f"role percentages total {sum(percentages.values())}"
                    )
                # Also fails if a row for this member appeared since the query,
                # so that is a counted skip (reported with the validation
                # failures) and not an IntegrityError from the insert below.
                # A row that appears after this check still raises there.
                preference.full_clean()
            except ValidationError as exc:
                skipped_invalid += 1
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping {member.full_display_name}: {exc.messages}"
                    )
                )
                continue
            preference.save(force_insert=True)
            created += 1

        self.stdout.write(
            self.style.SUCCESS(f"✅ Backfilled {created} duty preferences.")
        )
        if skipped_no_role:
            self.stdout.write(
                f"Skipped {skipped_no_role} active members with no scheduled duty "
                "role (no preference created)."
            )
        if skipped_invalid:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipped {skipped_invalid} members whose preference failed "
                    "validation."
                )
            )
