"""A flight flown with an instructor who is not a member is dual, not solo
(issue #1386).

Such a flight has no ``instructor`` row, only a name in
``guest_instructor_name`` or ``legacy_instructor_name`` (legacy imports
write both when no member matches). The checkride page, and the first-solo
date and per-glider table on the instruction record, looked at the
``instructor`` row alone.
"""

from datetime import date, time, timedelta

import pytest
from django.urls import reverse

from instructors.utils import (
    flight_has_instructor_q,
    get_flight_summary_for_member,
    get_logbook_glider_time_summary,
    has_logbook_instructor_context,
)
from logsheet.models import Airfield, Flight, Glider, Logsheet
from members.models import Member
from siteconfig.models import MembershipStatus


@pytest.fixture
def student(db):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    return Member.objects.create_user(
        username="guest-cfi-student", membership_status="Full Member"
    )


@pytest.fixture
def member_instructor(db):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    return Member.objects.create_user(
        username="guest-cfi-instructor",
        membership_status="Full Member",
        instructor=True,
    )


def _flight(student, day, **fields):
    """A one-hour flight by ``student`` on ``day``."""
    airfield, _ = Airfield.objects.get_or_create(
        identifier="KFRR", defaults={"name": "Front Royal"}
    )
    glider, _ = Glider.objects.get_or_create(
        n_number="N1386", defaults={"club_owned": True}
    )
    logsheet, _ = Logsheet.objects.get_or_create(
        log_date=day, airfield=airfield, defaults={"created_by": student}
    )
    return Flight.objects.create(
        logsheet=logsheet,
        pilot=student,
        glider=glider,
        launch_time=time(9, 0),
        landing_time=time(10, 0),
        **fields,
    )


def _metrics(client, student):
    client.force_login(student)
    response = client.get(
        reverse("instructors:needed_for_checkride", args=[student.pk])
    )
    assert response.status_code == 200
    return response.context["flight_metrics"]


# A day inside the page's two-calendar-month window whenever the test runs.
RECENT = date.today() - timedelta(days=1)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name_field", ["guest_instructor_name", "legacy_instructor_name"]
)
def test_checkride_page_counts_a_named_instructor_flight_as_training(
    client, student, name_field
):
    _flight(student, RECENT, **{name_field: "Pat Visitor"})

    metrics = _metrics(client, student)

    assert metrics.total_flights == 1
    assert metrics.total_hours == 1
    assert metrics.solo_flights == 0
    assert metrics.solo_hours == 0
    assert metrics.instr_recent == 1
    assert metrics.instr_recent_dates == [RECENT]


@pytest.mark.django_db
def test_checkride_page_counts_each_kind_of_flight_once(
    client, student, member_instructor
):
    """One solo flight and one of each kind of instructor flight."""
    _flight(student, RECENT)
    _flight(student, RECENT - timedelta(days=1), instructor=member_instructor)
    _flight(student, RECENT - timedelta(days=2), guest_instructor_name="Pat Visitor")
    _flight(student, RECENT - timedelta(days=3), legacy_instructor_name="Lee Legacy")

    metrics = _metrics(client, student)

    assert metrics.total_flights == 4
    assert metrics.solo_flights == 1
    assert metrics.solo_hours == 1
    assert metrics.instr_recent == 3
    assert metrics.total_hours == 4


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["", "   ", None])
@pytest.mark.parametrize(
    "name_field", ["guest_instructor_name", "legacy_instructor_name"]
)
def test_checkride_page_treats_a_blank_instructor_name_as_no_instructor(
    client, student, name_field, blank
):
    _flight(student, RECENT, **{name_field: blank})

    metrics = _metrics(client, student)

    assert metrics.solo_flights == 1
    assert metrics.solo_hours == 1
    assert metrics.instr_recent == 0


@pytest.mark.django_db
def test_named_instructor_flight_outside_the_window_is_not_recent_training(
    client, student
):
    _flight(student, date(2020, 5, 1), guest_instructor_name="Pat Visitor")

    metrics = _metrics(client, student)

    assert metrics.solo_flights == 0
    assert metrics.instr_recent == 0


@pytest.mark.django_db
def test_first_solo_is_the_first_flight_without_any_instructor(client, student):
    """Earlier flights with a named instructor are not the first solo."""
    _flight(student, date(2024, 3, 1), legacy_instructor_name="Lee Legacy")
    _flight(student, date(2024, 4, 1), guest_instructor_name="Pat Visitor")
    _flight(student, date(2024, 5, 1))
    _flight(student, date(2024, 6, 1))

    client.force_login(student)
    response = client.get(
        reverse("instructors:member_instruction_record", args=[student.pk])
    )

    assert response.status_code == 200
    assert response.context["first_solo_str"] == "2024-05-01"


