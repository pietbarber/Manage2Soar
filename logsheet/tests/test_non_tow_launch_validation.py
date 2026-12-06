"""
Tests for non-tow launch method validation (self-launch, winch, other).

Validates that flights with launch_method != 'tow' do not require:
- Tow pilot
- Towplane (or only require virtual towplanes)
- Tach times/fuel data in closeout

Issue #623: Logsheet: Self-Launch or Winch, no towpilots
"""

from datetime import date, time
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from logsheet.models import (
    Airfield,
    Flight,
    Glider,
    Logsheet,
    LogsheetCloseout,
    LogsheetPayment,
    LogsheetTowplane,
    Towplane,
    TowplaneCloseout,
    TowplaneRentalCharge,
)
from members.models import Member
from siteconfig.models import (
    BillingPricingMode,
    MembershipBillingRule,
    MembershipStatus,
    SiteConfiguration,
)


@pytest.fixture
def airfield(db):
    """Create test airfield."""
    return Airfield.objects.create(name="Test Field", identifier="TST")


@pytest.fixture
def glider(db):
    """Create test glider."""
    return Glider.objects.create(
        make="Test",
        model="Glider",
        n_number="G-TEST",
        club_owned=True,
        rental_rate=50.00,
    )


@pytest.fixture
def private_glider(db):
    """Create privately-owned glider."""
    return Glider.objects.create(
        make="Private",
        model="Glider",
        n_number="G-PRIV",
        club_owned=False,
        rental_rate=0.00,
    )


@pytest.fixture
def towplane(db):
    """Create regular towplane."""
    return Towplane.objects.create(
        name="Test Towplane",
        n_number="N12345",
        is_active=True,
        club_owned=True,
    )


@pytest.fixture
def virtual_towplane_self(db):
    """Create virtual towplane for self-launch."""
    return Towplane.objects.create(
        name="Self-Launch",
        n_number="SELF",
        is_active=True,
        club_owned=False,
    )


@pytest.fixture
def virtual_towplane_winch(db):
    """Create virtual towplane for winch."""
    return Towplane.objects.create(
        name="Winch",
        n_number="WINCH",
        is_active=True,
        club_owned=False,
    )


@pytest.fixture
def virtual_towplane_other(db):
    """Create virtual towplane for other."""
    return Towplane.objects.create(
        name="Other",
        n_number="OTHER",
        is_active=True,
        club_owned=False,
    )


@pytest.fixture
def pilot(db):
    """Create pilot member."""
    return Member.objects.create(
        username="pilot",
        first_name="Test",
        last_name="Pilot",
        membership_status="Full Member",
    )


@pytest.fixture
def tow_pilot(db):
    """Create tow pilot member."""
    return Member.objects.create(
        username="towpilot",
        first_name="Tow",
        last_name="Pilot",
        membership_status="Full Member",
        towpilot=True,
    )


@pytest.fixture
def duty_officer(db):
    """Create duty officer member."""
    return Member.objects.create(
        username="do",
        first_name="Duty",
        last_name="Officer",
        membership_status="Full Member",
        duty_officer=True,
    )


@pytest.fixture
def duty_instructor(db):
    """Create duty instructor member."""
    return Member.objects.create(
        username="instructor",
        first_name="Duty",
        last_name="Instructor",
        membership_status="Full Member",
        instructor=True,
    )


@pytest.fixture
def logsheet(db, airfield, pilot, duty_officer, duty_instructor):
    """Create test logsheet."""
    return Logsheet.objects.create(
        log_date=date.today(),
        airfield=airfield,
        created_by=pilot,
        duty_officer=duty_officer,
        duty_instructor=duty_instructor,
    )


class TestFlightRequiresTow:
    """Test Flight.requires_tow property."""

    def test_towplane_launch_requires_tow(self, db, logsheet, pilot, glider):
        """Towplane launches require tow pilot and towplane."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
        )
        assert flight.requires_tow is True

    def test_winch_launch_does_not_require_tow(self, db, logsheet, pilot, glider):
        """Winch launches do not require tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
        )
        assert flight.requires_tow is False

    def test_self_launch_does_not_require_tow(self, db, logsheet, pilot, glider):
        """Self-launches do not require tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.SELF,
        )
        assert flight.requires_tow is False

    def test_other_launch_does_not_require_tow(self, db, logsheet, pilot, glider):
        """Other launches do not require tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.OTHER,
        )
        assert flight.requires_tow is False

    def test_virtual_towplane_overrides_launch_method(
        self, db, logsheet, pilot, glider, virtual_towplane_self
    ):
        """Flight with virtual towplane (SELF) doesn't require tow pilot, even with default launch_method.

        This tests the real-world scenario where a user selects "Self-Launch (SELF)"
        as the towplane in the UI, but launch_method remains at its default of "tow".
        """
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,  # Default value
            towplane=virtual_towplane_self,  # But virtual towplane selected
        )
        assert flight.requires_tow is False


