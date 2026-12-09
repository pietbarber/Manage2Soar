"""Regression tests for generate_duty_dataset boundary ranges."""

from datetime import date

from django.core.management import call_command
from django.test import TestCase

from duty_roster.management.commands.generate_duty_dataset import Command


class MonthDaysTests(TestCase):
    def test_sunday_only_month_derives_saturday_anchor(self):
        # 2026-03-01 is a Sunday whose Saturday (2026-02-28) falls in the
        # previous month, so the March bucket holds an entry but no native
        # Saturday. The derived anchor must keep the weekend list non-empty.
        entries, weekends = Command._month_days(
            {(2026, 3): [date(2026, 3, 1)]}, (2026, 3)
        )
        self.assertEqual(entries, [date(2026, 3, 1)])
        self.assertEqual(weekends, [date(2026, 2, 28)])

    def test_native_saturdays_still_listed(self):
        entries, weekends = Command._month_days(
            {(2026, 3): [date(2026, 3, 7), date(2026, 3, 8)]}, (2026, 3)
        )
        self.assertEqual(entries, [date(2026, 3, 7), date(2026, 3, 8)])
        self.assertEqual(weekends, [date(2026, 3, 7)])


class BoundaryWeekendRangeTests(TestCase):
    def test_dry_run_range_starting_on_boundary_saturday(self):
        # 2026-02-28..2026-03-01 spans a single weekend split across two
        # months. Light-blackout generation used to abort on rng.choice([])
        # (or rng.randrange(0) via _block_run) for the Sunday-only month.
        call_command(
            "generate_duty_dataset",
            "--size",
            "small",
            "--start-date",
            "2026-02-28",
            "--end-date",
            "2026-03-01",
            "--dry-run",
        )
