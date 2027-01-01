"""
Tests for dated oil top-up history (OilAddition, Issue #1224 Part C).

Covers:
- AuthZ: any ACTIVE member may add; only webmasters and the towplane's
  aircraft meister may edit/delete; anonymous users are redirected;
  inactive members get 403 (site's standard active-member guard).
- Server-side validation: units, quantity (rounds to 1dp, rejects
  zero-rounding), optional tach, dates (ISO, not future, retrospective OK).
- Attribution: entered_by on create, updated_by on edit, entered_by kept.
- Top-ups never alter next_oil_change_due or the oil summary.
- Logbook integration: Events column entries, synthetic oil-only rows.
- Period filter + per-unit totals: since-change/year/all/range, range
  inclusivity, and server-side refusal of invalid/reversed/future ranges
  and hand-supplied since-change without a recorded change date.
- Closeout oil entry: idempotent receipts (CloseoutOilReceipt.record),
  oil-form validation branches, the future-logsheet guard, and the
  towplane-change guard on the closeout edit form.
"""

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from logsheet.models import (
    AircraftMeister,
    Airfield,
    CloseoutOilReceipt,
    Logsheet,
    OilAddition,
    StaleCloseoutOilEntry,
    Towplane,
    TowplaneCloseout,
)
from members.models import Member


class OilAdditionTestCase(TestCase):
    """Shared fixtures/helpers for the oil top-up tests."""

    def setUp(self):
        self.pilot = Member.objects.create_user(
            username="oil_pilot",
            password="testpass123",
            first_name="Perry",
            last_name="Pilot",
            membership_status="Full Member",
        )
        self.webmaster = Member.objects.create_user(
            username="oil_webmaster",
            password="testpass123",
            first_name="Wendy",
            last_name="Webmaster",
            membership_status="Full Member",
        )
        group, _created = Group.objects.get_or_create(name="Webmasters")
        group.permissions.add(
            *Permission.objects.filter(
                content_type__app_label="logsheet",
                codename="can_manage_oil_changes",
            )
        )
        self.webmaster.groups.add(group)

        self.meister = Member.objects.create_user(
            username="oil_meister",
            password="testpass123",
            first_name="Marty",
            last_name="Meister",
            membership_status="Full Member",
        )

        self.other_towplane = Towplane.objects.create(
            name="Other Pawnee", n_number="N999OP", is_active=True
        )
        self.other_meister = Member.objects.create_user(
            username="other_meister",
            password="testpass123",
            membership_status="Full Member",
        )

        self.towplane = Towplane.objects.create(
            name="Topup Pawnee",
            n_number="N1224TU",
            is_active=True,
            next_oil_change_due=Decimal("1000.0"),
        )
        AircraftMeister.objects.create(towplane=self.towplane, member=self.meister)
        AircraftMeister.objects.create(
            towplane=self.other_towplane, member=self.other_meister
        )

        self.airfield = Airfield.objects.create(name="Topup Field", identifier="TOPU")

        self.inactive = Member.objects.create_user(
            username="oil_inactive",
            password="testpass123",
            membership_status="Inactive",
        )

        self.add_url = reverse(
            "logsheet:add_towplane_oil_addition",
            kwargs={"towplane_id": self.towplane.pk},
        )
        self.logbook_url = reverse("logsheet:towplane_logbook", args=[self.towplane.pk])

    def update_url(self, addition_id):
        return reverse(
            "logsheet:update_towplane_oil_addition",
            kwargs={"addition_id": addition_id},
        )

    def delete_url(self, addition_id):
        return reverse(
            "logsheet:delete_towplane_oil_addition",
            kwargs={"addition_id": addition_id},
        )

    def login(self, member):
        client = Client()
        client.force_login(member)
        return client

    def make_addition(self, **overrides):
        defaults = dict(
            towplane=self.towplane,
            date=timezone.localdate(),
            quantity=Decimal("4.0"),
            unit="usqt",
            entered_by=self.pilot,
        )
        defaults.update(overrides)
        return OilAddition.objects.create(**defaults)

    def valid_post(self, **overrides):
        data = {
            "date": timezone.localdate().isoformat(),
            "quantity": "4.0",
            "unit": "usqt",
        }
        data.update(overrides)
        return data


