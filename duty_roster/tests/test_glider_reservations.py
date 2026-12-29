"""
Tests for the Glider Reservation System (Issue #410)

Tests cover:
- GliderReservation model
- Reservation creation, validation, and cancellation
- Yearly reservation limits
- SiteConfiguration integration
- Form validation
- Views and URLs
"""

from datetime import date, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from duty_roster.forms import GliderReservationForm
from duty_roster.models import (
    DutyAssignment,
    GliderReservation,
    InstructionSlot,
    OpsIntent,
)
from logsheet.models import Glider, MaintenanceDeadline, MaintenanceIssue
from siteconfig.models import SiteConfiguration


@pytest.fixture
def site_config(db):
    """Create a SiteConfiguration with reservations enabled."""
    config = SiteConfiguration.objects.first()
    if not config:
        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.com",
            club_abbreviation="TC",
        )
    config.allow_glider_reservations = True
    config.allow_two_seater_reservations = True
    config.max_reservations_per_year = 3
    config.reservation_limit_period = "yearly"
    config.save()
    return config


@pytest.fixture
def member(db, django_user_model):
    """Create an active member for testing."""
    user = django_user_model.objects.create_user(
        username="testmember",
        email="test@example.com",
        password="testpass123",
        first_name="Test",
        last_name="Member",
        membership_status="Full Member",
    )
    return user


@pytest.fixture
def glider(db):
    """Create a test glider."""
    return Glider.objects.create(
        make="Schleicher",
        model="ASK-21",
        n_number="N123AB",
        competition_number="21",
        seats=2,
        is_active=True,
        club_owned=True,
    )


@pytest.fixture
def single_seat_glider(db):
    """Create a single-seat test glider."""
    return Glider.objects.create(
        make="Schempp-Hirth",
        model="Discus",
        n_number="N456CD",
        competition_number="DS",
        seats=1,
        is_active=True,
        club_owned=True,
    )


@pytest.fixture
def private_glider(db):
    """Create a privately-owned glider."""
    return Glider.objects.create(
        make="Schleicher",
        model="ASW-27",
        n_number="N789EF",
        competition_number="27",
        seats=1,
        is_active=True,
        club_owned=False,  # Private
    )


# Largest offset any test adds to ``future_date``, with headroom.
FUTURE_DATE_WINDOW_DAYS = 30


@pytest.fixture
def future_date():
    """Return a future date whose following 30 days stay in one calendar year.

    Reservation limits are counted per calendar year, and tests book several
    days starting from this date. A plain "today + 7 days" straddles 1 January
    when the suite runs in December, splitting the bookings across two years
    (issue #1244). When the window would cross the year end, start it on
    1 January instead. Tests that check a yearly count or limit pass
    ``future_date.year`` rather than relying on the current year.
    """
    candidate = timezone.now().date() + timedelta(days=7)
    window_end = candidate + timedelta(days=FUTURE_DATE_WINDOW_DAYS)
    if window_end.year != candidate.year:
        candidate = date(candidate.year + 1, 1, 1)
    return candidate


@pytest.fixture
def same_month_dates(future_date):
    """Return two consecutive future dates that fall in one calendar month.

    Monthly limits are counted per calendar month. ``future_date`` and the day
    after it land in different months when ``future_date`` is a month's last
    day, which made the monthly-count tests fail about one day a month
    (issue #1255). In that case use the day before instead; ``future_date`` is
    at least a week ahead, so that day is still in the future.

    The pair always includes ``future_date`` and lies in its month and year,
    so callers can query with ``future_date.year`` / ``future_date.month``.
    """
    next_day = future_date + timedelta(days=1)
    if next_day.month != future_date.month:
        return [future_date - timedelta(days=1), future_date]
    return [future_date, next_day]