@pytest.mark.django_db
def test_no_first_solo_when_every_flight_had_an_instructor(client, student):
    _flight(student, date(2024, 3, 1), legacy_instructor_name="Lee Legacy")

    client.force_login(student)
    response = client.get(
        reverse("instructors:member_instruction_record", args=[student.pk])
    )

    assert response.status_code == 200
    assert response.context["first_solo_str"] == ""


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"guest_instructor_name": "Pat Visitor"},
        {"legacy_instructor_name": "Lee Legacy"},
        {"guest_instructor_name": ""},
        {"guest_instructor_name": "  "},
        {"legacy_instructor_name": " \t"},
        {"guest_instructor_name": " Pat ", "legacy_instructor_name": None},
        # Whitespace that ``str.strip()`` removes but PostgreSQL's ``\\S``
        # treats as a character.
        {"guest_instructor_name": "\u00a0"},
        {"legacy_instructor_name": "\u2007\u202f"},
        {"guest_instructor_name": "\u0085\u001c\u001f"},
        {"legacy_instructor_name": "\u2003\u3000\u2028\u1680\u205f"},
        {"guest_instructor_name": "\u00a0Pat\u00a0"},
    ],
)
def test_the_query_filter_agrees_with_the_per_flight_rule(student, fields):
    """``flight_has_instructor_q`` selects exactly the flights for which
    ``has_logbook_instructor_context`` is true."""
    flight = _flight(student, RECENT, **fields)

    selected = Flight.objects.filter(flight_has_instructor_q(), pk=flight.pk).exists()
    excluded = (
        not Flight.objects.exclude(flight_has_instructor_q())
        .filter(pk=flight.pk)
        .exists()
    )

    assert selected == has_logbook_instructor_context(flight)
    assert excluded == selected


@pytest.mark.django_db
def test_the_query_filter_selects_a_member_instructor(student, member_instructor):
    flight = _flight(student, RECENT, instructor=member_instructor)

    assert Flight.objects.filter(flight_has_instructor_q(), pk=flight.pk).exists()
    assert has_logbook_instructor_context(flight)


def _summary_row(rows, n_number="N1386"):
    return next(row for row in rows if row["n_number"] == n_number)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name_field", ["guest_instructor_name", "legacy_instructor_name"]
)
def test_flight_summary_counts_a_named_instructor_flight_as_with_instructor(
    student, name_field
):
    _flight(student, date(2024, 3, 1), **{name_field: "Pat Visitor"})

    rows = get_flight_summary_for_member(student)

    for row in (_summary_row(rows), _summary_row(rows, "Totals")):
        assert row["solo_count"] == 0
        assert row["solo_time"] == "0:00"
        assert row["solo_last"] is None
        assert row["with_count"] == 1
        assert row["with_time"] == "1:00"
        assert row["with_last"] == date(2024, 3, 1)
        assert row["total_count"] == 1


@pytest.mark.django_db
def test_flight_summary_splits_each_kind_of_flight_once(student, member_instructor):
    """Solo and with-instructor add up to the total, with nothing in both."""
    _flight(student, date(2024, 3, 1))
    _flight(student, date(2024, 3, 2), instructor=member_instructor)
    _flight(student, date(2024, 3, 3), guest_instructor_name="Pat Visitor")
    _flight(student, date(2024, 3, 4), legacy_instructor_name="Lee Legacy")
    _flight(student, date(2024, 3, 5), guest_instructor_name="  ")

    row = _summary_row(get_flight_summary_for_member(student))

    assert row["solo_count"] == 2
    assert row["solo_last"] == date(2024, 3, 5)
    assert row["with_count"] == 3
    assert row["with_last"] == date(2024, 3, 4)
    assert row["total_count"] == 5


@pytest.mark.django_db
def test_instruction_record_table_and_first_solo_agree(client, student):
    """Every flight had a named instructor: no first solo, no solo flights."""
    _flight(student, date(2024, 3, 1), legacy_instructor_name="Lee Legacy")
    _flight(student, date(2024, 4, 1), guest_instructor_name="Pat Visitor")

    client.force_login(student)
    response = client.get(
        reverse("instructors:member_instruction_record", args=[student.pk])
    )

    assert response.status_code == 200
    assert response.context["first_solo_str"] == ""
    row = _summary_row(response.context["flights_summary"])
    assert row["solo_count"] == 0
    assert row["with_count"] == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields,dual",
    [
        ({}, False),
        ({"guest_instructor_name": "Pat Visitor"}, True),
        ({"legacy_instructor_name": "Lee Legacy"}, True),
        ({"guest_instructor_name": "   "}, False),
        ({"legacy_instructor_name": "\t"}, False),
        ({"guest_instructor_name": "\u00a0"}, False),
    ],
)
def test_logbook_glider_summary_uses_the_same_rule(student, fields, dual):
    """The logbook's per-model summary counts a flight as dual received, or
    as solo, by the same rule; a whitespace-only name is no instructor."""
    flight = _flight(student, date(2024, 3, 1), **fields)
    flight.glider.make = "Schleicher"
    flight.glider.model = "ASK 21"
    flight.glider.save()

    summary = get_logbook_glider_time_summary(student)

    row = summary[0]
    assert row["dual_received_count"] == (1 if dual else 0)
    assert row["solo_count"] == (0 if dual else 1)


@pytest.mark.django_db
def test_logbook_opening_balance_uses_the_same_rule(client, student):
    """The logbook's opening balance for a year counts earlier flights with
    a named instructor as dual received, and a whitespace-only name as none."""
    _flight(student, date(2024, 3, 1), guest_instructor_name="Pat Visitor")
    _flight(student, date(2024, 3, 2), legacy_instructor_name="Lee Legacy")
    _flight(student, date(2024, 3, 3))
    _flight(student, date(2024, 3, 4), guest_instructor_name="\t")
    _flight(student, date(2024, 3, 5), legacy_instructor_name="\u00a0")
    _flight(student, date(2025, 3, 1))

    client.force_login(student)
    response = client.get(reverse("instructors:member_logbook"), {"year": 2025})

    assert response.status_code == 200
    opening = response.context["opening_balance"]
    assert opening["year"] == 2025
    assert opening["dual_received"] == "2:00"
    assert opening["solo"] == "3:00"
    assert opening["total"] == "5:00"