class TestFlightIncomplete:
    """Test Flight.is_incomplete() with different launch methods."""

    def test_towplane_incomplete_without_tow_pilot(
        self, db, logsheet, pilot, glider, towplane
    ):
        """Towplane launch is incomplete without tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=3000,
            towplane=towplane,
            # No tow_pilot
        )
        assert flight.is_incomplete() is True
        assert "tow pilot" in flight.get_missing_fields()

    def test_winch_complete_without_tow_pilot(
        self, db, logsheet, pilot, glider, virtual_towplane_winch
    ):
        """Winch launch is complete without tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
            # No tow_pilot - this is OK for winch
        )
        assert flight.is_incomplete() is False
        assert "tow pilot" not in flight.get_missing_fields()
        assert "towplane" not in flight.get_missing_fields()

    def test_self_launch_complete_without_tow_pilot(
        self, db, logsheet, pilot, glider, virtual_towplane_self
    ):
        """Self-launch is complete without tow pilot."""
        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.SELF,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=0,  # Self-launch typically has 0 release altitude
            towplane=virtual_towplane_self,
            # No tow_pilot - this is OK for self-launch
        )
        assert flight.is_incomplete() is False
        assert "tow pilot" not in flight.get_missing_fields()


class TestTowplaneIsVirtual:
    """Test Towplane.is_virtual property."""

    def test_regular_towplane_not_virtual(self, db, towplane):
        """Regular towplane with N-number is not virtual."""
        assert towplane.is_virtual is False

    def test_self_launch_is_virtual(self, db, virtual_towplane_self):
        """SELF towplane is virtual."""
        assert virtual_towplane_self.is_virtual is True

    def test_winch_is_virtual(self, db, virtual_towplane_winch):
        """WINCH towplane is virtual."""
        assert virtual_towplane_winch.is_virtual is True

    def test_other_is_virtual(self, db, virtual_towplane_other):
        """OTHER towplane is virtual."""
        assert virtual_towplane_other.is_virtual is True

    def test_virtual_case_insensitive(self, db):
        """Virtual N-numbers are case-insensitive."""
        towplane_lower = Towplane.objects.create(
            name="Self", n_number="self", is_active=True
        )
        towplane_mixed = Towplane.objects.create(
            name="Self", n_number="SeLf", is_active=True
        )
        assert towplane_lower.is_virtual is True
        assert towplane_mixed.is_virtual is True


@pytest.mark.django_db
class TestManageLogsheetTowPilotDisplay:
    def test_manage_view_displays_tow_pilot_for_flight(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        duty_officer,
    ):
        tow_pilot_member = Member.objects.create(
            username="grid_towpilot",
            first_name="Grid",
            last_name="Towpilot",
            membership_status="Full Member",
            towpilot=True,
        )

        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=3000,
            towplane=towplane,
            tow_pilot=tow_pilot_member,
        )

        client.force_login(duty_officer)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))
        response_body = response.content.decode()

        assert response.status_code == 200
        assert towplane.n_number in response_body
        assert "Grid Towpilot" in response_body