class OilAdditionCreateAuthTests(OilAdditionTestCase):
    def test_active_member_can_add(self):
        response = self.login(self.pilot).post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["addition"]["quantity"], "4.0")
        self.assertEqual(payload["addition"]["entered_by"], "Perry Pilot")

        addition = OilAddition.objects.get()
        self.assertEqual(addition.entered_by, self.pilot)
        self.assertIsNone(addition.updated_by)

    def test_anonymous_cannot_add(self):
        response = Client().post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_inactive_member_cannot_add(self):
        # An "Inactive" membership syncs the Django account to is_active=False,
        # which Django's session backend treats as anonymous — so the standard
        # active-member guard redirects to login rather than rendering 403.
        response = self.login(self.inactive).post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_non_active_membership_status_gets_403(self):
        # The guard's explicit 403 branch: an authenticated account whose
        # membership status is not active (set via queryset update so the
        # account's is_active flag was not synced down).
        Member.objects.filter(pk=self.pilot.pk).update(membership_status="Inactive")

        response = self.login(self.pilot).post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_inactive_towplane_is_404(self):
        self.towplane.is_active = False
        self.towplane.save()
        response = self.login(self.pilot).post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 404)

    def test_get_not_allowed(self):
        response = self.login(self.pilot).get(self.add_url)
        self.assertEqual(response.status_code, 405)


class OilAdditionValidationTests(OilAdditionTestCase):
    def _post(self, **overrides):
        client = self.login(self.pilot)
        return client.post(self.add_url, self.valid_post(**overrides))

    def test_invalid_unit_rejected(self):
        response = self._post(unit="gallons")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid unit", response.json()["error"])

    def test_liters_unit_accepted(self):
        response = self._post(unit="L", quantity="2.0")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OilAddition.objects.get().unit, "L")

    def test_quantity_rounds_to_one_decimal(self):
        response = self._post(quantity="4.04")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OilAddition.objects.get().quantity, Decimal("4.0"))

    def test_quantity_rounding_to_zero_rejected(self):
        response = self._post(quantity="0.04")
        self.assertEqual(response.status_code, 400)
        self.assertIn("greater than zero", response.json()["error"])

    def test_zero_and_negative_quantity_rejected(self):
        for raw in ("0", "-2.0"):
            with self.subTest(raw=raw):
                response = self._post(quantity=raw)
                self.assertEqual(response.status_code, 400)

    def test_over_max_quantity_rejected(self):
        response = self._post(quantity="10000.0")
        self.assertEqual(response.status_code, 400)

    def test_nonfinite_quantity_rejected(self):
        for raw in ("NaN", "Infinity"):
            with self.subTest(raw=raw):
                response = self._post(quantity=raw)
                self.assertEqual(response.status_code, 400)

    def test_missing_quantity_rejected(self):
        response = self._post(quantity="")
        self.assertEqual(response.status_code, 400)

    def test_future_date_rejected(self):
        future = timezone.localdate() + timedelta(days=1)
        response = self._post(date=future.isoformat())
        self.assertEqual(response.status_code, 400)
        self.assertIn("future", response.json()["error"])
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_malformed_date_rejected(self):
        response = self._post(date="06/12/2026")
        self.assertEqual(response.status_code, 400)
        self.assertIn("YYYY-MM-DD", response.json()["error"])

    def test_missing_date_rejected(self):
        response = self._post(date="")
        self.assertEqual(response.status_code, 400)

    def test_retrospective_date_stored_as_entered(self):
        past = timezone.localdate() - timedelta(days=45)
        response = self._post(date=past.isoformat())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OilAddition.objects.get().date, past)

    def test_tach_optional(self):
        response = self._post()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(OilAddition.objects.get().tach_at_time)

    def test_negative_tach_rejected(self):
        response = self._post(tach_at_time="-1.0")
        self.assertEqual(response.status_code, 400)

    def test_nonfinite_tach_rejected(self):
        response = self._post(tach_at_time="NaN")
        self.assertEqual(response.status_code, 400)

    def test_valid_tach_stored(self):
        response = self._post(tach_at_time="520.3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OilAddition.objects.get().tach_at_time, Decimal("520.3"))

    def test_note_too_long_rejected(self):
        response = self._post(note="x" * 501)
        self.assertEqual(response.status_code, 400)

    def test_adding_never_changes_oil_change_status(self):
        self._post(quantity="6.0", tach_at_time="990.0")
        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))
        self.assertIsNone(self.towplane.last_oil_change_date)
        self.assertIsNone(self.towplane.last_oil_change_tach)


