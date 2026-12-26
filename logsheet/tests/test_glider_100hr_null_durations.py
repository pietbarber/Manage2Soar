"""Glider 100-hour check on finalization, including flights with no stored
duration (issue #1278)."""

from datetime import date, time
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from logsheet.models import Airfield, Flight, Glider, Logsheet, MaintenanceIssue
from logsheet.services import finalize_logsheet_financials

User = get_user_model()


@pytest.fixture
def member(db):
    return User.objects.create_user(
        username="hundred-hour-member",
        is_active=True,
        membership_status="Full Member",
    )


@pytest.fixture
def logsheet(member):
    airfield = Airfield.objects.create(identifier="KFRR", name="Front Royal")
    return Logsheet.objects.create(
        log_date=date(2026, 6, 6), airfield=airfield, created_by=member
    )


def _glider(**extra):
    return Glider.objects.create(
        n_number="N1278G",
        club_owned=True,
        is_active=True,
        requires_100hr_inspection=True,
        next_100hr_due=Decimal("100.0"),
        **extra,
    )


@pytest.mark.parametrize(
    "launch,landing",
    [
        pytest.param(time(10, 0), None, id="never-landed"),
        # Flight.save() discards the duration of a landing this far "before"
        # the launch as bad data.
        pytest.param(time(17, 0), time(0, 30), id="discarded-bad-times"),
    ],
)
def test_finalizing_treats_flights_without_duration_as_zero_hours(
    member, logsheet, launch, landing
):
    glider = _glider()
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=launch,
        landing_time=landing,
    )
    assert Flight.objects.get(pk=flight.pk).duration is None

    logsheet.finalized = True
    logsheet.save()

    assert Logsheet.objects.get(pk=logsheet.pk).finalized
    assert not MaintenanceIssue.objects.filter(glider=glider).exists()


def test_initial_hours_still_count_when_no_flight_has_a_duration(member, logsheet):
    glider = _glider(initial_hours=Decimal("95.0"))
    Flight.objects.create(
        logsheet=logsheet, pilot=member, glider=glider, launch_time=time(10, 0)
    )

    logsheet.finalized = True
    logsheet.save()

    issue = MaintenanceIssue.objects.get(glider=glider)
    assert issue.description == (
        "Glider 100-hour inspection due in 5.0 hours (at 100.0)."
    )
    assert issue.grounded is False


def test_flight_time_is_added_and_flights_without_duration_are_skipped(
    member, logsheet
):
    glider = _glider(initial_hours=Decimal("95.0"))
    Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=time(10, 0),
        landing_time=time(12, 30),
    )
    Flight.objects.create(
        logsheet=logsheet, pilot=member, glider=glider, launch_time=time(13, 0)
    )

    logsheet.finalized = True
    logsheet.save()

    issue = MaintenanceIssue.objects.get(glider=glider)
    assert issue.description == (
        "Glider 100-hour inspection due in 2.5 hours (at 100.0)."
    )
    assert issue.grounded is False


def test_glider_is_grounded_when_flight_time_passes_the_due_hours(member, logsheet):
    glider = _glider(initial_hours=Decimal("99.0"))
    Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=time(10, 0),
        landing_time=time(12, 0),
    )

    logsheet.finalized = True
    logsheet.save()

    issue = MaintenanceIssue.objects.get(glider=glider)
    assert issue.description == (
        "Glider 100-hour inspection OVERDUE (due at 100.0, now 101.0)."
    )
    assert issue.grounded is True


# ---------------------------------------------------------------------------
# The finalization service does not accept a flight whose times were rejected
# ---------------------------------------------------------------------------


def _finalize(logsheet, member):
    return finalize_logsheet_financials(
        logsheet_id=logsheet.pk, actor=member, enqueue_summary=lambda *a, **k: None
    )


def test_a_flight_with_rejected_times_blocks_finalization_near_the_due_hours(
    member, logsheet
):
    """One hour from the inspection, a flight of unknown length must not be
    counted as zero hours and waved through."""
    glider = _glider(initial_hours=Decimal("99.0"))
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=time(17, 0),
        landing_time=time(0, 30),
    )
    assert flight.duration is None

    with pytest.raises(ValidationError) as excinfo:
        _finalize(logsheet, member)

    assert f"#{flight.pk} (17:00 to 00:30)" in str(excinfo.value)
    assert not Logsheet.objects.get(pk=logsheet.pk).finalized
    assert not MaintenanceIssue.objects.filter(glider=glider).exists()


def test_correcting_the_times_lets_the_logsheet_finalize_and_grounds_the_glider(
    member, logsheet
):
    glider = _glider(initial_hours=Decimal("99.0"))
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=time(17, 0),
        landing_time=time(0, 30),
    )
    flight.landing_time = time(18, 30)
    flight.save()

    assert _finalize(logsheet, member)

    assert Logsheet.objects.get(pk=logsheet.pk).finalized
    issue = MaintenanceIssue.objects.get(glider=glider)
    assert issue.grounded is True


def test_an_earlier_logsheet_with_rejected_times_does_not_block_this_one(
    member, logsheet
):
    """Only the logsheet being finalized is checked; older gaps are left."""
    glider = _glider(initial_hours=Decimal("10.0"))
    earlier = Logsheet.objects.create(
        log_date=date(2026, 5, 30), airfield=logsheet.airfield, created_by=member
    )
    Flight.objects.create(
        logsheet=earlier,
        pilot=member,
        glider=glider,
        launch_time=time(17, 0),
        landing_time=time(0, 30),
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        glider=glider,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
    )

    assert _finalize(logsheet, member)

    assert Logsheet.objects.get(pk=logsheet.pk).finalized