@pytest.mark.django_db
class TestFinalizationWithNonTowFlights:
    """Test logsheet finalization with non-tow launch methods."""

    def test_finalization_without_logsheet_tow_pilot_when_no_tow_flights(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
        duty_instructor,
    ):
        """Can finalize logsheet without tow_pilot if all flights are winch/self/other."""
        virtual_towplane_winch.n_number = "winch"
        virtual_towplane_winch.save(update_fields=["n_number"])

        # Create winch flight without tow pilot
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )

        # Create closeout (required for finalization)
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should succeed even without logsheet.tow_pilot
        client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is True

    def test_finalize_succeeds_without_duty_officer_and_instructor(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
    ):
        """Issue #1044: finalize succeeds even when duty officer and instructor are blank.

        Duty officer and instructor are now optional — finalization proceeds and
        surfaces a soft warning rather than a hard block.
        """
        # Create winch flight (no towplane launch, so tow pilot is not required)
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )

        # Create closeout (required for finalization)
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # Clear duty officer and instructor (ad-hoc day with no formal crew)
        logsheet.duty_officer = None
        logsheet.duty_instructor = None
        logsheet.save()

        # Log in as an active member (not necessarily a duty officer)
        client.force_login(duty_officer)

        # Attempt finalization - should succeed even with no duty officer/instructor
        response = client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is True

        # A soft warning should be surfaced, not a hard "Cannot finalize" error
        messages = list(get_messages(response.wsgi_request))
        message_text = " ".join(str(m) for m in messages)
        assert "Cannot finalize" not in message_text
        assert "Duty Officer" in message_text
        assert "Instructor" in message_text
        assert "were recorded" in message_text
        assert "will not by itself prevent finalization" in message_text
        assert "other validation checks still apply" in message_text

    def test_manage_finalize_enqueues_summary_email(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
        duty_instructor,
        django_capture_on_commit_callbacks,
    ):
        """Finalizing via manage view should enqueue the summary email job."""
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )
        LogsheetCloseout.objects.create(logsheet=logsheet)
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        client.force_login(duty_officer)
        with patch(
            "logsheet.views.enqueue_finalization_summary_email_job"
        ) as mock_enqueue:
            with django_capture_on_commit_callbacks(execute=True):
                client.post(
                    reverse("logsheet:manage", args=[logsheet.pk]),
                    {"finalize": "true"},
                    follow=True,
                )

        logsheet.refresh_from_db()
        assert logsheet.finalized is True
        mock_enqueue.assert_called_once_with(logsheet.pk)

    def test_manage_finalize_locks_instruction_fee_actual(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
        duty_instructor,
    ):
        """Manage-view finalization should snapshot instruction_fee_actual."""
        status, _ = MembershipStatus.objects.get_or_create(
            name="Full Member",
            defaults={"is_active": True},
        )
        MembershipBillingRule.objects.update_or_create(
            membership_status=status,
            defaults={
                "is_active": True,
                "charge_instruction_per_instructed_flight": True,
                "instruction_flat_fee_per_flight": Decimal("18.00"),
            },
        )

        config = SiteConfiguration.objects.first() or SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.org",
            club_abbreviation="TC",
        )
        config.billing_rules_enabled = True
        config.instructor_time_charges_enabled = True
        config.billing_pricing_mode = BillingPricingMode.MATRIX
        config.billing_app_enabled = True
        config.save(
            update_fields=[
                "billing_rules_enabled",
                "instructor_time_charges_enabled",
                "billing_pricing_mode",
                "billing_app_enabled",
            ]
        )

        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            instructor=duty_instructor,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )

        LogsheetCloseout.objects.create(logsheet=logsheet)
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        client.force_login(duty_officer)
        client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        flight.refresh_from_db()
        assert logsheet.finalized is True
        assert flight.instruction_fee_actual == Decimal("18.00")

    def test_manage_finalize_locks_capped_rental_cost_actual(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
        duty_instructor,
    ):
        """Manage-view finalization should snapshot capped rental cost."""
        glider.rental_rate = Decimal("50.00")
        glider.max_rental_rate = Decimal("120.00")
        glider.save(update_fields=["rental_rate", "max_rental_rate"])

        config = SiteConfiguration.objects.first() or SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.org",
            club_abbreviation="TC",
        )
        config.billing_app_enabled = True
        config.save(update_fields=["billing_app_enabled"])

        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(13, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )

        LogsheetCloseout.objects.create(logsheet=logsheet)
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        client.force_login(duty_officer)
        client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        flight.refresh_from_db()
        assert logsheet.finalized is True
        assert flight.rental_cost == Decimal("120.00")
        assert flight.rental_cost_actual == Decimal("120.00")

    def test_flight_modal_uses_effective_capped_rental_cost(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
    ):
        """Flight detail modal should display capped rental when actual is over cap."""
        logsheet.finalized = True
        logsheet.save(update_fields=["finalized"])

        glider.rental_rate = Decimal("37.00")
        glider.max_rental_rate = Decimal("111.00")
        glider.save(update_fields=["rental_rate", "max_rental_rate"])

        flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(13, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
            rental_cost_actual=Decimal("137.00"),
        )

        client.force_login(duty_officer)
        response = client.get(
            reverse("logsheet:flight_view", args=[flight.pk]),
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Rental Cost:" in content
        assert "111.00" in content

    def test_manage_finalize_already_finalized_does_not_reenqueue(
        self,
        client,
        logsheet,
        duty_officer,
        duty_instructor,
        django_capture_on_commit_callbacks,
    ):
        """Repeat finalize POST should not enqueue summary email job again."""
        logsheet.finalized = True
        logsheet.save(update_fields=["finalized"])

        client.force_login(duty_officer)
        with patch(
            "logsheet.views.enqueue_finalization_summary_email_job"
        ) as mock_enqueue:
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(
                    reverse("logsheet:manage", args=[logsheet.pk]),
                    {"finalize": "true"},
                    follow=True,
                )

        messages = list(get_messages(response.wsgi_request))
        assert any("already been finalized" in str(m) for m in messages)
        mock_enqueue.assert_not_called()

    def test_finalization_requires_tow_pilot_when_tow_flights_exist(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """Finalization requires logsheet.tow_pilot if any towplane flights exist."""
        # Create towplane flight
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=3000,
            towplane=towplane,
            tow_pilot=tow_pilot,
        )

        # Create closeout
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create towplane closeout
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=100.0,
            end_tach=101.5,
            fuel_added=10.0,
        )

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # Remove logsheet tow pilot
        logsheet.tow_pilot = None
        logsheet.save()

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should fail without tow_pilot
        response = client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is False

        # Check error message
        messages = list(get_messages(response.wsgi_request))
        assert any("Missing duty crew" in str(m) for m in messages)
        assert any("Tow Pilot" in str(m) for m in messages)


