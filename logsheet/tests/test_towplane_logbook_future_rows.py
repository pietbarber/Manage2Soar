"""
Tests for future-dated rows and deadline-only rows on the towplane logbook
(Issue #1224 Part B).

Covers:
- ``is_future_row`` is driven by the club-local date (``timezone.localdate()``),
  including a timezone-boundary case where "today" differs between the club
  timezone and UTC.
- Today's rows are never flagged as future.
- Deadline-only synthetic rows carry None (rendered "—") for Glider Tows,
  Elapsed Tach Time and Ending Tach Time and are flagged ``deadline_only``.
- Rows with flight activity keep their real values; issue-only rows keep the
  existing carry-forward behaviour.
- The rendered markup distinguishes future rows (class, aria-label, visible
  badge) without relying on colour alone.
"""

from datetime import date, datetime
from datetime import time as dt_time
from datetime import timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from logsheet.models import (
    Airfield,
    DeadlineType,
    Flight,
    Glider,
    Logsheet,
    MaintenanceDeadline,
    MaintenanceIssue,
    Towplane,
    TowplaneCloseout,
)
from members.models import Member

UTC = dt_timezone.utc


class FutureRowFlagTestCase(TestCase):
    """is_future_row reflects the club-local date, not the server date."""

    def setUp(self):
        self.member = Member.objects.create_user(
            username="future_rows_member",
            password="testpass123",
            membership_status="Full Member",
        )
        self.airfield = Airfield.objects.create(name="Future Field", identifier="FUTR")
        self.towplane = Towplane.objects.create(
            name="Future Pawnee", n_number="N1224FR", is_active=True
        )
        self.url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])

    def _get_daily(self):
        client = Client()
        client.force_login(self.member)
        response = client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response

    def _add_closeout(self, day):
        logsheet = Logsheet.objects.create(
            log_date=day,
            airfield=self.airfield,
            duty_officer=self.member,
            created_by=self.member,
        )
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=self.towplane,
            start_tach=100.0,
            end_tach=101.0,
            tach_time=1.0,
        )

    def test_today_is_not_a_future_row(self):
        self._add_closeout(timezone.localdate())
        daily = self._get_daily().context["daily"]
        self.assertEqual(len(daily), 1)
        self.assertFalse(daily[0]["is_future_row"])

    def test_future_day_is_flagged(self):
        self._add_closeout(timezone.localdate() + timedelta(days=1))
        daily = self._get_daily().context["daily"]
        self.assertEqual(len(daily), 1)
        self.assertTrue(daily[0]["is_future_row"])

    def test_past_day_is_not_a_future_row(self):
        self._add_closeout(timezone.localdate() - timedelta(days=1))
        daily = self._get_daily().context["daily"]
        self.assertEqual(len(daily), 1)
        self.assertFalse(daily[0]["is_future_row"])

    @override_settings(TIME_ZONE="Pacific/Honolulu")
    def test_future_flag_uses_club_local_date_at_utc_boundary(self):
        """
        In the club timezone (Honolulu, UTC-10) it is still 22:00 on the 3rd,
        while UTC is already on the 4th. A row dated the 3rd is "today"
        locally and must NOT be flagged future.
        """
        club_day = date(2026, 6, 3)
        # 2026-06-04 08:00 UTC == 2026-06-03 22:00 in Honolulu.
        fixed_now = datetime(2026, 6, 4, 8, 0, tzinfo=UTC)
        self._add_closeout(club_day)

        with mock.patch("django.utils.timezone.now", return_value=fixed_now):
            # Guard: localdate() under the patch must see the club day.
            self.assertEqual(timezone.localdate(), club_day)
            daily = self._get_daily().context["daily"]

        self.assertEqual(len(daily), 1)
        self.assertFalse(daily[0]["is_future_row"])

    @override_settings(TIME_ZONE="Pacific/Honolulu")
    def test_utc_only_future_day_is_flagged_at_boundary(self):
        """The mirror case: a row dated 2026-06-04 is tomorrow in Honolulu."""
        club_day = date(2026, 6, 4)
        fixed_now = datetime(2026, 6, 4, 8, 0, tzinfo=UTC)
        self._add_closeout(club_day)

        with mock.patch("django.utils.timezone.now", return_value=fixed_now):
            self.assertEqual(timezone.localdate(), date(2026, 6, 3))
            daily = self._get_daily().context["daily"]

        self.assertEqual(len(daily), 1)
        self.assertTrue(daily[0]["is_future_row"])


