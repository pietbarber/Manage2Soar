"""Prototype command meant to print a generated duty roster for one month.

Takes ``year`` and ``month`` and writes no rows. It does not currently run:
the name ``handle`` calls is this module itself, so it raises ``TypeError``.
Rosters are generated and published through
``duty_roster.views.propose_roster``. Built on plain ``BaseCommand``.
"""

import calendar

from django.core.management.base import BaseCommand

from duty_roster.roster_generator import generate_roster
from members.models import Member


class Command(BaseCommand):
    help = "Print a proposed duty roster for a given month/year (does not save it)"

    def add_arguments(self, parser):
        parser.add_argument("year", type=int, help="Year for duty roster")
        parser.add_argument("month", type=int, help="Month for duty roster")

    def handle(self, *args, **options):
        year = options["year"]
        month = options["month"]
        schedule = generate_roster(year, month)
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