@pytest.mark.django_db
class TestCloseoutValidationWithVirtualTowplanes:
    """Test that virtual towplanes (SELF, WINCH, OTHER) don't require closeout data."""

    def test_virtual_towplane_skips_closeout_validation(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_winch,
        duty_officer,
        duty_instructor,
    ):
        """Virtual towplanes don't need closeout entries."""
        # Create winch flight
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.WINCH,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=1000,
            towplane=virtual_towplane_winch,
        )

        # Create closeout
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # NO TowplaneCloseout created - should still finalize

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should succeed without towplane closeout
        client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is True

    def test_regular_towplane_requires_closeout_validation(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """Regular towplanes require closeout entries."""
        # Set logsheet tow pilot
        logsheet.tow_pilot = tow_pilot
        logsheet.save()

        # Create towplane flight
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=3000,
            towplane=towplane,
            tow_pilot=tow_pilot,
        )

        # Create closeout
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # NO TowplaneCloseout created - finalization should fail

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should fail without towplane closeout
        response = client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is False

        # Check error message
        messages = list(get_messages(response.wsgi_request))
        assert any("Missing closeout data" in str(m) for m in messages)


@pytest.mark.django_db
class TestSelfLaunchCloseoutRequirement:
    """Test that SELF towplane closeout is only required for club-owned gliders."""

    def test_self_launch_with_club_glider_requires_closeout(
        self,
        client,
        logsheet,
        pilot,
        glider,
        virtual_towplane_self,
        duty_officer,
        duty_instructor,
    ):
        """SELF with club-owned glider requires closeout for Hobbs tracking."""
        # Create self-launch flight with club-owned glider
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,  # club_owned=True
            launch_method=Flight.LaunchMethod.SELF,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=0,
            towplane=virtual_towplane_self,
        )

        # Create closeout
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # NO TowplaneCloseout created - finalization should fail
        # because club glider needs Hobbs tracking

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should fail without SELF closeout
        response = client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is False

        # Check error message
        messages = list(get_messages(response.wsgi_request))
        assert any("Missing closeout data" in str(m) for m in messages)

    def test_self_launch_with_private_glider_skips_closeout(
        self,
        client,
        logsheet,
        pilot,
        private_glider,
        virtual_towplane_self,
        duty_officer,
        duty_instructor,
    ):
        """SELF with privately-owned glider does not require closeout."""
        # Create self-launch flight with privately-owned glider
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=private_glider,  # club_owned=False
            launch_method=Flight.LaunchMethod.SELF,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=0,
            towplane=virtual_towplane_self,
        )

        # Create closeout
        LogsheetCloseout.objects.create(logsheet=logsheet)

        # Create payment
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

        # NO TowplaneCloseout created - should still finalize
        # because private glider doesn't need Hobbs tracking

        # Log in as duty officer
        client.force_login(duty_officer)

        # Attempt finalization - should succeed without SELF closeout
        client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )

        logsheet.refresh_from_db()
        assert logsheet.finalized is True


