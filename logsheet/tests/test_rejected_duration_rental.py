"""Regression tests for rental billing when Flight.save() rejects a duration."""

from datetime import time
from decimal import Decimal

from logsheet.models import Flight, Glider


def test_rejected_duration_is_not_used_for_rental_billing(
    db, logsheet, active_member
):
    glider = Glider.objects.create(
        n_number="N1277",
        club_owned=True,
        is_active=True,
        rental_rate=Decimal("60.00"),
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        flight_type="solo",
        launch_time=time(17, 0),
        landing_time=time(0, 30),
    )
    flight.refresh_from_db()

    # Flight.save() rejects this implausible duration. The display fallback
    # may still calculate it, but rental billing must not use that fallback.
    assert flight.duration is None
    assert flight.computed_duration.total_seconds() == 7.5 * 60 * 60
    assert flight.rental_cost_calculated is None
    assert flight.rental_cost is None


def test_valid_duration_is_still_used_for_rental_billing(
    db, logsheet, active_member
):
    glider = Glider.objects.create(
        n_number="N1277V",
        club_owned=True,
        is_active=True,
        rental_rate=Decimal("60.00"),
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        flight_type="solo",
        launch_time=time(10, 0),
        landing_time=time(10, 30),
    )

    assert flight.duration.total_seconds() == 30 * 60
    assert flight.rental_cost == Decimal("30.00")
