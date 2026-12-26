"""Prototype command that prints a proposed duty roster for one month.

Takes ``year`` and ``month``, calls
``duty_roster.roster_generator.generate_roster`` and writes no rows.
Rosters are published through ``duty_roster.views.propose_roster``. Built
on plain ``BaseCommand``.

The roles proposed are the ones the club schedules, resolved the way
``propose_roster`` resolves them (``RoleResolutionService``). If the club
schedules none, the command says so and proposes nothing. A year or month
that is not a calendar month is rejected with ``CommandError``.
"""

import calendar
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from duty_roster.roster_generator import generate_roster
from duty_roster.utils.role_resolution import RoleResolutionService
from members.models import Member
from siteconfig.models import SiteConfiguration


class Command(BaseCommand):
    help = "Print a proposed duty roster for a given month/year (does not save it)"

    def add_arguments(self, parser):
        parser.add_argument("year", type=int, help="Year for duty roster")
        parser.add_argument("month", type=int, help="Month for duty roster")

    def handle(self, *args, **options):
        year = options["year"]
        month = options["month"]
        # The generator treats 0 as "not given" and substitutes today's year
        # or month, so check before calling it.
        try:
            date(year, month, 1)
        except (ValueError, OverflowError) as exc:
            raise CommandError(
                f"{year}-{month} is not a valid year and month ({exc})."
            ) from exc

        # Without an explicit list the generator falls back to a fixed set of
        # roles, which ignores what the club has switched on or off.
        roles = RoleResolutionService(
            site_configuration=SiteConfiguration.objects.first()
        ).get_enabled_roles()
        if not roles:
            self.stdout.write(
                self.style.WARNING(
                    "The site configuration does not schedule any duty roles, "
                    "so there is no roster to propose."
                )
            )
            return

        schedule = generate_roster(year, month, roles=roles)
        if not schedule:
            self.stdout.write(self.style.ERROR("Could not generate a complete roster."))
            return

        self.stdout.write(
            self.style.NOTICE(
                f"\n📆 Duty Roster for {calendar.month_name[month]} {year}:"
            )
        )
        for entry in schedule:
            day = entry["date"]
            self.stdout.write(f"\n🗓 {day.strftime('%A, %B %d')}")
            for role, member_id in entry["slots"].items():
                if member_id:
                    m = Member.objects.get(pk=member_id)
                    self.stdout.write(f"  - {role.title()}: {m.full_display_name}")
                else:
                    self.stdout.write(f"  - {role.title()}: ❌ None")