@pytest.mark.django_db
class TestOrphanCloseoutFinalization:
    """Issue #1122: an orphan towplane closeout row (no flight, no rental)
    must not block finalization, while towplanes that actually flew or carry
    rental charges still require closeout data."""

    @staticmethod
    def _setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot):
        """Create a tow flight on the logsheet plus the supporting rows."""
        logsheet.tow_pilot = tow_pilot
        logsheet.save()
        Flight.objects.create(
            logsheet=logsheet,
            pilot=pilot,
            glider=glider,
            launch_method=Flight.LaunchMethod.TOWPLANE,
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            release_altitude=3000,
            towplane=towplane,
            tow_pilot=tow_pilot,
        )
        LogsheetCloseout.objects.create(logsheet=logsheet)
        LogsheetPayment.objects.create(
            logsheet=logsheet, member=pilot, payment_method="cash"
        )

    @staticmethod
    def _create_orphan_towplane():
        """Create a second towplane that will not fly."""
        return Towplane.objects.create(
            name="Orphan Towplane",
            n_number="N98765",
            is_active=True,
            club_owned=True,
        )

    @staticmethod
    def _attempt_finalize(client, logsheet, duty_officer):
        """POST the finalize action and refresh the logsheet."""
        client.force_login(duty_officer)
        response = client.post(
            reverse("logsheet:manage", args=[logsheet.pk]),
            {"finalize": "true"},
            follow=True,
        )
        logsheet.refresh_from_db()
        return response

    def test_orphan_empty_closeout_does_not_block_finalization(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """A stale closeout row with no flight and no rental must not block."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        # Complete closeout for the towplane that actually flew
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        # Stale empty closeout for the orphan (no flight, no rental)
        TowplaneCloseout.objects.create(logsheet=logsheet, towplane=orphan)

        self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is True

    def test_roster_only_towplane_does_not_block_finalization(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """A towplane with only a roster row and empty closeout must not block."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        LogsheetTowplane.objects.create(
            logsheet=logsheet,
            towplane=orphan,
            start_tach=Decimal("50.00"),
        )
        TowplaneCloseout.objects.create(logsheet=logsheet, towplane=orphan)

        self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is True

    def test_flying_towplane_still_requires_closeout_data(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """A towplane with a flight must still have closeout data."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        # No closeout row for the flying towplane; orphan row is irrelevant
        TowplaneCloseout.objects.create(logsheet=logsheet, towplane=orphan)

        response = self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is False

        messages = list(get_messages(response.wsgi_request))
        assert any(
            f"Missing closeout data for {towplane.n_number}" in str(m) for m in messages
        )

    def test_orphan_with_rental_charge_still_requires_data(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """An orphan towplane carrying a rental charge still requires data."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        orphan_closeout = TowplaneCloseout.objects.create(
            logsheet=logsheet, towplane=orphan
        )
        TowplaneRentalCharge.objects.create(
            closeout=orphan_closeout, member=pilot, hours=Decimal("1.0")
        )

        response = self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is False

        messages = list(get_messages(response.wsgi_request))
        assert any(
            f"Missing tach times or fuel data for {orphan.n_number}" in str(m)
            for m in messages
        )

    def test_orphan_with_legacy_rental_columns_still_requires_data(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """An orphan towplane with legacy rental columns still requires data."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=orphan,
            rental_hours_chargeable=Decimal("1.0"),
            rental_charged_to=pilot,
        )

        response = self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is False

        messages = list(get_messages(response.wsgi_request))
        assert any(
            f"Missing tach times or fuel data for {orphan.n_number}" in str(m)
            for m in messages
        )

    def test_orphan_with_zero_hour_rental_does_not_block_finalization(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """A zero-hour rental row carries no rental and must not block."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        orphan_closeout = TowplaneCloseout.objects.create(
            logsheet=logsheet, towplane=orphan
        )
        TowplaneRentalCharge.objects.create(
            closeout=orphan_closeout, member=pilot, hours=Decimal("0.0")
        )

        self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is True

    def test_orphan_with_zero_hour_rental_and_stale_legacy_hours_does_not_block(
        self,
        client,
        logsheet,
        pilot,
        glider,
        towplane,
        tow_pilot,
        duty_officer,
        duty_instructor,
    ):
        """Per-renter rows override stale legacy hours; a zero-hour sum
        carries no rental and must not block (mirrors total_rental_hours)."""
        orphan = self._create_orphan_towplane()
        self._setup_valid_flying_day(logsheet, pilot, glider, towplane, tow_pilot)
        TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=towplane,
            start_tach=Decimal("100.00"),
            end_tach=Decimal("102.50"),
        )
        orphan_closeout = TowplaneCloseout.objects.create(
            logsheet=logsheet,
            towplane=orphan,
            rental_hours_chargeable=Decimal("1.0"),
            rental_charged_to=pilot,
        )
        # Per-renter rows exist, so the legacy hours above are ignored
        TowplaneRentalCharge.objects.create(
            closeout=orphan_closeout, member=pilot, hours=Decimal("0.0")
        )

        self._attempt_finalize(client, logsheet, duty_officer)
        assert logsheet.finalized is True