class OilAdditionEditDeleteAuthTests(OilAdditionTestCase):
    def setUp(self):
        super().setUp()
        self.addition = self.make_addition()

    def test_meister_can_edit(self):
        response = self.login(self.meister).post(
            self.update_url(self.addition.pk),
            self.valid_post(quantity="5.0", unit="L"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "Oil addition updated.")

        self.addition.refresh_from_db()
        self.assertEqual(self.addition.quantity, Decimal("5.0"))
        self.assertEqual(self.addition.unit, "L")

    def test_edit_keeps_entered_by_and_records_updated_by(self):
        self.login(self.meister).post(
            self.update_url(self.addition.pk), self.valid_post(quantity="5.0")
        )
        self.addition.refresh_from_db()
        self.assertEqual(self.addition.entered_by, self.pilot)
        self.assertEqual(self.addition.updated_by, self.meister)

    def test_webmaster_can_edit_and_delete(self):
        client = self.login(self.webmaster)

        edit = client.post(
            self.update_url(self.addition.pk), self.valid_post(note="fixed")
        )
        self.assertEqual(edit.status_code, 200)

        delete = client.post(self.delete_url(self.addition.pk))
        self.assertEqual(delete.status_code, 200)
        self.assertTrue(delete.json()["success"])
        self.assertFalse(OilAddition.objects.filter(pk=self.addition.pk).exists())

    def test_plain_member_cannot_edit_or_delete(self):
        client = self.login(self.pilot)
        edit = client.post(
            self.update_url(self.addition.pk), self.valid_post(quantity="9.0")
        )
        self.assertEqual(edit.status_code, 403)
        self.assertIn("not authorized", edit.json()["error"])

        delete = client.post(self.delete_url(self.addition.pk))
        self.assertEqual(delete.status_code, 403)
        self.assertTrue(OilAddition.objects.filter(pk=self.addition.pk).exists())

    def test_meister_of_other_towplane_cannot_edit_or_delete(self):
        client = self.login(self.other_meister)
        edit = client.post(
            self.update_url(self.addition.pk), self.valid_post(quantity="9.0")
        )
        self.assertEqual(edit.status_code, 403)

        delete = client.post(self.delete_url(self.addition.pk))
        self.assertEqual(delete.status_code, 403)

    def test_anonymous_and_inactive_blocked_on_edit_and_delete(self):
        anon = Client()
        self.assertEqual(
            anon.post(self.update_url(self.addition.pk), self.valid_post()).status_code,
            302,
        )
        self.assertEqual(anon.post(self.delete_url(self.addition.pk)).status_code, 302)

        # Deactivated account: the session backend treats the user as
        # anonymous, so the guard redirects to login (see
        # OilAdditionCreateAuthTests.test_inactive_member_cannot_add).
        inactive = self.login(self.inactive)
        self.assertEqual(
            inactive.post(
                self.update_url(self.addition.pk), self.valid_post()
            ).status_code,
            302,
        )
        self.assertEqual(
            inactive.post(self.delete_url(self.addition.pk)).status_code, 302
        )
        self.assertEqual(self.addition.note, "")

    def test_edit_validates_like_create(self):
        response = self.login(self.meister).post(
            self.update_url(self.addition.pk), self.valid_post(unit="pints")
        )
        self.assertEqual(response.status_code, 400)
        self.addition.refresh_from_db()
        self.assertEqual(self.addition.unit, "usqt")

    def test_edit_never_changes_oil_change_status(self):
        self.login(self.webmaster).post(
            self.update_url(self.addition.pk), self.valid_post(quantity="2.0")
        )
        self.towplane.refresh_from_db()
        self.assertEqual(self.towplane.next_oil_change_due, Decimal("1000.0"))


class OilAdditionLogbookIntegrationTests(OilAdditionTestCase):
    def _get_logbook(self, query=""):
        client = self.login(self.pilot)
        return client.get(f"{self.logbook_url}{query}")

    def test_towplane_closeout_uses_shared_oil_history_and_entry_form(self):
        log_date = timezone.localdate() - timedelta(days=2)
        logsheet = Logsheet.objects.create(
            log_date=log_date,
            airfield=self.airfield,
            duty_officer=self.pilot,
            created_by=self.pilot,
        )
        closeouts = {
            towplane: TowplaneCloseout.objects.create(
                logsheet=logsheet, towplane=towplane
            )
            for towplane in (self.towplane, self.other_towplane)
        }
        self.make_addition(note="Oil added on a different day")
        client = self.login(self.pilot)
        manage_url = reverse("logsheet:manage", args=[logsheet.pk])
        closeout_url = reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])

        response = client.get(closeout_url)
        self.assertContains(response, "Oil added</label>", count=2)
        self.assertNotContains(response, 'id="oilAdditionModal"')
        data = {"form-TOTAL_FORMS": "2", "form-INITIAL_FORMS": "2"}
        target_form = next(
            towform
            for towform in response.context["formset"]
            if towform.instance.towplane == self.towplane
        )
        for towform in response.context["formset"]:
            data[f"{towform.prefix}-id"] = towform.instance.pk
            data[f"{towform.prefix}-towplane"] = towform.instance.towplane_id

        target = closeouts[self.towplane]
        target_prefix = target_form.prefix
        data[f"{target_prefix}-fuel_added"] = "18.0"
        data[f"{target_prefix}-oil-entry_id"] = target_form.oil_form["entry_id"].value()
        data[f"{target_prefix}-oil-quantity"] = "1.5"
        data[f"{target_prefix}-oil-unit"] = "usqt"
        data[f"{target_prefix}-oil-note"] = "Before towing"

        invalid_data = data.copy()
        invalid_data[f"{target_prefix}-end_tach"] = "invalid"
        self.assertEqual(client.post(closeout_url, invalid_data).status_code, 200)
        self.assertFalse(OilAddition.objects.filter(date=log_date).exists())

        self.assertEqual(client.post(closeout_url, data).status_code, 302)
        self.assertEqual(client.post(closeout_url, data).status_code, 302)
        self.assertEqual(OilAddition.objects.filter(date=log_date).count(), 1)
        target.refresh_from_db()
        self.assertEqual(target.fuel_added, Decimal("18.0"))
        revised_data = {
            **data,
            f"{target_prefix}-fuel_added": "19.0",
            f"{target_prefix}-oil-quantity": "2.5",
        }
        response = client.post(closeout_url, revised_data)
        self.assertContains(response, "This oil entry was already saved")
        revised_oil_form = next(
            towform.oil_form
            for towform in response.context["formset"]
            if towform.prefix == target_prefix
        )
        self.assertEqual(revised_oil_form["quantity"].value(), "2.5")
        self.assertEqual(
            OilAddition.objects.get(date=log_date).quantity, Decimal("1.5")
        )
        target.refresh_from_db()
        self.assertEqual(target.fuel_added, Decimal("18.0"))

        response = client.get(closeout_url)
        for towform in response.context["formset"]:
            expected_notes = (
                ["Before towing"] if towform.instance.towplane == self.towplane else []
            )
            self.assertEqual(
                [addition.note for addition in towform.oil_additions], expected_notes
            )
        response = client.get(manage_url)
        self.assertNotContains(response, "Record Oil Added")
        self.assertContains(response, "Before towing")
        self.assertNotContains(response, "Oil added on a different day")
        self.assertContains(client.get(self.logbook_url), "Before towing")

        entry = OilAddition.objects.get(date=log_date)
        deleted = self.login(self.meister).post(self.delete_url(entry.pk))
        self.assertEqual(deleted.status_code, 200)
        replayed = client.post(closeout_url, data)
        self.assertContains(replayed, "This oil entry was already saved")
        self.assertFalse(OilAddition.objects.filter(date=log_date).exists())

    def test_addition_appears_on_flight_day_events(self):
        flight_day = timezone.localdate()
        logsheet = Logsheet.objects.create(
            log_date=flight_day,
            airfield=self.airfield,
            duty_officer=self.pilot,
            created_by=self.pilot,
        )
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=self.towplane,
            start_tach=100.0,
            end_tach=101.0,
            tach_time=1.0,
        )
        self.make_addition(quantity=Decimal("4.0"), note="pre-tow top")

        response = self._get_logbook()
        row = response.context["daily"][0]
        self.assertEqual(len(row["oil"]), 1)
        self.assertEqual(row["oil"][0].quantity, Decimal("4.0"))

        # Events column renders quantity, unit, tach/note and attribution.
        self.assertContains(response, "4.0")
        self.assertContains(response, "pre-tow top")
        self.assertContains(response, "Perry Pilot")

    def test_oil_only_day_creates_synthetic_row(self):
        addition_day = timezone.localdate() - timedelta(days=2)
        self.make_addition(date=addition_day)

        response = self._get_logbook()
        daily = response.context["daily"]
        self.assertEqual(len(daily), 1)
        row = daily[0]
        self.assertTrue(row["deadline_only"])
        self.assertIsNone(row["glider_tows"])
        self.assertIsNone(row["day_hours"])
        self.assertIsNone(row["cum_hours"])

    def test_events_shown_regardless_of_period_filter(self):
        """The period filter governs totals only, not the Events column."""
        old_day = timezone.localdate() - timedelta(days=400)
        self.make_addition(date=old_day)

        response = self._get_logbook("?oil_period=year")
        row = next(r for r in response.context["daily"] if r["day"] == old_day)
        self.assertEqual(len(row["oil"]), 1)

    def test_manage_buttons_only_for_managers(self):
        addition = self.make_addition()

        pilot_page = self._get_logbook()
        self.assertFalse(pilot_page.context["can_manage_oil"])
        # The shared modal JS (gated on can_add_oil, which every active
        # member has) also mentions the button classes and "Edit oil
        # addition", so assert on the per-row rendered button markup.
        self.assertNotContains(pilot_page, f'data-addition-id="{addition.pk}"')

        meister_page = self.login(self.meister).get(self.logbook_url)
        self.assertTrue(meister_page.context["can_manage_oil"])
        self.assertContains(meister_page, f'data-addition-id="{addition.pk}"')