class DeadlineOnlyRowTestCase(TestCase):
    """Deadline-only rows show "—" (None) instead of zeros/carry-forward."""

    def setUp(self):
        self.member = Member.objects.create_user(
            username="deadline_rows_member",
            password="testpass123",
            membership_status="Full Member",
        )
        self.airfield = Airfield.objects.create(
            name="Deadline Field", identifier="DLFR"
        )
        self.towplane = Towplane.objects.create(
            name="Deadline Pawnee", n_number="N1224DL", is_active=True
        )
        self.url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])

    def _get_daily(self):
        client = Client()
        client.force_login(self.member)
        response = client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response

    def test_deadline_only_row_has_none_values_and_flag(self):
        past_day = timezone.localdate() - timedelta(days=5)
        MaintenanceDeadline.objects.create(
            towplane=self.towplane,
            description=DeadlineType.ANNUAL,
            due_date=past_day,
        )

        daily = self._get_daily().context["daily"]
        self.assertEqual(len(daily), 1)
        row = daily[0]
        self.assertEqual(row["day"], past_day)
        self.assertTrue(row["deadline_only"])
        self.assertIsNone(row["glider_tows"])
        self.assertIsNone(row["day_hours"])
        self.assertIsNone(row["cum_hours"])
        self.assertFalse(row["is_future_row"])

    def test_deadline_only_row_does_not_carry_forward_tach(self):
        """Even with a later reading on record, the deadline row shows "—"."""
        flight_day = timezone.localdate() - timedelta(days=10)
        logsheet = Logsheet.objects.create(
            log_date=flight_day,
            airfield=self.airfield,
            duty_officer=self.member,
            created_by=self.member,
        )
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=self.towplane,
            start_tach=100.0,
            end_tach=150.0,
            tach_time=50.0,
        )
        glider = Glider.objects.create(
            competition_number="DL",
            make="Test",
            model="Glider",
            n_number="N1224DLG",
            is_active=True,
        )
        Flight.objects.create(
            logsheet=logsheet,
            pilot=self.member,
            glider=glider,
            towplane=self.towplane,
            tow_pilot=self.member,
            release_altitude=2000,
            launch_time=dt_time(9, 0, 0),
            landing_time=dt_time(10, 30, 0),
        )

        deadline_day = timezone.localdate() - timedelta(days=5)
        MaintenanceDeadline.objects.create(
            towplane=self.towplane,
            description=DeadlineType.ANNUAL,
            due_date=deadline_day,
        )

        daily = self._get_daily().context["daily"]
        deadline_row = next(r for r in daily if r["day"] == deadline_day)
        self.assertIsNone(deadline_row["cum_hours"])
        self.assertIsNone(deadline_row["glider_tows"])

        flight_row = next(r for r in daily if r["day"] == flight_day)
        self.assertEqual(flight_row["glider_tows"], 1)
        self.assertEqual(flight_row["day_hours"], 50.0)
        self.assertEqual(flight_row["cum_hours"], 150.0)

    def test_issue_only_row_keeps_carry_forward(self):
        """Issue-only rows are NOT deadline_only and keep zero/carry values."""
        issue_day = timezone.localdate() - timedelta(days=3)
        MaintenanceIssue.objects.create(
            towplane=self.towplane,
            description="Chipped windscreen",
            report_date=issue_day,
            grounded=False,
            resolved=False,
        )

        daily = self._get_daily().context["daily"]
        self.assertEqual(len(daily), 1)
        row = daily[0]
        self.assertFalse(row.get("deadline_only", False))
        self.assertEqual(row["glider_tows"], 0)
        self.assertEqual(row["day_hours"], 0.0)


class FutureRowTemplateTestCase(TestCase):
    """Rendered markup marks future rows visibly and accessibly."""

    def setUp(self):
        self.member = Member.objects.create_user(
            username="future_tpl_member",
            password="testpass123",
            membership_status="Full Member",
        )
        self.airfield = Airfield.objects.create(name="Tpl Field", identifier="FTPL")
        self.towplane = Towplane.objects.create(
            name="Tpl Pawnee", n_number="N1224FT", is_active=True
        )
        self.url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])

    def test_future_row_renders_class_badge_and_aria_label(self):
        logsheet = Logsheet.objects.create(
            log_date=timezone.localdate() + timedelta(days=2),
            airfield=self.airfield,
            duty_officer=self.member,
            created_by=self.member,
        )
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=self.towplane,
            start_tach=100.0,
            end_tach=102.0,
            tach_time=2.0,
        )

        client = Client()
        client.force_login(self.member)
        response = client.get(self.url)

        self.assertContains(response, "logbook-row-future")
        self.assertContains(response, 'aria-label="Future-dated entry"')
        self.assertContains(response, "Future-dated")

    def test_deadline_only_row_renders_em_dashes(self):
        deadline_day = timezone.localdate() - timedelta(days=1)
        MaintenanceDeadline.objects.create(
            towplane=self.towplane,
            description=DeadlineType.ANNUAL,
            due_date=deadline_day,
        )

        client = Client()
        client.force_login(self.member)
        response = client.get(self.url)

        # The three None columns render as muted em dashes.
        self.assertContains(response, "text-muted")
        self.assertIn("—", response.content.decode())

    def test_future_deadline_keeps_upcoming_badge(self):
        due_date = timezone.localdate() + timedelta(days=14)
        MaintenanceDeadline.objects.create(
            towplane=self.towplane,
            description=DeadlineType.ANNUAL,
            due_date=due_date,
        )

        client = Client()
        client.force_login(self.member)
        response = client.get(self.url)

        self.assertContains(response, "Upcoming")
        self.assertContains(response, "logbook-row-future")
