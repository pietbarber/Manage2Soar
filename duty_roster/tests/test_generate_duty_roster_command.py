"""Tests for the ``generate_duty_roster`` management command."""

from io import StringIO

import pytest
from django.core.management import call_command

from duty_roster.roster_generator import clear_operational_season_cache
from members.models import Member


@pytest.fixture(autouse=True)
def _fresh_operational_season_cache():
    # The season cache is module-level and survives DB rollback; bounds left
    # behind by another test could filter out the requested dates.
    clear_operational_season_cache()
    yield
    clear_operational_season_cache()


@pytest.mark.django_db
def test_generate_duty_roster_prints_roster_for_month():
    """The command prints each duty day with its filled and unfilled slots."""
    Member.objects.create(
        username="duty_officer_one",
        first_name="Dana",
        last_name="Officer",
        email="dana@example.com",
        membership_status="Full Member",
        duty_officer=True,
    )
    out = StringIO()

    call_command("generate_duty_roster", "2026", "6", stdout=out)

    output = out.getvalue()
    assert "Duty Roster for June 2026" in output
    lines = output.splitlines()
    saturday = next(i for i, line in enumerate(lines) if "Saturday, June 06" in line)
    # Role order within a day follows the scarcity sort, so compare as a set.
    first_day_slots = set(lines[saturday + 1 : saturday + 5])
    # The only duty officer is the sole candidate, so the weighted-random
    # choice is deterministic; the other roles have no eligible member.
    assert "  - Duty_Officer: Dana Officer" in first_day_slots
    assert "  - Instructor: ❌ None" in first_day_slots