class CloseoutOilReceiptRecordTests(OilAdditionTestCase):
    """Unit tests for the idempotency invariant on CloseoutOilReceipt.record."""

    def _details(self, **overrides):
        details = dict(
            towplane_id=self.towplane.pk,
            date=timezone.localdate(),
            quantity=Decimal("1.5"),
            unit="usqt",
            tach_at_time=None,
            note="Before towing",
            entered_by_id=self.pilot.pk,
        )
        details.update(overrides)
        return details

    def test_fresh_entry_creates_addition_and_receipt(self):
        entry_id = uuid4()
        self.assertTrue(CloseoutOilReceipt.record(entry_id, self._details()))
        addition = OilAddition.objects.get()
        self.assertEqual(addition.closeout_entry_id, entry_id)
        self.assertEqual(addition.quantity, Decimal("1.5"))
        self.assertTrue(CloseoutOilReceipt.objects.filter(pk=entry_id).exists())

    def test_exact_replay_is_a_noop(self):
        entry_id = uuid4()
        details = self._details()
        CloseoutOilReceipt.record(entry_id, details)
        self.assertFalse(CloseoutOilReceipt.record(entry_id, details))
        self.assertEqual(OilAddition.objects.count(), 1)

    def test_replay_after_addition_deleted_raises(self):
        entry_id = uuid4()
        details = self._details()
        CloseoutOilReceipt.record(entry_id, details)
        OilAddition.objects.all().delete()
        with self.assertRaises(StaleCloseoutOilEntry):
            CloseoutOilReceipt.record(entry_id, details)

    def test_replay_with_changed_details_raises(self):
        entry_id = uuid4()
        CloseoutOilReceipt.record(entry_id, self._details())
        with self.assertRaises(StaleCloseoutOilEntry):
            CloseoutOilReceipt.record(entry_id, self._details(quantity=Decimal("2.0")))

    def test_consumed_at_is_recorded(self):
        entry_id = uuid4()
        CloseoutOilReceipt.record(entry_id, self._details())
        self.assertIsNotNone(CloseoutOilReceipt.objects.get().consumed_at)


