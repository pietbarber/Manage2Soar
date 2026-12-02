"""
Tests for passenger display on the logsheet manage page.

Issue #1164: Logsheet: Display passenger names on finalized logsheet flight table.

The Flight Operations table on the manage page must show each flight's passenger
(registered member or non-member guest) under the pilot name in both Active and
Finalized logsheets, so the full occupant manifest is visible at a glance.

Note on assertions: names are asserted by last name (a stable substring of both
the `full_display_name` template filter and the `Member.full_display_name`
property, which differ in nickname/suffix handling). Test members use
distinctive last names so counts are unambiguous.
"""

from datetime import time

import pytest
from django.urls import reverse

from logsheet.models import Flight
from members.models import Member


@pytest.fixture
def pilot(db):
    """Create a pilot member."""
    return Member.objects.create(
        username="pp_pilot",
        first_name="Test",
        last_name="Pilotson",
        membership_status="Full Member",
    )


@pytest.fixture
def passenger(db):
    """Create a passenger member (distinctive last name for assertions)."""
    return Member.objects.create(
        username="pp_passenger",
        first_name="Tara",
        last_name="Adams",
        membership_status="Full Member",
    )


@pytest.fixture
def instructor(db):
    """Create an instructor member (distinctive last name for assertions)."""
    return Member.objects.create(
        username="pp_instructor",
        first_name="Duty",
        last_name="Instructador",
        membership_status="Full Member",
        instructor=True,
    )


def _make_flight(logsheet, pilot, **kwargs):
    """Create a minimal landed flight for the manage-page table."""
    return Flight.objects.create(
        logsheet=logsheet,
        pilot=pilot,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
        release_altitude=3000,
        **kwargs,
    )


@pytest.mark.django_db
class TestFinalizedPassengerDisplay:
    """Issue #1164: passengers must appear on the finalized logsheet flight table."""

    def test_finalized_logsheet_displays_member_passenger(
        self, client, logsheet, glider, pilot, passenger, active_member
    ):
        """A registered-member passenger shows under the pilot on a finalized logsheet."""
        logsheet.finalized = True
        logsheet.save(update_fields=["finalized"])

        _make_flight(logsheet, pilot, glider=glider, passenger=passenger)

        client.force_login(active_member)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

        assert response.status_code == 200
        assert response.content.count(b"Adams") == 1

    def test_finalized_logsheet_displays_guest_passenger(
        self, client, logsheet, glider, pilot, active_member
    ):
        """A non-member (guest) passenger shows under the pilot on a finalized logsheet."""
        logsheet.finalized = True
        logsheet.save(update_fields=["finalized"])

        _make_flight(logsheet, pilot, glider=glider, passenger_name="Bill Guesty")

        client.force_login(active_member)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

        assert response.status_code == 200
        assert b"Bill Guesty" in response.content

    def test_active_logsheet_still_displays_member_passenger(
        self, client, logsheet, glider, pilot, passenger, active_member
    ):
        """Regression guard: active (unfinalized) logsheets still show the passenger."""
        _make_flight(logsheet, pilot, glider=glider, passenger=passenger)

        client.force_login(active_member)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

        assert response.status_code == 200
        # Appears in the pilot cell plus the Edit button's data-passenger-name attribute.
        assert response.content.count(b"Adams") >= 1

    def test_finalized_logsheet_does_not_duplicate_instructor(
        self, client, logsheet, glider, pilot, passenger, instructor, active_member
    ):
        """When finalized, the instructor renders only in its own column, not the pilot cell.

        The finalized layout renders the instructor name exactly twice (the
        instructor column cell plus that cell's data-sort attribute). A
        regression that also renders it in the pilot cell would add a third
        occurrence, and the passenger must still be present exactly once.
        """
        logsheet.finalized = True
        logsheet.save(update_fields=["finalized"])

        _make_flight(
            logsheet, pilot, glider=glider, instructor=instructor, passenger=passenger
        )

        client.force_login(active_member)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

        assert response.status_code == 200
        assert b"Instructador" in response.content
        assert response.content.count(b"Instructador") == 2
        assert b"Adams" in response.content
        assert response.content.count(b"Adams") == 1
