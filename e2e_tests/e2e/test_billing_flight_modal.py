from datetime import date, time
from decimal import Decimal

from e2e_tests.e2e.conftest import DjangoPlaywrightTestCase
from logsheet.models import Airfield, Flight, Glider, Logsheet
from siteconfig.models import SiteConfiguration


class TestBillingFlightModalE2E(DjangoPlaywrightTestCase):
    """The billing flight-details modal fetches flight content asynchronously.

    Covers the shared ``billing_flight_modal.html`` interaction: a successful
    fetch (details + logsheet link), a failed fetch (retry alert instead of
    stale or empty content), and reopening the modal for another flight so
    stale content cannot go unnoticed.
    """

    MODAL_BODY = "#billing-flight-modal [data-flight-modal-body]"

    def setUp(self):
        super().setUp()

        # The app registers a service worker that calls skipWaiting()/
        # clients.claim() and answers fetch events. While that worker is
        # active, page.route() cannot intercept the page's requests, so a
        # failed fetch cannot be simulated. Recreate the context with the
        # service worker blocked so route interception is deterministic.
        self.page.close()
        self.context.close()
        self.context = self.browser.new_context(service_workers="block")
        self.page = self.context.new_page()

        SiteConfiguration.objects.all().delete()
        SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.org",
            club_abbreviation="TC",
        )

        self.duty_officer = self.create_test_member(
            username="do_flight_modal",
            first_name="Duty",
            last_name="Officer",
            duty_officer=True,
        )
        self.pilot_alpha = self.create_test_member(
            username="pilot_alpha",
            first_name="Alpha",
            last_name="Aviator",
        )
        self.pilot_bea = self.create_test_member(
            username="pilot_bea",
            first_name="Bea",
            last_name="Bonanza",
        )

        self.airfield = Airfield.objects.create(
            identifier="E2EF", name="E2E Modal Field"
        )
        self.glider = Glider.objects.create(
            make="Schleicher",
            model="ASK-21",
            n_number="N900SM",
            competition_number="SM",
            seats=2,
            is_active=True,
        )
        self.logsheet = Logsheet.objects.create(
            log_date=date.today(),
            airfield=self.airfield,
            created_by=self.duty_officer,
            duty_officer=self.duty_officer,
        )

        self.flight_a = self._make_flight(self.pilot_alpha, time(10, 0), time(10, 30))
        self.flight_b = self._make_flight(self.pilot_bea, time(14, 0), time(14, 45))

        self.logsheet.finalized = True
        self.logsheet.save(update_fields=["finalized"])

    def _make_flight(self, pilot, launch_time, landing_time):
        return Flight.objects.create(
            logsheet=self.logsheet,
            pilot=pilot,
            glider=self.glider,
            flight_type="dual",
            launch_time=launch_time,
            landing_time=landing_time,
            release_altitude=3000,
            tow_cost_actual=Decimal("30.00"),
        )

    def _flight_button(self, flight):
        return f'button[data-flight-url="/logsheet/flight/{flight.pk}/view/"]'

    def _open_finances_page(self):
        self.login(username="do_flight_modal")
        self.page.goto(
            f"{self.live_server_url}/logsheet/manage/{self.logsheet.pk}/finances/"
        )

    def test_modal_fetches_flight_details_and_logsheet_link(self):
        self._open_finances_page()

        self.page.click(self._flight_button(self.flight_a))
        self.page.wait_for_selector("#billing-flight-modal.show")

        # Wait for the async fetch to replace the loading placeholder.
        self.page.wait_for_selector(
            f'{self.MODAL_BODY}:has-text("{self.glider.n_number}")'
        )

        title = self.page.text_content("#billing-flight-title") or ""
        assert title.strip() == f"Flight #{self.flight_a.pk}"

        body_text = self.page.text_content(self.MODAL_BODY) or ""
        assert "Alpha" in body_text  # pilot of flight A
        assert "10:00" in body_text  # takeoff time of flight A
        assert "Logbook costs" in body_text

        link = self.page.query_selector(
            "#billing-flight-modal [data-flight-modal-logsheet]"
        )
        assert link is not None
        assert not link.is_hidden()
        # The script copies the fragment's data-logsheet-url attribute as-is.
        assert link.get_attribute("href") == f"/logsheet/manage/{self.logsheet.pk}/"

    def test_modal_shows_retry_alert_when_fetch_fails(self):
        self._open_finances_page()

        # Intercept the fragment request and fail it, as a server error would.
        # (The service worker is blocked in setUp so this route is honored.)
        self.page.route(
            f"**/logsheet/flight/{self.flight_a.pk}/view/",
            lambda route: route.fulfill(
                status=500,
                body="<html><body>Internal Server Error</body></html>",
                content_type="text/html",
            ),
        )

        self.page.click(self._flight_button(self.flight_a))
        self.page.wait_for_selector("#billing-flight-modal.show")
        alert = self.page.wait_for_selector(
            f'{self.MODAL_BODY} p.alert-warning[role="alert"]'
        )
        assert alert is not None

        alert_text = alert.text_content() or ""
        assert "Close this window" in alert_text
        body_text = self.page.text_content(self.MODAL_BODY) or ""
        assert self.glider.n_number not in body_text

    def test_reopening_for_another_flight_replaces_stale_details(self):
        self._open_finances_page()

        self.page.click(self._flight_button(self.flight_a))
        self.page.wait_for_selector("#billing-flight-modal.show")
        self.page.wait_for_selector(f'{self.MODAL_BODY}:has-text("Alpha")')

        self.page.click("#billing-flight-modal .btn-close")
        self.page.wait_for_selector("#billing-flight-modal:not(.show)")

        self.page.click(self._flight_button(self.flight_b))
        self.page.wait_for_selector(f'{self.MODAL_BODY}:has-text("Bea")')

        title = self.page.text_content("#billing-flight-title") or ""
        assert title.strip() == f"Flight #{self.flight_b.pk}"

        body_text = self.page.text_content(self.MODAL_BODY) or ""
        assert "Alpha" not in body_text  # flight A content must be gone
        assert "14:00" in body_text  # flight B takeoff time

        link = self.page.query_selector(
            "#billing-flight-modal [data-flight-modal-logsheet]"
        )
        assert link is not None
        assert not link.is_hidden()