class CloseoutOilEntryFormTests(OilAdditionTestCase):
    """Coverage for the oil-entry path on the towplane closeout edit form."""

    def _setup(self, towplanes=None, log_date=None):
        """Create a closeout edit form for *towplanes* and return the
        GET-built POST data plus a towplane → form mapping."""
        towplanes = towplanes if towplanes is not None else [self.towplane]
        log_date = log_date or timezone.localdate() - timedelta(days=2)
        logsheet = Logsheet.objects.create(
            log_date=log_date,
            airfield=self.airfield,
            duty_officer=self.pilot,
            created_by=self.pilot,
        )
        for towplane in towplanes:
            TowplaneCloseout.objects.create(logsheet=logsheet, towplane=towplane)
        client = self.login(self.pilot)
        url = reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        data = {
            "form-TOTAL_FORMS": str(len(response.context["formset"])),
            "form-INITIAL_FORMS": str(len(response.context["formset"])),
        }
        forms_by_towplane = {}
        for towform in response.context["formset"]:
            data[f"{towform.prefix}-id"] = towform.instance.pk
            data[f"{towform.prefix}-towplane"] = towform.instance.towplane_id
            forms_by_towplane[towform.instance.towplane] = towform
        return client, url, logsheet, data, forms_by_towplane

    def _oil_fields(self, towform, quantity="1.5"):
        prefix = towform.prefix
        return {
            f"{prefix}-oil-entry_id": towform.oil_form["entry_id"].value(),
            f"{prefix}-oil-quantity": quantity,
            f"{prefix}-oil-unit": "usqt",
        }

    def test_future_logsheet_hides_and_rejects_oil_entry(self):
        future = timezone.localdate() + timedelta(days=1)
        client, url, _logsheet, data, forms = self._setup(
            towplanes=[self.towplane, self.other_towplane], log_date=future
        )
        self.assertNotContains(client.get(url), "Oil added</label>")

        # Oil fields smuggled into the POST bind to nothing — the formset
        # never builds oil forms for a future logsheet — and the closeout
        # itself still saves. Use a fresh entry_id since no form supplied one.
        prefix = forms[self.towplane].prefix
        data[f"{prefix}-oil-entry_id"] = str(uuid4())
        data[f"{prefix}-oil-quantity"] = "1.5"
        data[f"{prefix}-oil-unit"] = "usqt"
        response = client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(OilAddition.objects.count(), 0)
        self.assertEqual(CloseoutOilReceipt.objects.count(), 0)

    def test_oil_without_unit_rejected(self):
        client, url, _logsheet, data, forms = self._setup()
        towform = forms[self.towplane]
        data.update(self._oil_fields(towform))
        del data[f"{towform.prefix}-oil-unit"]
        response = client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a unit.")
        self.assertEqual(OilAddition.objects.count(), 0)
        self.assertEqual(CloseoutOilReceipt.objects.count(), 0)

    def test_oil_without_entry_id_rejected(self):
        client, url, _logsheet, data, forms = self._setup()
        prefix = forms[self.towplane].prefix
        data[f"{prefix}-oil-quantity"] = "1.5"
        data[f"{prefix}-oil-unit"] = "usqt"
        response = client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Reload the closeout before recording oil.")
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_oil_tach_without_quantity_rejected(self):
        client, url, _logsheet, data, forms = self._setup()
        towform = forms[self.towplane]
        prefix = towform.prefix
        data[f"{prefix}-oil-entry_id"] = towform.oil_form["entry_id"].value()
        data[f"{prefix}-oil-tach_at_time"] = "100.0"
        response = client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter how much oil was added.")
        self.assertEqual(OilAddition.objects.count(), 0)

    def test_oil_with_towplane_change_blocked(self):
        client, url, _logsheet, data, forms = self._setup()
        towform = forms[self.towplane]
        data.update(self._oil_fields(towform))
        # Swap the row's towplane in the same POST the oil is recorded on.
        data[f"{towform.prefix}-towplane"] = self.other_towplane.pk
        response = client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Save the towplane change before recording oil.")
        self.assertEqual(OilAddition.objects.count(), 0)
        self.assertEqual(CloseoutOilReceipt.objects.count(), 0)

    def test_oil_recorded_for_multiple_towplanes(self):
        client, url, logsheet, data, forms = self._setup(
            towplanes=[self.towplane, self.other_towplane]
        )
        data.update(self._oil_fields(forms[self.towplane], quantity="1.5"))
        data.update(self._oil_fields(forms[self.other_towplane], quantity="2.5"))
        response = client.post(url, data)
        self.assertEqual(response.status_code, 302)
        additions = list(OilAddition.objects.order_by("quantity"))
        self.assertEqual(
            [(a.towplane_id, a.quantity) for a in additions],
            [
                (self.towplane.pk, Decimal("1.5")),
                (self.other_towplane.pk, Decimal("2.5")),
            ],
        )
        for addition in additions:
            self.assertEqual(addition.date, logsheet.log_date)
            self.assertEqual(addition.entered_by_id, self.pilot.pk)
            self.assertIsNotNone(addition.closeout_entry_id)
        self.assertEqual(CloseoutOilReceipt.objects.count(), 2)


