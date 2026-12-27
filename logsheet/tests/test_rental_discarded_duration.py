"""Rental is not charged on a duration that ``Flight.save()`` discarded
(issue #1277)."""

from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from logsheet.models import Airfield, Flight, Glider, Logsheet
from logsheet.services import finalize_logsheet_financials

User = get_user_model()


@pytest.fixture
def member(db):
    return User.objects.create_user(
        username="rental-member", is_active=True, membership_status="Full Member"
    )


@pytest.fixture
def logsheet(member):
    return Logsheet.objects.create(
        log_date=date(2026, 6, 6),
        airfield=Airfield.objects.create(identifier="K277", name="Field 1277"),
        created_by=member,
    )


@pytest.fixture
def glider(db):
    return Glider.objects.create(
        n_number="N1277",
        club_owned=True,
        is_active=True,
        rental_rate=Decimal("60.00"),
    )


def make_flight(logsheet, member, glider, launch, landing):
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=launch,
        landing_time=landing,
    )
    flight.refresh_from_db()
    return flight


def test_discarded_duration_is_not_charged(logsheet, member, glider):
    # A landing typed as 00:30 instead of 17:30: save() discards the duration.
    flight = make_flight(logsheet, member, glider, time(17, 0), time(0, 30))

    assert flight.duration is None
    assert flight.rental_cost_calculated is None
    assert flight.rental_cost is None
    assert flight.total_cost == 0
    # The duration shown on screen is deliberately left as it was.
    assert flight.computed_duration == timedelta(hours=7, minutes=30)


def test_editing_a_flight_to_discarded_times_removes_the_charge(
    logsheet, member, glider
):
    flight = make_flight(logsheet, member, glider, time(17, 0), time(17, 30))
    assert flight.rental_cost == Decimal("30.00")

    flight.landing_time = time(0, 30)
    flight.save()
    flight.refresh_from_db()

    assert flight.duration is None
    assert flight.rental_cost is None


def test_removing_the_landing_time_clears_the_stored_duration(logsheet, member, glider):
    flight = make_flight(logsheet, member, glider, time(10, 0), time(11, 0))

    flight.landing_time = None
    flight.save()
    flight.refresh_from_db()

    assert flight.duration is None
    assert flight.rental_cost is None


@pytest.mark.parametrize(
    "landing,stored,rental",
    [
        # Landing 15 h 59 min earlier on the clock: a flight past midnight.
        (time(0, 1), timedelta(hours=8, minutes=1), Decimal("481.00")),
        # Landing exactly 16 h earlier on the clock: discarded.
        (time(0, 0), None, None),
    ],
)
def test_sixteen_hour_cutoff_decides_both_the_stored_duration_and_the_charge(
    logsheet, member, glider, landing, stored, rental
):
    flight = make_flight(logsheet, member, glider, time(16, 0), landing)

    assert flight.duration == stored
    assert flight.rental_cost == rental


def test_finalizing_does_not_freeze_a_charge_for_a_discarded_duration(
    logsheet, member, glider
):
    flight = make_flight(logsheet, member, glider, time(17, 0), time(0, 30))

    try:
        finalize_logsheet_financials(
            logsheet_id=logsheet.pk, actor=member, enqueue_summary=lambda *a, **k: None
        )
    except ValidationError:
        # Finalization may refuse a flight with rejected times outright
        # (issue #1278); then nothing is frozen either.
        pass

    flight.refresh_from_db()
    assert flight.rental_cost_actual is None


def test_stored_duration_is_still_charged(logsheet, member, glider):
    flight = make_flight(logsheet, member, glider, time(10, 0), time(10, 30))

    assert flight.duration == timedelta(minutes=30)
    assert flight.rental_cost == Decimal("30.00")


def test_row_without_a_stored_duration_is_still_charged_from_its_times(
    logsheet, member, glider
):
    # A legacy row whose duration was never stored, with ordinary times.
    flight = make_flight(logsheet, member, glider, time(10, 0), time(10, 30))
    Flight.objects.filter(pk=flight.pk).update(duration=None)
    flight.refresh_from_db()

    assert flight.duration is None
    assert flight.rental_cost == Decimal("30.00")


def test_overnight_times_that_save_accepts_are_still_charged_without_a_stored_duration(
    logsheet, member, glider
):
    # 20:00 to 06:00 is stored by save() as a ten-hour flight.
    flight = make_flight(logsheet, member, glider, time(20, 0), time(6, 0))
    assert flight.duration == timedelta(hours=10)
    Flight.objects.filter(pk=flight.pk).update(duration=None)
    flight.refresh_from_db()

    assert flight.rental_cost == Decimal("600.00")


def test_row_without_a_stored_duration_over_twelve_hours_is_not_charged(
    logsheet, member, glider
):
    # computed_duration ignores a recomputed duration of more than 12 hours,
    # and billing a row that never stored a duration keeps that limit.
    flight = make_flight(logsheet, member, glider, time(0, 0), time(13, 0))
    assert flight.rental_cost == Decimal("780.00")
    Flight.objects.filter(pk=flight.pk).update(duration=None)
    flight.refresh_from_db()

    assert flight.rental_cost is None
