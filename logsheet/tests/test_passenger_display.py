"""
Tests for passenger display on the logsheet manage page.

Issue #1164: Logsheet: Display passenger names on finalized logsheet flight table.

The Flight Operations table on the manage page must show each flight's passenger
(registered member or non-member guest) under the pilot name in both Active and
Finalized logsheets, so the full occupant manifest is visible at a glance.

Note on assertions: names are asserted by last name (a stable substring of both
the `full_display_name` template filter and the `Member.full_display_name`
property, which differ in nickname/suffix handling). Test members use
distinctive last names so counts are unambiguous. Passenger display is asserted
against the pilot cell's rendered text (not the whole response), because the
active sheet's Edit button also embeds the passenger name in a
`data-passenger-name` attribute and would mask a lost visible rendering.
"""

from datetime import time
from html.parser import HTMLParser

import pytest
from django.urls import reverse

from logsheet.models import Flight
from members.models import Member

# Void elements never receive an end tag; they must not affect depth tracking.
_VOID_ELEMENTS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class PilotCellText(HTMLParser):
    """Collect the rendered text of each ``<td class="pilot-col">`` cell."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells = []
        self._depth = 0
        self._chunk = None

    def handle_starttag(self, tag, attrs):
        if self._chunk is not None:
            if tag not in _VOID_ELEMENTS:
                self._depth += 1
            return
        classes = (dict(attrs).get("class") or "").split()
        if tag == "td" and "pilot-col" in classes:
            self._depth = 1
            self._chunk = []

    def handle_endtag(self, tag):
        if self._chunk is None or tag in _VOID_ELEMENTS:
            return
        self._depth -= 1
        if self._depth == 0:
            self.cells.append("".join(self._chunk))
            self._chunk = None

    def handle_data(self, data):
        if self._chunk is not None:
            self._chunk.append(data)


def _pilot_cells(html):
    """Return the text content of every pilot cell in the page HTML."""
    parser = PilotCellText()
    parser.feed(html)
    return parser.cells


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
        assert any("Adams" in cell for cell in _pilot_cells(response.content.decode()))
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
        assert any(
            "Bill Guesty" in cell for cell in _pilot_cells(response.content.decode())
        )

    def test_active_logsheet_still_displays_member_passenger(
        self, client, logsheet, glider, pilot, passenger, active_member
    ):
        """Regression guard: active (unfinalized) logsheets still show the passenger."""
        _make_flight(logsheet, pilot, glider=glider, passenger=passenger)

        client.force_login(active_member)
        response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

        assert response.status_code == 200
        # Assert on the visible pilot cell, not the whole response: the Edit button's
        # data-passenger-name attribute also carries the name and would mask a lost
        # visible rendering.
        assert any("Adams" in cell for cell in _pilot_cells(response.content.decode()))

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