class OilTotalsPeriodFilterTests(OilAdditionTestCase):
    def _get_totals(self, query=""):
        client = self.login(self.pilot)
        return client.get(f"{self.logbook_url}{query}").context["oil_totals"]

    def test_default_period_since_change_when_recorded(self):
        change_date = timezone.localdate() - timedelta(days=30)
        self.towplane.last_oil_change_date = change_date
        self.towplane.save()
        self.make_addition(date=change_date + timedelta(days=5))

        totals = self._get_totals()
        self.assertEqual(totals["period"], "since-change")
        self.assertIsNone(totals["error"])
        self.assertTrue(totals["same_day_note"])

    def test_default_period_year_without_change_date(self):
        totals = self._get_totals()
        self.assertEqual(totals["period"], "year")
        self.assertIsNone(totals["error"])
        self.assertFalse(totals["same_day_note"])
        # The UI cannot offer since-change without a recorded date.
        option = next(
            o for o in totals["period_options"] if o["value"] == "since-change"
        )
        self.assertTrue(option["disabled"])

    def test_invalid_period_falls_back_to_default(self):
        totals = self._get_totals("?oil_period=decade")
        self.assertEqual(totals["period"], "year")

    def test_hand_supplied_since_change_without_change_date_refused(self):
        totals = self._get_totals("?oil_period=since-change")
        self.assertEqual(totals["period"], "year")
        self.assertIsNotNone(totals["error"])
        self.assertIn("not recorded", totals["error"])

    def test_totals_are_per_unit(self):
        change_date = timezone.localdate() - timedelta(days=10)
        self.towplane.last_oil_change_date = change_date
        self.towplane.save()
        self.make_addition(
            date=change_date + timedelta(days=1), quantity=Decimal("4.0"), unit="usqt"
        )
        self.make_addition(
            date=change_date + timedelta(days=2), quantity=Decimal("2.0"), unit="L"
        )
        self.make_addition(
            date=change_date + timedelta(days=3), quantity=Decimal("1.0"), unit="usqt"
        )

        totals = self._get_totals("?oil_period=since-change")
        by_unit = {t["unit"]: t for t in totals["totals"]}
        self.assertEqual(by_unit["usqt"]["total"], "5.0")
        self.assertEqual(by_unit["usqt"]["count"], 2)
        self.assertEqual(by_unit["L"]["total"], "2.0")
        self.assertEqual(by_unit["L"]["count"], 1)

    def test_since_change_includes_additions_on_change_date(self):
        change_date = timezone.localdate() - timedelta(days=10)
        self.towplane.last_oil_change_date = change_date
        self.towplane.save()
        self.make_addition(date=change_date, quantity=Decimal("3.0"))
        self.make_addition(
            date=change_date - timedelta(days=1), quantity=Decimal("9.0")
        )

        totals = self._get_totals("?oil_period=since-change")
        self.assertEqual(len(totals["totals"]), 1)
        self.assertEqual(totals["totals"][0]["total"], "3.0")

    def test_year_filter_excludes_last_year(self):
        last_year = date(timezone.localdate().year - 1, 6, 15)
        self.make_addition(date=last_year, quantity=Decimal("2.0"))

        totals = self._get_totals("?oil_period=year")
        self.assertEqual(totals["totals"], [])

        totals_all = self._get_totals("?oil_period=all")
        self.assertEqual(totals_all["totals"][0]["total"], "2.0")

    def test_range_includes_both_boundary_days(self):
        today = timezone.localdate()
        day_from = today - timedelta(days=4)
        day_to = today - timedelta(days=1)
        self.make_addition(date=day_from, quantity=Decimal("1.0"))
        self.make_addition(date=day_to, quantity=Decimal("2.0"))
        self.make_addition(date=day_from - timedelta(days=1), quantity=Decimal("8.0"))
        self.make_addition(date=today, quantity=Decimal("9.0"))

        totals = self._get_totals(
            f"?oil_period=range&from={day_from.isoformat()}&to={day_to.isoformat()}"
        )
        self.assertEqual(totals["period"], "range")
        self.assertEqual(totals["from"], day_from)
        self.assertEqual(totals["to"], day_to)
        self.assertIsNone(totals["error"])
        self.assertEqual(totals["totals"][0]["total"], "3.0")

    def test_reversed_range_rejected_with_fallback(self):
        today = timezone.localdate()
        totals = self._get_totals(
            f"?oil_period=range&from={today.isoformat()}&to={(today - timedelta(days=3)).isoformat()}"
        )
        self.assertEqual(totals["period"], "year")
        self.assertIn("after the end date", totals["error"])

    def test_malformed_range_rejected_with_fallback(self):
        totals = self._get_totals("?oil_period=range&from=not-a-date&to=2026-06-01")
        self.assertEqual(totals["period"], "year")
        self.assertIn("valid start and end dates", totals["error"])

    def test_missing_range_bounds_rejected_with_fallback(self):
        totals = self._get_totals("?oil_period=range&from=2026-01-01")
        self.assertEqual(totals["period"], "year")
        self.assertIsNotNone(totals["error"])

    def test_future_range_rejected_with_fallback(self):
        today = timezone.localdate()
        totals = self._get_totals(
            f"?oil_period=range&from={today.isoformat()}&to={(today + timedelta(days=2)).isoformat()}"
        )
        self.assertEqual(totals["period"], "year")
        self.assertIn("future", totals["error"])

    def test_range_fallback_respects_recorded_change_date(self):
        """With a change date recorded, the fallback default is since-change."""
        change_date = timezone.localdate() - timedelta(days=30)
        self.towplane.last_oil_change_date = change_date
        self.towplane.save()

        totals = self._get_totals("?oil_period=range&from=bogus")
        self.assertEqual(totals["period"], "since-change")
        self.assertIsNotNone(totals["error"])


