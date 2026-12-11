"""Regression tests for generate_duty_dataset boundary ranges."""

from datetime import date

from django.core.management import call_command
from django.test import TestCase

from duty_roster.management.commands.generate_duty_dataset import (
    DEFAULT_END_DATE,
    Command,
)
from duty_roster.roster_generator import (
    clear_operational_season_cache,
    is_within_operational_season,
)
from siteconfig.models import SiteConfiguration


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


class SeasonRestrictionTests(TestCase):
    """The operational season must cover the requested date range."""

    def setUp(self):
        clear_operational_season_cache()
        # Plain create(): SiteConfiguration.save() change-tracks via
        # .get(pk=...), which fails on an insert with an explicit pk. The
        # command only manages the pk=1 singleton, but SQLite's AUTOINCREMENT
        # sequence can advance across TestCase rollbacks, so force the row
        # onto pk=1; queryset update() bypasses save()'s change tracking.
        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            club_abbreviation="TST",
            domain_name="example.com",
        )
        if config.pk != 1:
            SiteConfiguration.objects.filter(pk=config.pk).update(id=1)

    def tearDown(self):
        clear_operational_season_cache()

    def _run(self, *extra):
        call_command(
            "generate_duty_dataset",
            "--members",
            "4",
            "--flush",
            *extra,
        )

    def test_same_year_range_derives_season_periods(self):
        # A January-February range used to get the hard-coded March-December
        # season, leaving every generated duty date outside the season.
        self._run("--start-date", "2027-01-02", "--end-date", "2027-02-27")
        config = SiteConfiguration.objects.get(pk=1)
        self.assertEqual(config.operations_start_period, "First weekend of January")
        self.assertEqual(config.operations_end_period, "Last weekend of February")
        self.assertTrue(is_within_operational_season(date(2027, 1, 2)))
        self.assertTrue(is_within_operational_season(date(2027, 2, 27)))

    def test_multi_year_range_clears_season(self):
        # Season bounds are evaluated per calendar year, so a range crossing
        # a year boundary cannot be expressed as period strings. Clearing
        # both bounds must make every date operational instead.
        self._run("--start-date", "2027-11-01", "--end-date", "2028-03-01")
        config = SiteConfiguration.objects.get(pk=1)
        self.assertEqual(config.operations_start_period, "")
        self.assertEqual(config.operations_end_period, "")
        self.assertTrue(is_within_operational_season(date(2027, 11, 6)))
        self.assertTrue(is_within_operational_season(date(2028, 1, 15)))

    def test_default_range_gets_march_to_december_season(self):
        self._run()
        config = SiteConfiguration.objects.get(pk=1)
        self.assertEqual(config.operations_start_period, "First weekend of March")
        self.assertEqual(config.operations_end_period, "Last weekend of December")
        self.assertTrue(is_within_operational_season(DEFAULT_END_DATE))

    def test_no_restrict_season_leaves_config_untouched(self):
        config = SiteConfiguration.objects.get(pk=1)
        config.operations_start_period = "First weekend of May"
        config.operations_end_period = "Last weekend of September"
        config.save()
        clear_operational_season_cache()

        self._run("--no-restrict-season", "--start-date", "2027-01-02")
        config.refresh_from_db()
        self.assertEqual(config.operations_start_period, "First weekend of May")
        self.assertEqual(config.operations_end_period, "Last weekend of September")
