"""
Tests for the towplane oil-status summary and oil-deadline action contract
(Issue #1224).

Covers:
- The explicit ``action`` contract of ``update_towplane_oil_deadline``:
  "record-change" writes history + due; "correct-due" (also the default when
  ``action`` is missing) writes ONLY the due reading and preserves history.
- Shared validation on BOTH paths (nonfinite, negative, over-max readings).
- record-change guards: future dates, due < tach-at-change, and never
  displacing a newer recorded oil change with an older entry.
- The ``oil_summary`` dict built by ``towplane_logbook`` (statuses, overdue
  magnitude, warning threshold) and the deterministic, null-ignoring
  latest-tach selection.
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from logsheet.models import (
    MAINTENANCE_WARNING_HOURS,
    Airfield,
    Logsheet,
    Towplane,
    TowplaneCloseout,
)
from members.models import Member


class OilDeadlineActionTestCase(TestCase):
    """update_towplane_oil_deadline: action discrimination + validation."""

    def setUp(self):
        self.webmaster = Member.objects.create(
            username="oil_webmaster",
            email="oil_webmaster@example.com",
            membership_status="Full Member",
        )
        group, _created = Group.objects.get_or_create(name="Webmasters")
        self.webmaster.groups.add(group)

        self.towplane = Towplane.objects.create(
            name="Test Pawnee",
            n_number="N1224OA",
            is_active=True,
            next_oil_change_due=Decimal("1000.0"),
        )
        self.url = reverse(
            "logsheet:update_towplane_oil_deadline",
            kwargs={"towplane_id": self.towplane.pk},
        )
        self.client = Client()
        self.client.force_login(self.webmaster)

    def test_correct_due_preserves_oil_change_history(self):
        """The correct-due action never touches last_oil_change_* fields."""
        change_date = timezone.localdate() - timedelta(days=30)
        self.towplane.last_oil_change_date = change_date
        self.towplane.last_oil_change_tach = Decimal("900.0")
        self.towplane.save()

        response = self.client.post(
            self.url,
            data={"action": "correct-due", "next_oil_change_due": "1234.5"},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["new_due"], "1234.5")

        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1234.5"))
        self.assertEqual(self.towplane.last_oil_change_date, change_date)
        self.assertEqual(self.towplane.last_oil_change_tach, Decimal("900.0"))

    def test_missing_action_treated_as_legacy_correct_due(self):
        """Legacy clients posting only next_oil_change_due preserve history."""
        change_date = timezone.localdate() - timedelta(days=10)
        self.towplane.last_oil_change_date = change_date
        self.towplane.last_oil_change_tach = Decimal("800.0")
        self.towplane.save()

        response = self.client.post(self.url, data={"next_oil_change_due": "1500.0"})

        self.assertEqual(response.status_code, 200)
        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1500.0"))
        self.assertEqual(self.towplane.last_oil_change_date, change_date)
        self.assertEqual(self.towplane.last_oil_change_tach, Decimal("800.0"))

    def test_unknown_action_rejected_with_no_writes(self):
        """Any action outside the contract is a 400 and writes nothing."""
        response = self.client.post(
            self.url,
            data={
                "action": "reset-everything",
                "next_oil_change_due": "9999.9",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))

    def test_correct_due_rejects_nonfinite_readings(self):
        """NaN/Infinity strings are rejected on the correct-due path too."""
        for raw in ("NaN", "Infinity", "-Infinity", "sNaN"):
            with self.subTest(raw=raw):
                response = self.client.post(self.url, data={"next_oil_change_due": raw})
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["success"])

        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))

    def test_correct_due_rejects_negative_reading(self):
        response = self.client.post(self.url, data={"next_oil_change_due": "-0.1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("zero or greater", response.json()["error"])

    def test_correct_due_rejects_over_max_reading(self):
        """Readings that do not fit DecimalField(8, 1) are rejected."""
        response = self.client.post(
            self.url, data={"next_oil_change_due": "12345678.9"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("maximum", response.json()["error"])

    def test_record_change_stores_date_and_tach(self):
        """record-change writes date, tach-at-change and due in one go."""
        change_date = timezone.localdate() - timedelta(days=5)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": change_date.isoformat(),
                "last_oil_change_tach": "950.0",
                "next_oil_change_due": "1000.0",
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["change_date"], change_date.isoformat())
        self.assertEqual(payload["change_tach"], "950.0")

        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.last_oil_change_date, change_date)
        self.assertEqual(self.towplane.last_oil_change_tach, Decimal("950.0"))
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))

    def test_record_change_preserves_retrospective_date(self):
        """A retrospective date is stored as entered, not substituted."""
        change_date = timezone.localdate() - timedelta(days=120)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": change_date.isoformat(),
                "last_oil_change_tach": "500.0",
                "next_oil_change_due": "550.0",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.last_oil_change_date, change_date)

    def test_record_change_rejects_future_date(self):
        future = timezone.localdate() + timedelta(days=1)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": future.isoformat(),
                "last_oil_change_tach": "900.0",
                "next_oil_change_due": "950.0",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("future", response.json()["error"])
        self.towplane.refresh_from_db()
        self.assertIsNone(self.towplane.last_oil_change_date)

    def test_record_change_rejects_due_below_tach_at_change(self):
        change_date = timezone.localdate() - timedelta(days=3)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": change_date.isoformat(),
                "last_oil_change_tach": "1000.0",
                "next_oil_change_due": "999.9",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.towplane.refresh_from_db()
        self.assertIsNone(self.towplane.last_oil_change_date)
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))

    def test_record_change_requires_date(self):
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_tach": "900.0",
                "next_oil_change_due": "950.0",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("required", response.json()["error"].lower())

    def test_record_change_rejects_malformed_date(self):
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": "11/02/2026",
                "last_oil_change_tach": "900.0",
                "next_oil_change_due": "950.0",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("YYYY-MM-DD", response.json()["error"])

    def test_record_change_validates_shared_due_rules(self):
        """Shared due validation applies on the record-change path too."""
        change_date = timezone.localdate() - timedelta(days=3)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": change_date.isoformat(),
                "last_oil_change_tach": "900.0",
                "next_oil_change_due": "not-a-number",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.towplane.refresh_from_db()
        self.assertIsNone(self.towplane.last_oil_change_date)

    def test_record_change_rejects_older_entry_over_newer_history(self):
        """An older oil change must not displace a newer recorded one."""
        newer = timezone.localdate() - timedelta(days=10)
        self.towplane.last_oil_change_date = newer
        self.towplane.last_oil_change_tach = Decimal("900.0")
        self.towplane.save()

        older = newer - timedelta(days=20)
        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": older.isoformat(),
                "last_oil_change_tach": "800.0",
                "next_oil_change_due": "850.0",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("older", response.json()["error"])
        self.towplane.refresh_from_db()
        # Neither history nor due reading changed.
        self.assertEqual(self.towplane.last_oil_change_date, newer)
        self.assertEqual(self.towplane.last_oil_change_tach, Decimal("900.0"))
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))

    def test_record_change_same_date_correction_allowed(self):
        """Correcting the SAME recorded change is allowed."""
        change_date = timezone.localdate() - timedelta(days=10)
        self.towplane.last_oil_change_date = change_date
        self.towplane.last_oil_change_tach = Decimal("900.0")
        self.towplane.save()

        response = self.client.post(
            self.url,
            data={
                "action": "record-change",
                "last_oil_change_date": change_date.isoformat(),
                "last_oil_change_tach": "905.0",
                "next_oil_change_due": "1000.0",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.last_oil_change_date, change_date)
        self.assertEqual(self.towplane.last_oil_change_tach, Decimal("905.0"))


class TowplaneOilSummaryTestCase(TestCase):
    """oil_summary built by towplane_logbook (issue #1224 Part A)."""

    def setUp(self):
        self.member = Member.objects.create_user(
            username="oil_summary_member",
            password="testpass123",
            first_name="Oil",
            last_name="Summary",
            membership_status="Full Member",
        )
        self.airfield = Airfield.objects.create(name="Summary Field", identifier="OILS")
        self.towplane = Towplane.objects.create(
            name="Summary Pawnee",
            n_number="N1224OS",
            is_active=True,
        )
        self.url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])
        self.client = Client()
        self.client.force_login(self.member)

    def _get_summary(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.context["oil_summary"]

    def _add_closeout(self, day, end_tach, logsheet=None):
        if logsheet is None:
            logsheet = Logsheet.objects.create(
                log_date=day,
                airfield=self.airfield,
                duty_officer=self.member,
                created_by=self.member,
            )
        return TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=self.towplane,
            start_tach=None if end_tach is None else end_tach - Decimal("1.0"),
            end_tach=end_tach,
            tach_time=Decimal("1.0"),
        )

    def test_summary_no_data(self):
        """No due reading and no closeouts → no-data, nothing fabricated."""
        summary = self._get_summary()
        self.assertEqual(summary["status"], "no-data")
        self.assertIsNone(summary["hours_remaining"])
        self.assertIsNone(summary["current_tach"])
        self.assertIsNone(summary["last_oil_change_date"])

    def test_summary_missing_current_tach(self):
        """A due reading with no flights yet → no-data (hours unknown)."""
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()

        summary = self._get_summary()
        self.assertEqual(summary["status"], "no-data")
        self.assertIsNone(summary["hours_remaining"])

    def test_summary_ok(self):
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(timezone.localdate(), Decimal("950.0"))

        summary = self._get_summary()
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["current_tach"], Decimal("950.0"))
        self.assertEqual(summary["hours_remaining"], Decimal("50.0"))

    def test_summary_warning_at_threshold(self):
        """Exactly MAINTENANCE_WARNING_HOURS remaining is a warning."""
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(
            timezone.localdate(),
            Decimal("1000.0") - Decimal(MAINTENANCE_WARNING_HOURS),
        )

        summary = self._get_summary()
        self.assertEqual(summary["status"], "warning")
        self.assertEqual(summary["hours_remaining"], Decimal("10.0"))
        self.assertEqual(summary["warning_threshold_hours"], MAINTENANCE_WARNING_HOURS)

    def test_summary_just_over_threshold_is_ok(self):
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(
            timezone.localdate(),
            Decimal("1000.0") - Decimal(MAINTENANCE_WARNING_HOURS) - Decimal("0.1"),
        )

        summary = self._get_summary()
        self.assertEqual(summary["status"], "ok")

    def test_summary_due_now_at_zero(self):
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(timezone.localdate(), Decimal("1000.0"))

        summary = self._get_summary()
        self.assertEqual(summary["status"], "due")
        self.assertEqual(summary["hours_remaining"], Decimal("0.0"))

    def test_summary_overdue_reports_positive_magnitude(self):
        """hours_overdue carries the magnitude; hours_remaining stays neg."""
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(timezone.localdate(), Decimal("1002.5"))

        summary = self._get_summary()
        self.assertEqual(summary["status"], "overdue")
        self.assertEqual(summary["hours_remaining"], Decimal("-2.5"))
        self.assertEqual(summary["hours_overdue"], Decimal("2.5"))

    def test_summary_overdue_magnitude_absent_when_not_overdue(self):
        self.towplane.next_oil_change_due = Decimal("1000.0")
        self.towplane.save()
        self._add_closeout(timezone.localdate(), Decimal("900.0"))

        summary = self._get_summary()
        self.assertIsNone(summary["hours_overdue"])

    def test_current_tach_ignores_null_end_tach(self):
        """A later closeout without an end_tach does not erase the reading."""
        day = timezone.localdate() - timedelta(days=2)
        self._add_closeout(day, Decimal("500.0"))
        self._add_closeout(timezone.localdate(), None)

        summary = self._get_summary()
        self.assertEqual(summary["current_tach"], Decimal("500.0"))

    def test_current_tach_deterministic_by_logsheet_id(self):
        """Same-day closeouts resolve by (log_date, logsheet_id), last wins."""
        same_day = timezone.localdate()
        # Logsheet is unique per (log_date, airfield): same-day logsheets must
        # use distinct airfields.
        other_airfield = Airfield.objects.create(
            name="Summary Strip", identifier="OILX"
        )
        logsheets = [
            Logsheet.objects.create(
                log_date=same_day,
                airfield=airfield,
                duty_officer=self.member,
                created_by=self.member,
            )
            for airfield in (self.airfield, other_airfield)
        ]
        # Create out of id order on purpose: the higher logsheet_id wins.
        self._add_closeout(same_day, Decimal("950.0"), logsheet=logsheets[0])
        self._add_closeout(same_day, Decimal("900.0"), logsheet=logsheets[1])

        summary = self._get_summary()
        self.assertEqual(summary["current_tach"], Decimal("900.0"))

    def test_summary_exposes_recorded_change_history(self):
        change_date = timezone.localdate() - timedelta(days=40)
        self.towplane.last_oil_change_date = change_date
        self.towplane.last_oil_change_tach = Decimal("800.0")
        self.towplane.save()

        summary = self._get_summary()
        self.assertEqual(summary["last_oil_change_date"], change_date)
        self.assertEqual(summary["last_oil_change_tach"], Decimal("800.0"))