class TestGliderReservationModel:
    """Tests for the GliderReservation model."""

    def test_create_reservation(self, site_config, member, glider, future_date):
        """Test creating a basic reservation."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert reservation.pk is not None
        assert reservation.status == "confirmed"
        assert (
            str(reservation)
            == f"{member.full_display_name} - {glider} on {future_date}"
        )

    def test_is_active_property(self, site_config, member, glider, future_date):
        """Test the is_active property."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert reservation.is_active is True

        # Cancelled reservation is not active
        reservation.status = "cancelled"
        reservation.save()
        assert reservation.is_active is False

    def test_is_trainer_property(
        self, site_config, member, glider, single_seat_glider, future_date
    ):
        """Test the is_trainer property."""
        # Two-seater is a trainer
        res_two_seat = GliderReservation.objects.create(
            member=member,
            glider=glider,  # 2-seater
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert res_two_seat.is_trainer is True

        # Single-seater is not a trainer
        res_single = GliderReservation.objects.create(
            member=member,
            glider=single_seat_glider,
            date=future_date + timedelta(days=1),
            reservation_type="solo",
            time_preference="morning",
        )
        assert res_single.is_trainer is False

    def test_yearly_count(self, site_config, member, glider, future_date):
        """Test yearly reservation count tracking."""
        # No reservations initially
        assert GliderReservation.get_member_yearly_count(member, future_date.year) == 0

        # Create a reservation
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert GliderReservation.get_member_yearly_count(member, future_date.year) == 1

        # Cancelled reservations don't count
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date + timedelta(days=1),
            reservation_type="solo",
            time_preference="afternoon",
            status="cancelled",
        )
        assert GliderReservation.get_member_yearly_count(member, future_date.year) == 1

    def test_reservations_by_year(self, site_config, member, glider, future_date):
        """Test getting reservations grouped by year."""
        # Create reservations
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        yearly = GliderReservation.get_reservations_by_year(member)
        assert future_date.year in yearly
        assert yearly[future_date.year] == 1

    def test_unavailable_time_preferences_include_reserved_slot_and_full_day(
        self, site_config, member, glider, future_date
    ):
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        unavailable = GliderReservation.get_unavailable_time_preferences(
            glider,
            future_date,
        )
        assert unavailable == {"morning", "full_day"}

        available_when_editing = GliderReservation.get_unavailable_time_preferences(
            glider,
            future_date,
            exclude_pk=reservation.pk,
        )
        assert available_when_editing == set()

    def test_full_day_reservation_blocks_every_time_preference(
        self, site_config, member, glider, future_date
    ):
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="full_day",
        )

        unavailable = GliderReservation.get_unavailable_time_preferences(
            glider,
            future_date,
        )
        assert unavailable == {
            value for value, _label in GliderReservation.TIME_PREFERENCE_CHOICES
        }

    def test_can_member_reserve_with_limit(
        self, site_config, member, glider, future_date
    ):
        """Test reservation limit enforcement."""
        # Can reserve initially
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is True

        # Create max reservations
        for i in range(site_config.max_reservations_per_year):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )

        # Now at limit
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is False
        assert "limit" in message.lower()

    def test_can_member_reserve_unlimited(
        self, site_config, member, glider, future_date
    ):
        """Test unlimited reservations when max is 0."""
        site_config.max_reservations_per_year = 0  # Unlimited
        site_config.save()

        # Create many reservations
        for i in range(10):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )

        # Can still reserve
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is True

    def test_reservations_disabled(self, site_config, member):
        """Test when reservations are disabled."""
        site_config.allow_glider_reservations = False
        site_config.save()

        can_reserve, message = GliderReservation.can_member_reserve(member)
        assert can_reserve is False
        assert "disabled" in message.lower()

    def test_monthly_count(
        self, site_config, member, glider, future_date, same_month_dates
    ):
        """Test getting monthly reservation count for a member."""
        # Create two reservations in future_date's month
        for reservation_date in same_month_dates:
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=reservation_date,
                reservation_type="solo",
                time_preference="morning",
            )

        count = GliderReservation.get_member_monthly_count(
            member, future_date.year, future_date.month
        )
        assert count == 2

    def test_can_member_reserve_with_monthly_limit(
        self, site_config, member, glider, future_date, same_month_dates
    ):
        """Test monthly reservation limit enforcement."""
        site_config.max_reservations_per_month = 2
        site_config.max_reservations_per_year = 0  # Unlimited yearly
        site_config.save()

        # Create reservations up to the monthly limit
        for reservation_date in same_month_dates:
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=reservation_date,
                reservation_type="solo",
                time_preference="morning",
            )

        # Now at monthly limit
        can_reserve, message = GliderReservation.can_member_reserve(
            member, future_date.year, future_date.month
        )
        assert can_reserve is False
        assert "month" in message.lower()

    def test_quarterly_count(self, site_config, member, glider):
        """Test getting quarterly reservation count for a member."""
        # Two reservations in Q2, one in Q3
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.datetime(2026, 4, 10).date(),
            reservation_type="solo",
            time_preference="morning",
        )
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.datetime(2026, 6, 20).date(),
            reservation_type="solo",
            time_preference="morning",
        )
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.datetime(2026, 7, 1).date(),
            reservation_type="solo",
            time_preference="morning",
        )

        q2_count = GliderReservation.get_member_quarterly_count(member, 2026, 2)
        q3_count = GliderReservation.get_member_quarterly_count(member, 2026, 3)
        assert q2_count == 2
        assert q3_count == 1

    def test_quarterly_count_invalid_quarter_raises(self, site_config, member):
        """Quarterly helper should fail fast for invalid quarter values."""
        with pytest.raises(ValueError, match="quarter must be between 1 and 4"):
            GliderReservation.get_member_quarterly_count(member, year=2026, quarter=0)

    def test_quarterly_count_invalid_month_raises(self, site_config, member):
        """Quarterly helper should fail fast for invalid month values."""
        with pytest.raises(ValueError, match="month must be between 1 and 12"):
            GliderReservation.get_member_quarterly_count(member, year=2026, month=0)

    def test_can_member_reserve_with_quarterly_limit(self, site_config, member, glider):
        """Test quarterly reservation limit enforcement."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 2
        site_config.max_reservations_per_month = 0
        site_config.save()

        # Create reservations in Q2 up to limit
        for day in (10, 20):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=timezone.datetime(2026, 4, day).date(),
                reservation_type="solo",
                time_preference="morning",
            )

        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=2026, month=5
        )
        assert can_reserve is False
        assert "Q2 2026" in message

    def test_can_member_reserve_invalid_month_raises_in_quarterly_mode(
        self, site_config, member
    ):
        """Invalid explicit month should not be treated as missing input."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 3
        site_config.max_reservations_per_month = 0
        site_config.save()

        with pytest.raises(ValueError, match="month must be between 1 and 12"):
            GliderReservation.can_member_reserve(member, year=2026, month=0)

    def test_monthly_limit_unlimited(self, site_config, member, glider, future_date):
        """Test unlimited monthly reservations when max_per_month is 0."""
        site_config.max_reservations_per_month = 0  # Unlimited monthly
        site_config.max_reservations_per_year = 0  # Unlimited yearly
        site_config.save()

        # Create many reservations in same month
        for i in range(5):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )

        # Can still reserve
        can_reserve, message = GliderReservation.can_member_reserve(
            member, future_date.year, future_date.month
        )
        assert can_reserve is True

    def test_both_yearly_and_monthly_limits(
        self, site_config, member, glider, future_date, same_month_dates
    ):
        """Test that both yearly and monthly limits are enforced."""
        site_config.max_reservations_per_month = 2
        site_config.max_reservations_per_year = 10
        site_config.save()

        # Create 2 reservations in future_date's month (at monthly limit)
        for reservation_date in same_month_dates:
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=reservation_date,
                reservation_type="solo",
                time_preference="morning",
            )

        # Should be blocked by monthly limit even though yearly limit not reached
        can_reserve, message = GliderReservation.can_member_reserve(
            member, future_date.year, future_date.month
        )
        assert can_reserve is False
        assert "month" in message.lower()

    def test_cancel_reservation(self, site_config, member, glider, future_date):
        """Test cancelling a reservation."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert reservation.status == "confirmed"

        reservation.cancel(reason="Weather forecast is bad")
        reservation.refresh_from_db()

        assert reservation.status == "cancelled"
        assert reservation.cancellation_reason == "Weather forecast is bad"
        assert reservation.cancelled_at is not None


class TestGliderReservationValidation:
    """Tests for reservation validation."""

    def test_cannot_reserve_grounded_glider(
        self, site_config, member, glider, future_date
    ):
        """Test that grounded gliders cannot be reserved."""
        # Ground the glider
        MaintenanceIssue.objects.create(
            glider=glider,
            description="Engine problem",
            grounded=True,
            resolved=False,
        )

        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "grounded" in str(exc_info.value).lower()

    def test_cannot_reserve_private_glider(
        self, site_config, member, private_glider, future_date
    ):
        """Test that private gliders cannot be reserved."""
        reservation = GliderReservation(
            member=member,
            glider=private_glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "privately owned" in str(exc_info.value).lower()

    def test_cannot_reserve_inactive_glider(
        self, site_config, member, glider, future_date
    ):
        """Test that inactive gliders cannot be reserved."""
        glider.is_active = False
        glider.save()

        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "not currently active" in str(exc_info.value).lower()

    def test_two_seater_reservations_disabled(
        self, site_config, member, glider, future_date
    ):
        """Test that two-seater reservations can be disabled."""
        site_config.allow_two_seater_reservations = False
        site_config.save()

        reservation = GliderReservation(
            member=member,
            glider=glider,  # 2-seater
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "two-seater" in str(exc_info.value).lower()

    def test_specific_time_requires_start_time(
        self, site_config, member, glider, future_date
    ):
        """Test that specific time preference requires start_time."""
        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="specific",
            start_time=None,
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "start time" in str(exc_info.value).lower()

    def test_full_day_conflicts(self, site_config, member, glider, future_date):
        """Test full day reservation conflicts."""
        # Create a full day reservation
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="badge",
            time_preference="full_day",
        )

        # Try to create another reservation on the same day
        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "reserved for the full day" in str(exc_info.value).lower()

    def test_allows_reservation_with_expired_maintenance_deadline_warning_only(
        self, site_config, member, glider, future_date
    ):
        """Expired deadlines should not hard-block reservations."""
        MaintenanceDeadline.objects.create(
            glider=glider,
            description="annual",
            due_date=timezone.now().date() - timedelta(days=1),
        )

        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        # Should not raise; policy is warning-only.
        reservation.clean()


class TestGliderReservationForm:
    """Tests for the reservation form."""

    def test_form_valid_data(self, site_config, member, glider, future_date):
        """Test form with valid data."""
        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": future_date,
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            member=member,
        )
        assert form.is_valid(), form.errors

    def test_form_filters_private_gliders(
        self, site_config, member, glider, private_glider, future_date
    ):
        """Test that form only shows club-owned gliders."""
        form = GliderReservationForm(member=member)
        glider_pks = [g.pk for g in form.fields["glider"].queryset]
        assert glider.pk in glider_pks
        assert private_glider.pk not in glider_pks

    def test_form_filters_two_seaters_when_disabled(
        self, site_config, member, glider, single_seat_glider, future_date
    ):
        """Test that form filters two-seaters when disabled."""
        site_config.allow_two_seater_reservations = False
        site_config.save()

        form = GliderReservationForm(member=member)
        glider_pks = [g.pk for g in form.fields["glider"].queryset]
        assert single_seat_glider.pk in glider_pks
        assert glider.pk not in glider_pks  # Two-seater should be filtered out

    def test_form_validates_past_date(self, site_config, member, glider):
        """Test form rejects past dates."""
        past_date = timezone.now().date() - timedelta(days=1)
        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": past_date,
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            member=member,
        )
        assert not form.is_valid()
        assert "date" in form.errors


@pytest.mark.django_db
class TestGliderReservationViews:
    """Tests for reservation views."""

    def test_reservation_list_view(self, client, site_config, member):
        """Test the reservation list view."""
        client.force_login(member)
        url = reverse("duty_roster:reservation_list")
        response = client.get(url)
        assert response.status_code == 200
        assert "upcoming" in response.context
        assert "past" in response.context

    def test_reservation_create_view_get(self, client, site_config, member, glider):
        """Test the reservation create view GET."""
        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.get(url)
        assert response.status_code == 200
        assert "form" in response.context

    def test_reservation_create_view_post(
        self, client, site_config, member, glider, future_date
    ):
        """Test the reservation create view POST."""
        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.post(
            url,
            {
                "glider": glider.pk,
                "date": future_date.isoformat(),
                "reservation_type": "solo",
                "time_preference": "morning",
            },
        )
        # Should redirect on success
        assert response.status_code == 302

        # Verify reservation was created
        assert GliderReservation.objects.filter(member=member, glider=glider).exists()
        # Reservation creation should also surface member in plan-to-fly via OpsIntent.
        assert OpsIntent.objects.filter(member=member, date=future_date).exists()

    def test_reservation_create_does_not_overwrite_existing_ops_intent(
        self, client, site_config, member, glider, future_date
    ):
        """Existing OpsIntent values should be preserved when reservation is created."""
        OpsIntent.objects.create(
            member=member,
            date=future_date,
            available_as=["private"],
            notes="Keep existing intent details",
        )

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.post(
            url,
            {
                "glider": glider.pk,
                "date": future_date.isoformat(),
                "reservation_type": "solo",
                "time_preference": "morning",
            },
        )

        assert response.status_code == 302
        intent = OpsIntent.objects.get(member=member, date=future_date)
        assert intent.available_as == ["private"]
        assert intent.notes == "Keep existing intent details"

    def test_reservation_create_handles_ops_intent_integrity_race(
        self, client, site_config, member, glider, future_date
    ):
        """Reservation creation should succeed if OpsIntent get_or_create races."""
        from unittest.mock import patch

        from django.db import IntegrityError

        OpsIntent.objects.create(
            member=member,
            date=future_date,
            available_as=["club_single"],
            notes="Created by concurrent request",
        )

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")

        with patch(
            "duty_roster.views_reservation.OpsIntent.objects.get_or_create",
            side_effect=IntegrityError(
                "duplicate key value violates unique constraint"
            ),
        ):
            response = client.post(
                url,
                {
                    "glider": glider.pk,
                    "date": future_date.isoformat(),
                    "reservation_type": "solo",
                    "time_preference": "morning",
                },
            )

        assert response.status_code == 302
        assert GliderReservation.objects.filter(member=member, glider=glider).exists()
        assert OpsIntent.objects.filter(member=member, date=future_date).count() == 1

    def test_reservation_detail_view(
        self, client, site_config, member, glider, future_date
    ):
        """Test the reservation detail view."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        client.force_login(member)
        url = reverse("duty_roster:reservation_detail", args=[reservation.pk])
        response = client.get(url)
        assert response.status_code == 200
        assert response.context["reservation"] == reservation
        assert reverse("duty_roster:reservation_edit", args=[reservation.pk]) in (
            response.content.decode("utf-8")
        )

    def test_reservation_edit_view_updates_reservation_and_moves_automatic_intent(
        self, client, site_config, member, glider, future_date
    ):
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        OpsIntent.objects.create(
            member=member,
            date=future_date,
            available_as=["club_two"],
            glider=glider,
            notes="Auto-created from glider reservation",
        )
        new_date = future_date + timedelta(days=2)

        client.force_login(member)
        url = reverse("duty_roster:reservation_edit", args=[reservation.pk])
        get_response = client.get(url)
        assert get_response.status_code == 200
        assert get_response.context["form"].instance == reservation
        assert get_response.context["is_editing"] is True

        response = client.post(
            url,
            {
                "glider": glider.pk,
                "date": new_date.isoformat(),
                "reservation_type": "guest",
                "time_preference": "specific",
                "start_time": "09:15",
                "end_time": "11:45",
                "purpose": "Updated reservation details",
            },
        )

        assert response.status_code == 302
        reservation.refresh_from_db()
        assert reservation.date == new_date
        assert reservation.reservation_type == "guest"
        assert reservation.time_preference == "specific"
        assert reservation.purpose == "Updated reservation details"
        assert not OpsIntent.objects.filter(member=member, date=future_date).exists()
        moved_intent = OpsIntent.objects.get(member=member, date=new_date)
        assert moved_intent.glider == glider
        assert moved_intent.available_as == ["guest"]

    def test_reservation_edit_is_owner_only(
        self,
        client,
        site_config,
        member,
        glider,
        future_date,
        django_user_model,
    ):
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        other_member = django_user_model.objects.create_user(
            username="reservation_edit_other",
            email="reservation-edit-other@example.com",
            password="testpass123",
            membership_status="Full Member",
        )

        client.force_login(other_member)
        response = client.get(
            reverse("duty_roster:reservation_edit", args=[reservation.pk])
        )

        assert response.status_code == 404

    def test_reservation_edit_rejects_cancelled_or_past_reservations(
        self, client, site_config, member, glider, future_date
    ):
        cancelled = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
            status="cancelled",
        )
        past = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.now().date() - timedelta(days=1),
            reservation_type="solo",
            time_preference="afternoon",
        )

        client.force_login(member)
        assert (
            client.get(
                reverse("duty_roster:reservation_edit", args=[cancelled.pk])
            ).status_code
            == 404
        )
        assert (
            client.get(
                reverse("duty_roster:reservation_edit", args=[past.pk])
            ).status_code
            == 404
        )

    def test_reservation_time_availability_endpoint_filters_reserved_periods(
        self, client, site_config, member, glider, future_date
    ):
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        client.force_login(member)
        url = reverse("duty_roster:reservation_time_availability")

        response = client.get(
            url,
            {"date": future_date.isoformat(), "glider": glider.pk},
        )
        assert response.status_code == 200
        choices = {choice["value"]: choice for choice in response.json()["choices"]}
        assert choices["morning"]["available"] is False
        assert choices["full_day"]["available"] is False
        assert choices["afternoon"]["available"] is True

        edit_response = client.get(
            url,
            {
                "date": future_date.isoformat(),
                "glider": glider.pk,
                "exclude": reservation.pk,
            },
        )
        assert edit_response.status_code == 200
        assert all(choice["available"] for choice in edit_response.json()["choices"])

    def test_reservation_cancel_view(
        self, client, site_config, member, glider, future_date
    ):
        """Test the reservation cancel view."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        client.force_login(member)
        url = reverse("duty_roster:reservation_cancel", args=[reservation.pk])
        response = client.post(url, {"cancellation_reason": "Plans changed"})
        assert response.status_code == 302

        reservation.refresh_from_db()
        assert reservation.status == "cancelled"

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_reservation_cancel_refuses_a_past_reservation(
        self, client, site_config, member, glider, method
    ):
        """A reservation dated before today cannot be cancelled (issue #1391)."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.now().date() - timedelta(days=1),
            reservation_type="solo",
            time_preference="morning",
        )
        client.force_login(member)
        url = reverse("duty_roster:reservation_cancel", args=[reservation.pk])

        response = getattr(client, method)(url, {"cancellation_reason": "Flown"})

        assert response.status_code == 404
        reservation.refresh_from_db()
        assert reservation.status == "confirmed"
        assert reservation.cancelled_at is None
        assert reservation.cancellation_reason == ""

    def test_reservation_cancel_allows_todays_reservation(
        self, client, site_config, member, glider
    ):
        """Today is not past: the member can still cancel."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=timezone.now().date(),
            reservation_type="solo",
            time_preference="morning",
        )
        client.force_login(member)
        url = reverse("duty_roster:reservation_cancel", args=[reservation.pk])

        assert client.get(url).status_code == 200
        response = client.post(url, {"cancellation_reason": "Weather"})

        assert response.status_code == 302
        reservation.refresh_from_db()
        assert reservation.status == "cancelled"

    def test_past_reservation_still_counts_after_a_refused_cancel(
        self, client, site_config, member, glider
    ):
        """The refused cancel leaves the member's count for the year as it was."""
        yesterday = timezone.now().date() - timedelta(days=1)
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=yesterday,
            reservation_type="solo",
            time_preference="morning",
        )
        before = GliderReservation.get_member_yearly_count(member, yesterday.year)
        client.force_login(member)

        client.post(
            reverse("duty_roster:reservation_cancel", args=[reservation.pk]),
            {"cancellation_reason": "Flown"},
        )

        assert before == 1
        assert GliderReservation.get_member_yearly_count(member, yesterday.year) == 1

    def test_reservation_create_disabled(self, client, site_config, member):
        """Test that reservation create redirects when disabled."""
        site_config.allow_glider_reservations = False
        site_config.save()

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.get(url)
        # Should redirect with message
        assert response.status_code == 302

    def test_reservation_create_with_no_target_date_not_blocked_at_limit(
        self, client, site_config, member, glider, future_date
    ):
        """Create view should load when no target date is provided."""
        # Create max reservations
        for i in range(site_config.max_reservations_per_year):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.get(url)
        assert response.status_code == 200
        assert "form" in response.context

    def test_reservation_create_for_day_blocks_when_target_period_at_limit(
        self, client, site_config, member, glider, future_date
    ):
        """Date-prefilled create view should enforce period limits for that date."""
        site_config.max_reservations_per_year = 1
        site_config.max_reservations_per_month = 0
        site_config.save()

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        url = reverse(
            "duty_roster:reservation_create_for_day",
            args=[future_date.year, future_date.month, future_date.day],
        )
        response = client.get(url)
        assert response.status_code == 302

    def test_reservation_create_for_day_invalid_month_redirects_safely(
        self, client, site_config, member
    ):
        """Invalid URL month should not raise server error during pre-check."""
        client.force_login(member)
        url = reverse("duty_roster:reservation_create_for_day", args=[2026, 0, 1])
        response = client.get(url)

        assert response.status_code == 302

    def test_reservation_create_for_day_out_of_range_month_redirects_safely(
        self, client, site_config, member
    ):
        """Out-of-range URL month should redirect safely without server error."""
        client.force_login(member)
        url = reverse("duty_roster:reservation_create_for_day", args=[2026, 13, 1])
        response = client.get(url)

        assert response.status_code == 302

    def test_reservation_create_for_future_quarter_not_blocked_by_current_quarter_limit(
        self, client, site_config, member, glider
    ):
        """Quarterly caps should be evaluated against the target reservation quarter."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 1
        site_config.max_reservations_per_month = 0
        site_config.save()

        today = timezone.now().date()
        current_quarter_start_month = ((today.month - 1) // 3) * 3 + 1
        current_quarter_date = today.replace(month=current_quarter_start_month, day=1)

        # Fill current quarter to the limit.
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=current_quarter_date,
            reservation_type="solo",
            time_preference="morning",
        )

        # Target a date in a future quarter.
        if today.month <= 9:
            future_quarter_date = today.replace(month=today.month + 3, day=1)
        else:
            future_quarter_date = today.replace(year=today.year + 1, month=1, day=1)

        client.force_login(member)
        url = reverse(
            "duty_roster:reservation_create_for_day",
            args=[
                future_quarter_date.year,
                future_quarter_date.month,
                future_quarter_date.day,
            ],
        )
        response = client.get(url)

        assert response.status_code == 200
        assert "form" in response.context

    def test_day_reservations_uses_target_period_for_can_reserve(
        self, client, site_config, member, glider
    ):
        """Day detail CTA eligibility should be based on viewed day, not current period."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 1
        site_config.max_reservations_per_month = 0
        site_config.save()

        today = timezone.now().date()
        current_quarter_start_month = ((today.month - 1) // 3) * 3 + 1
        current_quarter_date = today.replace(month=current_quarter_start_month, day=1)

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=current_quarter_date,
            reservation_type="solo",
            time_preference="morning",
        )

        if today.month <= 9:
            target_date = today.replace(month=today.month + 3, day=1)
        else:
            target_date = today.replace(year=today.year + 1, month=1, day=1)

        client.force_login(member)
        url = reverse(
            "duty_roster:day_reservations",
            args=[target_date.year, target_date.month, target_date.day],
        )
        response = client.get(url)

        assert response.status_code == 200
        assert "Reserve a Glider" in response.content.decode("utf-8")

    def test_calendar_day_modal_uses_period_aware_remaining_label_and_value(
        self, client, site_config, member, glider
    ):
        """Day modal should show remaining reservations for configured period."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 2
        site_config.max_reservations_per_month = 0
        site_config.save()

        target_date = timezone.now().date() + timedelta(days=10)
        DutyAssignment.objects.create(date=target_date)

        # One reservation in same quarter leaves one remaining.
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=target_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert "Reservations remaining this quarter: <strong>1</strong>" in content

    def test_calendar_day_modal_uses_quarter_label_when_user_cannot_reserve(
        self, client, site_config, member, glider
    ):
        """Requirements copy should still reflect configured quarter period.

        The member must stay an *active* account for the day modal to render
        the "Reserve a Glider" card at all: Django resolves a ``is_active=False``
        session to ``AnonymousUser`` (see ``ModelBackend.get_user``), which would
        hide the requirements copy entirely. So "cannot reserve" is expressed the
        only way that keeps the account active — by exhausting the member's
        quarterly reservation quota.
        """
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 1
        site_config.save()

        target_date = timezone.now().date() + timedelta(days=11)
        DutyAssignment.objects.create(date=target_date)

        # Use up the member's single quarterly reservation so they cannot make
        # another, while their account remains active.
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=target_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert "You must have reservations remaining for this quarter." in content

    def test_calendar_day_modal_signed_up_flyers_count_uses_deduped_union(
        self, client, site_config, member, glider, django_user_model
    ):
        """Signed-up flyer list/count should be union of intents and reservations."""
        target_date = timezone.now().date() + timedelta(days=12)
        DutyAssignment.objects.create(date=target_date)

        other_member = django_user_model.objects.create_user(
            username="unionmember",
            email="union@example.com",
            password="testpass123",
            first_name="Union",
            last_name="Member",
            membership_status="Full Member",
        )

        OpsIntent.objects.create(
            member=member,
            date=target_date,
            available_as=["club_single"],
        )
        member_reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=target_date,
            reservation_type="solo",
            time_preference="morning",
        )
        other_reservation = GliderReservation.objects.create(
            member=other_member,
            glider=glider,
            date=target_date,
            reservation_type="guest",
            time_preference="afternoon",
        )

        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert "Pilots Planning to Fly (2):" in content
        assert member.full_display_name in content
        assert other_member.full_display_name in content
        assert (
            reverse("duty_roster:reservation_edit", args=[member_reservation.pk])
            in content
        )
        assert (
            reverse("duty_roster:reservation_edit", args=[other_reservation.pk])
            not in content
        )

    def test_calendar_day_modal_other_pilots_excludes_instruction_students(
        self, client, site_config, member, glider, django_user_model
    ):
        """Instruction students are excluded from the 'other pilots' list."""
        target_date = timezone.now().date() + timedelta(days=13)
        assignment = DutyAssignment.objects.create(date=target_date)

        other_member = django_user_model.objects.create_user(
            username="otherpilot",
            email="otherpilot@example.com",
            password="testpass123",
            first_name="Other",
            last_name="Pilot",
            membership_status="Full Member",
        )

        InstructionSlot.objects.create(
            assignment=assignment,
            student=member,
            status="confirmed",
        )
        OpsIntent.objects.create(
            member=member,
            date=target_date,
            available_as=["club_single"],
        )
        GliderReservation.objects.create(
            member=other_member,
            glider=glider,
            date=target_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert (
            "Total signed-up flyers (including students requesting instruction):"
            in content
        )
        normalized_content = " ".join(content.split())
        assert (
            "Total signed-up flyers (including students requesting instruction): "
            "<strong>2</strong>"
        ) in normalized_content
        assert "Pilots Planning to Fly (1):" in content
        assert other_member.full_display_name in content

    def test_calendar_day_modal_includes_reservations_when_feature_disabled(
        self, client, site_config, member, glider
    ):
        """Confirmed reservations still count as signed-up flyers when feature is off."""
        site_config.allow_glider_reservations = False
        site_config.save()

        target_date = timezone.now().date() + timedelta(days=15)
        DutyAssignment.objects.create(date=target_date)

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=target_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert (
            "Total signed-up flyers (including students requesting instruction):"
            in content
        )
        normalized_content = " ".join(content.split())
        assert (
            "Total signed-up flyers (including students requesting instruction): "
            "<strong>1</strong>"
        ) in normalized_content
        assert member.full_display_name in content

    def test_calendar_day_modal_shows_no_other_pilots_when_only_instruction_students(
        self, client, site_config, member
    ):
        """When only instruction students are signed up, show informational empty state."""
        target_date = timezone.now().date() + timedelta(days=14)
        assignment = DutyAssignment.objects.create(date=target_date)

        InstructionSlot.objects.create(
            assignment=assignment,
            student=member,
            status="confirmed",
        )
        client.force_login(member)
        response = client.get(
            reverse(
                "duty_roster:calendar_day_detail",
                args=[target_date.year, target_date.month, target_date.day],
            )
        )

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert (
            "Total signed-up flyers (including students requesting instruction):"
            in content
        )
        normalized_content = " ".join(content.split())
        assert (
            "Total signed-up flyers (including students requesting instruction): "
            "<strong>1</strong>"
        ) in normalized_content
        assert "No additional pilots beyond students requesting instruction." in content

    def test_reservation_create_shows_warning_for_expired_deadline(
        self, client, site_config, member, glider, future_date
    ):
        """Reservation succeeds but shows warning when glider has expired deadlines."""
        MaintenanceDeadline.objects.create(
            glider=glider,
            description="annual",
            due_date=timezone.now().date() - timedelta(days=3),
        )

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")
        response = client.post(
            url,
            {
                "glider": glider.pk,
                "date": future_date.isoformat(),
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            follow=True,
        )

        assert response.status_code == 200
        assert GliderReservation.objects.filter(member=member, glider=glider).exists()
        content = response.content.decode("utf-8")
        assert "expired maintenance deadlines" in content.lower()

    def test_reservation_form_blocks_monthly_limit(
        self, site_config, member, glider, future_date
    ):
        """Test that form validation blocks reservations at monthly limit."""
        site_config.max_reservations_per_month = 1
        site_config.max_reservations_per_year = 10
        site_config.save()

        # Use a date in the future that's within the same month as future_date
        first_date = future_date
        second_date = future_date + timedelta(days=1)

        # Ensure both dates are in the same month (for test validity)
        if second_date.month != first_date.month:
            # Adjust if dates span months: pick a safe day within the same month
            second_date = first_date.replace(day=min(first_date.day + 1, 28))

        # Create 1 reservation in the test month
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=first_date,
            reservation_type="solo",
            time_preference="morning",
        )

        # Try to create another reservation in the same month via form
        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": second_date,
                "reservation_type": "solo",
                "time_preference": "afternoon",
            },
            member=member,
        )

        # Form should be invalid due to monthly limit
        assert form.is_valid() is False
        # Check that error message mentions month
        errors_str = str(form.errors)
        assert "month" in errors_str.lower() or "maximum" in errors_str.lower()

    def test_reservation_form_blocks_quarterly_limit(self, site_config, member, glider):
        """Test that form validation blocks reservations at quarterly limit."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 1
        site_config.max_reservations_per_month = 0
        site_config.save()

        existing_date = timezone.datetime(2026, 8, 5).date()  # Q3
        attempted_date = timezone.datetime(2026, 9, 5).date()  # Same Q3

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=existing_date,
            reservation_type="solo",
            time_preference="morning",
        )

        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": attempted_date,
                "reservation_type": "solo",
                "time_preference": "afternoon",
            },
            member=member,
        )

        assert form.is_valid() is False
        assert "Q3 2026" in str(form.errors)

    def test_reservation_list_shows_quarterly_period_label(
        self, client, site_config, member, glider
    ):
        """Reservation list should show quarter label when quarterly policy is selected."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 3
        site_config.save()

        client.force_login(member)
        response = client.get(reverse("duty_roster:reservation_list"))

        assert response.status_code == 200
        assert "Reservation Status for Q" in response.content.decode("utf-8")

    def test_reservation_list_keeps_create_cta_when_current_quarter_limit_reached(
        self, client, site_config, member, glider
    ):
        """List page should still show create CTA while indicating current-period cap."""
        site_config.reservation_limit_period = "quarterly"
        site_config.max_reservations_per_year = 1
        site_config.max_reservations_per_month = 0
        site_config.save()

        today = timezone.now().date()
        current_quarter_start_month = ((today.month - 1) // 3) * 3 + 1
        quarter_date = today.replace(month=current_quarter_start_month, day=1)

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=quarter_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(reverse("duty_roster:reservation_list"))
        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert "New Reservation" in content
        assert "Limit Reached" in content

    def test_reservation_list_shows_limit_reached_when_monthly_limit_hit(
        self, client, site_config, member, glider
    ):
        """Status badge should reflect monthly limit saturation."""
        site_config.reservation_limit_period = "yearly"
        site_config.max_reservations_per_year = 10
        site_config.max_reservations_per_month = 1
        site_config.save()

        today = timezone.now().date()
        reservation_date = today + timedelta(days=1)
        if reservation_date.month != today.month:
            reservation_date = today.replace(day=1)

        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=reservation_date,
            reservation_type="solo",
            time_preference="morning",
        )

        client.force_login(member)
        response = client.get(reverse("duty_roster:reservation_list"))
        assert response.status_code == 200
        content = response.content.decode("utf-8")
        assert "Limit Reached" in content


class TestGetReservationsForDate:
    """Tests for the get_reservations_for_date method."""

    def test_returns_confirmed_only(self, site_config, member, glider, future_date):
        """Test that only confirmed reservations are returned."""
        # Create confirmed reservation
        confirmed = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
            status="confirmed",
        )

        # Create cancelled reservation
        cancelled = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="afternoon",
            status="cancelled",
        )

        reservations = GliderReservation.get_reservations_for_date(future_date)
        assert confirmed in reservations
        assert cancelled not in reservations

    def test_returns_empty_for_no_reservations(self, site_config, future_date):
        """Test returns empty queryset when no reservations."""
        reservations = GliderReservation.get_reservations_for_date(future_date)
        assert list(reservations) == []


class TestConcurrentReservations:
    """Tests for concurrent reservation creation and race condition handling."""

    def test_form_locks_aircraft_during_validation_and_save(
        self, site_config, member, glider, future_date
    ):
        from unittest.mock import patch

        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": future_date,
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            member=member,
        )
        assert form.is_valid()

        with patch(
            "duty_roster.forms.Glider.objects.select_for_update"
        ) as select_for_update:
            select_for_update.return_value.get.return_value = glider
            reservation = form.save()

        assert reservation.pk is not None
        select_for_update.assert_called_once_with()
        select_for_update.return_value.get.assert_called_once_with(pk=glider.pk)

    def test_duplicate_reservation_raises_integrity_error(
        self, site_config, member, glider, future_date
    ):
        """Test that creating duplicate reservations raises IntegrityError."""
        from django.db import IntegrityError

        # Create first reservation
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
            status="confirmed",
        )

        # Try to create duplicate (same glider, date, time_preference, status)
        with pytest.raises(IntegrityError):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date,
                reservation_type="solo",
                time_preference="morning",
                status="confirmed",
            )

    def test_form_handles_integrity_error(
        self, site_config, member, glider, single_seat_glider, future_date
    ):
        """Test that form gracefully handles IntegrityError during save."""
        from unittest.mock import patch

        from django.db import IntegrityError

        # Create form with valid data
        form = GliderReservationForm(
            data={
                "glider": single_seat_glider.pk,
                "date": future_date,
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            member=member,
        )

        # Form should validate successfully
        assert form.is_valid()

        # Mock save() to raise IntegrityError (simulating race condition)
        original_save = GliderReservation.save

        def mock_save(self, *args, **kwargs):
            if not self.pk:  # Only raise on first save
                raise IntegrityError("unique constraint violated")
            return original_save(self, *args, **kwargs)

        with patch.object(GliderReservation, "save", mock_save):
            # Save should not raise exception, but should add error to form
            form.save()

            # Form should have non-field error about unavailability
            assert "no longer available" in str(form.non_field_errors()).lower()

    def test_view_rerenders_form_on_integrity_error(
        self, client, site_config, member, glider, single_seat_glider, future_date
    ):
        """Test that view re-renders form (doesn't redirect) when save fails."""
        from unittest.mock import patch

        from django.db import IntegrityError

        client.force_login(member)
        url = reverse("duty_roster:reservation_create")

        # Mock GliderReservation.save to raise IntegrityError
        original_save = GliderReservation.save

        def mock_save(self, *args, **kwargs):
            if not self.pk:  # Only raise on first save
                raise IntegrityError("unique constraint violated")
            return original_save(self, *args, **kwargs)

        with patch.object(GliderReservation, "save", mock_save):
            response = client.post(
                url,
                {
                    "glider": single_seat_glider.pk,
                    "date": future_date.isoformat(),
                    "reservation_type": "solo",
                    "time_preference": "morning",
                },
            )

            # Should re-render form (200) not redirect (302)
            assert response.status_code == 200

            # Form should be in context
            assert "form" in response.context

            # Form should have errors
            form = response.context["form"]
            assert len(form.non_field_errors()) > 0

    def test_concurrent_yearly_limit_race_condition(
        self, site_config, member, glider, future_date
    ):
        """Test that yearly limit check uses database locking to prevent race conditions."""
        from django.db import transaction

        # Create reservations up to one below the limit (use different days to avoid conflicts)
        for i in range(site_config.max_reservations_per_year - 1):
            GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i * 2),  # Space them out
                reservation_type="solo",
                time_preference="morning",
            )

        # Verify member can still make one more reservation
        count_before = GliderReservation.get_member_yearly_count(
            member, future_date.year
        )
        assert count_before == site_config.max_reservations_per_year - 1

        # Create and validate a form (use a different day in the same year)
        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": (
                    future_date + timedelta(days=5)
                ).isoformat(),  # Stay in same year
                "reservation_type": "solo",
                "time_preference": "afternoon",  # Different time to avoid any conflicts
            },
            member=member,
        )

        # Form should validate (member has one spot left)
        assert form.is_valid(), f"Form errors: {form.errors}"

        # Save should succeed
        reservation = form.save()
        assert (
            reservation.pk is not None
        ), f"Reservation not saved. Form errors: {form.errors}"

        # Check if reservation actually exists in database
        db_reservation = GliderReservation.objects.filter(pk=reservation.pk).first()
        assert (
            db_reservation is not None
        ), f"Reservation {reservation.pk} not found in database"

        # Verify member is now at limit
        count_after = GliderReservation.get_member_yearly_count(
            member, future_date.year
        )
        all_reservations = list(
            GliderReservation.objects.filter(
                member=member, status__in=["confirmed", "completed"]
            ).values_list("date", "time_preference", "status")
        )
        assert (
            count_after == site_config.max_reservations_per_year
        ), f"Expected {site_config.max_reservations_per_year}, got {count_after}. All reservations: {all_reservations}. Form errors: {form.errors}"

        # Try to create another reservation - should fail validation
        form2 = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": (future_date + timedelta(days=6)).isoformat(),  # Same year
                "reservation_type": "solo",
                "time_preference": "midday",
            },
            member=member,
        )

        # This form should fail validation due to limit
        assert not form2.is_valid()
        error_text = str(form2.non_field_errors()).lower()
        assert (
            "reached" in error_text or "limit" in error_text or "maximum" in error_text
        )

    def test_cancelled_reservations_dont_count_toward_limit(
        self, site_config, member, glider, future_date
    ):
        """Test that cancelled reservations don't count toward yearly limit."""
        # Create and cancel max reservations
        for i in range(site_config.max_reservations_per_year):
            res = GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )
            res.cancel(reason="Testing")

        # Should still be able to create new reservation
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is True

        # Create new reservation should succeed
        form = GliderReservationForm(
            data={
                "glider": glider.pk,
                "date": future_date + timedelta(days=20),
                "reservation_type": "solo",
                "time_preference": "morning",
            },
            member=member,
        )
        assert form.is_valid()
        reservation = form.save()
        assert reservation.pk is not None


