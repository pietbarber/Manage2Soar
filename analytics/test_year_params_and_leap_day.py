"""Dashboard year parameters and day 366 of a leap year (issue #1280,
items 1 and 2)."""

from datetime import date, time

import pytest
from django.contrib.auth import get_user_model

from analytics.queries import cumulative_flights_by_year, time_of_day_operations
from logsheet.models import Airfield, Flight, Glider, Logsheet

User = get_user_model()


@pytest.fixture
def member(db):
    return User.objects.create_user(
        username="analytics-member",
        is_active=True,
        membership_status="Full Member",
        is_superuser=True,
    )


def _fly(member, log_date, count):
    airfield, _ = Airfield.objects.get_or_create(
        identifier="KFRR", defaults={"name": "Front Royal"}
    )
    glider, _ = Glider.objects.get_or_create(
        n_number="N1280A", defaults={"club_owned": True, "is_active": True}
    )
    logsheet = Logsheet.objects.create(
        log_date=log_date, airfield=airfield, created_by=member, finalized=True
    )
    for i in range(count):
        Flight.objects.create(
            logsheet=logsheet,
            pilot=member,
            glider=glider,
            launch_time=time(10 + i, 0),
            landing_time=time(10 + i, 30),
        )


# ---------------------------------------------------------------------------
# Item 1: start / end query parameters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "start=abc",
        "end=abc",
        "start=",
        "end=",
        "start=2020.5",
        "start=-5",
        "start=0",
        "end=99999999999999999999",
        "start=1&end=999999999",
    ],
)
def test_an_unusable_year_falls_back_to_the_default_range(client, member, query):
    client.force_login(member)

    response = client.get(f"/analytics/?{query}")

    assert response.status_code == 200
    this_year = date.today().year
    default = client.get("/analytics/").context
    if "start" in query and "end=999" not in query:
        assert response.context["start"] == default["start"] == this_year - 14
    if "end" in query:
        assert response.context["end"] == default["end"] == this_year


def test_a_valid_year_range_is_used(client, member):
    client.force_login(member)

    response = client.get("/analytics/?start=2020&end=2022")

    assert response.status_code == 200
    assert response.context["start"] == 2020
    assert response.context["end"] == 2022


# ---------------------------------------------------------------------------
# Item 2: 31 December of a leap year is day 366
# ---------------------------------------------------------------------------


def test_cumulative_curve_includes_31_december_of_a_leap_year(member):
    _fly(member, date(2024, 12, 30), 2)
    _fly(member, date(2024, 12, 31), 3)

    result = cumulative_flights_by_year(2024, 2024, finalized_only=True)

    assert result["totals"][2024] == 5
    assert result["labels"][-1] == 366
    assert len(result["data"][2024]) == len(result["labels"])
    assert result["data"][2024][-1] == 5


def test_cumulative_curve_of_an_ordinary_year_has_no_day_366(member):
    _fly(member, date(2023, 12, 31), 2)

    result = cumulative_flights_by_year(2023, 2024, finalized_only=True)

    # Day 365 is the last day of 2023; it has no day 366 to plot.
    assert result["data"][2023][364] == 2
    assert result["data"][2023][-1] is None
    assert result["data"][2024][-1] == 0
    assert len(result["data"][2023]) == len(result["data"][2024])


def test_time_of_day_chart_includes_31_december_of_a_leap_year(member):
    _fly(member, date(2024, 12, 31), 1)

    result = time_of_day_operations(2024, 2024, finalized_only=True)

    assert [point["x"] for point in result["takeoff_points"]] == [366]
    assert [point["x"] for point in result["landing_points"]] == [366]