class OilContextPermissionTests(OilAdditionTestCase):
    """Regression tests for PR #1229 review round 1 findings."""

    def test_inactive_status_meister_loses_manage_ui(self):
        # can_manage_oil must apply the same active-membership gate the
        # @active_member_required endpoints enforce; a meister whose
        # membership status is no longer active (account is_active not
        # synced down, hence the queryset update) must not see edit/delete
        # controls that would 403 on submit.
        Member.objects.filter(pk=self.meister.pk).update(membership_status="Inactive")
        page = self.login(self.meister).get(self.logbook_url)
        self.assertFalse(page.context["can_manage_oil"])
        self.assertFalse(page.context["can_add_oil"])

    def test_viewers_without_oil_permission_get_period_filter_js(self):
        # The totals period form renders for every viewer, so the
        # custom-range toggle script must render too — otherwise selecting
        # "Custom range" leaves the From/To inputs hidden with no way to
        # reveal them.
        response = Client().get(self.logbook_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "oil-period-select")
        self.assertContains(response, "periodSelect")

    def test_oil_modal_form_carries_its_own_csrf_token(self):
        # The modal JS reads the token from a [name=csrfmiddlewaretoken]
        # input. base.html only renders one inside the logout forms, which
        # are hidden in kiosk sessions — so the modal form must embed its
        # own token (mirroring maintenance_deadlines.html).
        response = self.login(self.pilot).get(self.logbook_url)
        content = response.content.decode()
        form_start = content.index('id="oilAdditionForm"')
        segment = content[form_start : form_start + 400]
        self.assertIn("csrfmiddlewaretoken", segment)
        self.assertContains(response, '<label for="oil-addition-date"')
        self.assertContains(response, f'max="{timezone.localdate().isoformat()}"')

    def test_kiosk_session_gets_oil_ui_matching_endpoints(self):
        # Round-2 finding: @active_member_required lets kiosk sessions
        # through regardless of membership_status (Issue #486), so the
        # logbook flags must apply the same bypass — otherwise the UI hides
        # controls the endpoints would accept.
        Member.objects.filter(pk=self.pilot.pk).update(membership_status="Inactive")
        client = self.login(self.pilot)
        session = client.session
        session["is_kiosk_authenticated"] = True
        session.save()

        page = client.get(self.logbook_url)
        self.assertTrue(page.context["can_add_oil"])
        self.assertFalse(page.context["can_manage_oil"])

        # The endpoint really does accept from this kiosk session.
        response = client.post(self.add_url, self.valid_post())
        self.assertEqual(response.status_code, 200)

    def test_kiosk_meister_keeps_manage_ui(self):
        # A kiosk session belonging to the towplane's meister may also
        # edit/delete, because the endpoints' manage guard (membership
        # bypass + _can_manage_oil_addition role check) permits it.
        Member.objects.filter(pk=self.meister.pk).update(membership_status="Inactive")
        client = self.login(self.meister)
        session = client.session
        session["is_kiosk_authenticated"] = True
        session.save()

        page = client.get(self.logbook_url)
        self.assertTrue(page.context["can_manage_oil"])
        self.assertTrue(page.context["can_add_oil"])