class TestMarkCompletedAndNoShow:
    """Tests for mark_completed() and mark_no_show() methods."""

    def test_mark_completed(self, site_config, member, glider, future_date):
        """Test marking a reservation as completed."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert reservation.status == "confirmed"

        reservation.mark_completed()
        reservation.refresh_from_db()

        assert reservation.status == "completed"

    def test_mark_no_show(self, site_config, member, glider, future_date):
        """Test marking a reservation as no-show."""
        reservation = GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )
        assert reservation.status == "confirmed"

        reservation.mark_no_show()
        reservation.refresh_from_db()

        assert reservation.status == "no_show"

    def test_completed_counts_toward_yearly_limit(
        self, site_config, member, glider, future_date
    ):
        """Test that completed reservations count toward yearly limit."""
        # Create and mark as completed
        for i in range(site_config.max_reservations_per_year):
            res = GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )
            res.mark_completed()

        # Should be at limit
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is False
        assert "limit" in message.lower()

    def test_no_show_does_not_count_toward_limit(
        self, site_config, member, glider, future_date
    ):
        """Test that no-show reservations don't count toward yearly limit."""
        # Create and mark as no-show
        for i in range(site_config.max_reservations_per_year):
            res = GliderReservation.objects.create(
                member=member,
                glider=glider,
                date=future_date + timedelta(days=i),
                reservation_type="solo",
                time_preference="morning",
            )
            res.mark_no_show()

        # Should still be able to reserve (no-shows don't count)
        can_reserve, message = GliderReservation.can_member_reserve(
            member, year=future_date.year
        )
        assert can_reserve is True


class TestTimePreferenceConflicts:
    """Tests for time preference conflict detection."""

    def test_same_time_preference_conflicts(
        self, site_config, member, glider, future_date
    ):
        """Test that reservations with same time preference conflict."""
        # Create morning reservation
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        # Try to create another morning reservation
        reservation = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        with pytest.raises(ValidationError) as exc_info:
            reservation.clean()
        assert "already reserved" in str(exc_info.value).lower()

    def test_different_time_preferences_allowed(
        self, site_config, member, glider, single_seat_glider, future_date
    ):
        """Test that different time preferences on same day are allowed."""
        # Create morning reservation
        GliderReservation.objects.create(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="morning",
        )

        # Afternoon reservation should be allowed
        afternoon_res = GliderReservation(
            member=member,
            glider=glider,
            date=future_date,
            reservation_type="solo",
            time_preference="afternoon",
        )

        # Should not raise ValidationError
        afternoon_res.clean()
        afternoon_res.save()
        assert afternoon_res.pk is not None