class TowplaneOilSummaryTemplateTestCase(TestCase):
    """The rendered summary shows 'Not recorded' / badges, never guesses."""

    def setUp(self):
        self.member = Member.objects.create_user(
            username="oil_template_member",
            password="testpass123",
            membership_status="Full Member",
        )
        self.airfield = Airfield.objects.create(name="Tpl Field", identifier="OILT")
        self.towplane = Towplane.objects.create(
            name="Template Pawnee", n_number="N1224OT", is_active=True
        )
        self.url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])
        self.client = Client()
        self.client.force_login(self.member)

    def test_missing_info_renders_not_recorded(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Not recorded")
        self.assertNotContains(response, "Overdue by")

    def test_overdue_renders_magnitude_wording(self):
        self.towplane.next_oil_change_due = Decimal("100.0")
        self.towplane.save()
        Logsheet.objects.create(
            log_date=timezone.localdate(),
            airfield=self.airfield,
            duty_officer=self.member,
            created_by=self.member,
        )
        TowplaneCloseout.objects.create(
            logsheet=Logsheet.objects.order_by("-pk").first(),
            towplane=self.towplane,
            start_tach=Decimal("95.0"),
            end_tach=Decimal("103.0"),
            tach_time=Decimal("8.0"),
        )

        response = self.client.get(self.url)
        self.assertContains(response, "Overdue by 3.0 hours")

    def test_no_raw_template_comment_markup_leaks_into_page(self):
        # Django's {# ... #} comments are single-line only; a multi-line
        # comment renders literally into the page. Guard against that.
        response = self.client.get(self.url)
        self.assertContains(response, "Hours remaining")
        self.assertNotContains(response, "{#")
        self.assertNotContains(response, "#}")
