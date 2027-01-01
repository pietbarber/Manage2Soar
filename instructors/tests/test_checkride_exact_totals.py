"""The checkride page's hour totals when they land exactly on a requirement
(issue #1398).

The totals used to be added up flight by flight as fractions of an hour, so
fifteen 40-minute flights came to 9.999999999999998 hours and the 10-hour
requirement showed as not met. Each fraction is already rounded, so adding
them more carefully (``sum()``, as the solo total did) is wrong too, for
other inputs: five 22-minute flights and one of 10 minutes come to
1.9999999999999998 hours.
"""

import re
from datetime import date, time, timedelta

import pytest
from django.urls import reverse

from logsheet.models import Airfield, Flight, Glider, Logsheet
from members.models import Member
from siteconfig.models import MembershipStatus


def _student_with_flights(minutes, instructor=None):
    """A student with one flight per entry of ``minutes``, each that many
    minutes long and on its own day, flown with ``instructor`` (solo when
    ``None``)."""
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    student = Member.objects.create_user(
        username=f"exact-{len(minutes)}-{sum(minutes)}",
        membership_status="Full Member",
    )
    airfield, _ = Airfield.objects.get_or_create(
        identifier="KFRR", defaults={"name": "Front Royal"}
    )
    glider, _ = Glider.objects.get_or_create(
        n_number="N1398", defaults={"club_owned": True}
    )
    for i, flight_minutes in enumerate(minutes):
        hours, odd_minutes = divmod(flight_minutes, 60)
        logsheet = Logsheet.objects.create(
            log_date=date(2025, 1, 1) + timedelta(days=i),
            airfield=airfield,
            created_by=student,
        )
        Flight.objects.create(
            logsheet=logsheet,
            pilot=student,
            instructor=instructor,
            glider=glider,
            launch_time=time(8, 0),
            landing_time=time(8 + hours, odd_minutes),
        )
    return student


def _page(client, student):
    client.force_login(student)
    response = client.get(
        reverse("instructors:needed_for_checkride", args=[student.pk])
    )
    assert response.status_code == 200
    return response


def _row_marks(html, label):
    """The ✅ / ❌ of each table row whose first cell is ``label``."""
    rows = re.findall(re.escape(label) + r"</td>(.*?)</tr>", html, re.S)
    return [("✅" in row, "❌" in row) for row in rows]


@pytest.fixture
def instructor(db):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    return Member.objects.create_user(
        username="exact-instructor",
        membership_status="Full Member",
        instructor=True,
    )


@pytest.mark.django_db
def test_total_time_exactly_at_ten_hours_is_met(client, instructor):
    """Fifteen 40-minute flights are 10 hours, not just under."""
    student = _student_with_flights([40] * 15, instructor=instructor)

    response = _page(client, student)

    metrics = response.context["flight_metrics"]
    assert metrics.total_hours == 10
    # Met in both tables: the 10 hours of paragraph (1), the 3 of (2).
    assert _row_marks(response.content.decode(), "Total Glider Flight Time (h)") == [
        (True, False),
        (True, False),
    ]


@pytest.mark.django_db
def test_uneven_flights_adding_up_to_ten_hours_are_met(client, instructor):
    """Nineteen 31-minute flights and one of 11 minutes are 10 hours.

    Adding the per-flight fractions with ``sum()`` gives 10.000000000000002
    here, so the total is not exact if the helper goes back to hours per
    flight.
    """
    student = _student_with_flights([31] * 19 + [11], instructor=instructor)

    response = _page(client, student)

    assert response.context["flight_metrics"].total_hours == 10
    assert _row_marks(response.content.decode(), "Total Glider Flight Time (h)") == [
        (True, False),
        (True, False),
    ]


@pytest.mark.django_db
def test_solo_time_exactly_at_two_hours_is_met(client):
    """Five 22-minute solo flights and one of 10 minutes are 2 hours.

    The solo total was added up with ``sum()`` over per-flight fractions of
    an hour, which came to 1.9999999999999998 for these flights.
    """
    student = _student_with_flights([22] * 5 + [10])

    response = _page(client, student)

    metrics = response.context["flight_metrics"]
    assert metrics.solo_hours == 2
    assert _row_marks(response.content.decode(), "Solo Flight Time (h)") == [
        (True, False)
    ]


@pytest.mark.django_db
def test_forty_hours_exactly_selects_the_forty_hour_requirements(client, instructor):
    """Sixty 40-minute flights are 40 hours, which is the 40-hour block."""
    student = _student_with_flights([40] * 60, instructor=instructor)

    metrics = _page(client, student).context["flight_metrics"]

    assert metrics.total_hours == 40
    assert metrics.block == "B"
    assert metrics.required == metrics.required_40_plus


@pytest.mark.django_db
def test_one_minute_short_of_ten_hours_is_not_met(client, instructor):
    """Fourteen 40-minute flights and one of 39 minutes are 9 h 59 min."""
    student = _student_with_flights([40] * 14, instructor=instructor)
    last = Flight.objects.filter(pilot=student).latest("logsheet__log_date")
    last_day = Logsheet.objects.create(
        log_date=last.logsheet.log_date + timedelta(days=1),
        airfield=last.logsheet.airfield,
        created_by=student,
    )
    Flight.objects.create(
        logsheet=last_day,
        pilot=student,
        instructor=instructor,
        glider=last.glider,
        launch_time=time(8, 0),
        landing_time=time(8, 39),
    )

    response = _page(client, student)

    metrics = response.context["flight_metrics"]
    assert metrics.total_hours < 10
    assert metrics.total_hours == pytest.approx(10 - 1 / 60)
    # Not met in the 10-hour table, met in the 3-hour one.
    assert _row_marks(response.content.decode(), "Total Glider Flight Time (h)") == [
        (False, True),
        (True, False),
    ]


@pytest.mark.django_db
def test_flights_without_both_times_add_no_time(client, instructor):
    """A flight with no landing time, or no launch time, counts as a flight
    but adds no hours."""
    student = _student_with_flights([40] * 15, instructor=instructor)
    first = Flight.objects.filter(pilot=student).earliest("logsheet__log_date")
    open_day = Logsheet.objects.create(
        log_date=date(2024, 12, 1),
        airfield=first.logsheet.airfield,
        created_by=student,
    )
    Flight.objects.create(
        logsheet=open_day,
        pilot=student,
        glider=first.glider,
        launch_time=time(8, 0),
        landing_time=None,
    )
    no_launch_day = Logsheet.objects.create(
        log_date=date(2024, 12, 2),
        airfield=first.logsheet.airfield,
        created_by=student,
    )
    Flight.objects.create(
        logsheet=no_launch_day,
        pilot=student,
        glider=first.glider,
        launch_time=None,
        landing_time=time(9, 0),
    )

    metrics = _page(client, student).context["flight_metrics"]

    assert metrics.total_flights == 17
    assert metrics.total_hours == 10
    assert metrics.solo_flights == 2
    assert metrics.solo_hours == 0
