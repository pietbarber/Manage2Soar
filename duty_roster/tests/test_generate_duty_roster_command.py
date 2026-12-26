"""Tests for the ``generate_duty_roster`` management command."""

from datetime import date
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from duty_roster.models import DutyAssignment, DutyAssignmentRole
from duty_roster.roster_generator import clear_operational_season_cache
from logsheet.models import Airfield
from members.models import Member
from siteconfig.models import SiteConfiguration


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
    first_day_slots = set()
    for line in lines[saturday + 1 :]:
        if not line.startswith("  - "):
            break
        first_day_slots.add(line)
    # The only duty officer is the sole candidate, so the weighted-random
    # choice is deterministic; the other roles have no eligible member.
    assert "  - Duty_Officer: Dana Officer" in first_day_slots
    assert "  - Instructor: ❌ None" in first_day_slots


def _site_config(**flags):
    scheduling = {
        "schedule_instructors": False,
        "schedule_tow_pilots": False,
        "schedule_duty_officers": False,
        "schedule_assistant_duty_officers": False,
        "schedule_commercial_pilots": False,
    }
    scheduling.update(flags)
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        **scheduling,
    )


def _run(*args):
    out = StringIO()
    call_command("generate_duty_roster", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_only_the_roles_the_club_schedules_are_proposed():
    """A disabled legacy role is left out; an enabled commercial role is in."""
    _site_config(schedule_duty_officers=True, schedule_commercial_pilots=True)

    output = _run("2026", "6")

    assert "Duty Roster for June 2026" in output
    assert "  - Duty_Officer:" in output
    assert "  - Commercial_Pilot:" in output
    assert "Instructor" not in output
    assert "Towpilot" not in output
    assert "Assistant_Duty_Officer" not in output


@pytest.mark.django_db
def test_a_club_that_schedules_no_roles_gets_no_proposal():
    _site_config()

    output = _run("2026", "6")

    assert "does not schedule any duty roles" in output
    assert "Duty Roster for" not in output
    assert "🗓" not in output


@pytest.mark.django_db
@pytest.mark.parametrize(
    "year, month",
    [
        ("0", "6"),
        ("2026", "0"),
        ("2026", "13"),
        ("10000", "6"),
        ("99999999999", "6"),
    ],
)
def test_an_invalid_year_or_month_is_rejected_without_a_roster(year, month):
    out = StringIO()

    with pytest.raises(CommandError, match="not a valid"):
        call_command("generate_duty_roster", year, month, stdout=out)

    assert out.getvalue() == ""


@pytest.mark.django_db
@pytest.mark.parametrize("use_ortools", [False, True])
def test_the_command_writes_no_roster_rows(use_ortools, monkeypatch):
    """Issue #1298: the command only prints; an existing roster is untouched."""
    config = _site_config(schedule_duty_officers=True, schedule_instructors=True)
    config.use_ortools_scheduler = use_ortools
    config.save()
    airfield = Airfield.objects.create(name="Test Field", identifier="TEST")
    officers = [
        Member.objects.create(
            username=f"officer{n}",
            first_name=f"Officer{n}",
            last_name="Member",
            email=f"officer{n}@example.com",
            membership_status="Full Member",
            duty_officer=True,
            instructor=True,
        )
        # Enough members for OR-Tools to fill every slot; with too few it
        # reports the month infeasible and the generator falls back to legacy.
        for n in range(6)
    ]
    existing = DutyAssignment.objects.create(
        date=date(2026, 6, 6),
        location=airfield,
        duty_officer=officers[0],
        notes="Published earlier",
    )
    assignments_before = list(
        DutyAssignment.objects.order_by("pk").values(
            "pk", "date", "duty_officer_id", "instructor_id", "notes"
        )
    )
    role_rows_before = list(
        DutyAssignmentRole.objects.order_by("pk").values(
            "pk", "assignment_id", "role_key", "member_id"
        )
    )

    if use_ortools:
        # Make sure the roster really comes from OR-Tools, not the fallback.
        def no_fallback(*args, **kwargs):
            raise AssertionError("fell back to the legacy scheduler")

        monkeypatch.setattr(
            "duty_roster.roster_generator._generate_roster_legacy", no_fallback
        )

    output = _run("2026", "6")

    assert "Duty Roster for June 2026" in output
    assert (
        list(
            DutyAssignment.objects.order_by("pk").values(
                "pk", "date", "duty_officer_id", "instructor_id", "notes"
            )
        )
        == assignments_before
    )
    assert (
        list(
            DutyAssignmentRole.objects.order_by("pk").values(
                "pk", "assignment_id", "role_key", "member_id"
            )
        )
        == role_rows_before
    )
    assert role_rows_before, "the seeded day should have a synced role row"
    existing.refresh_from_db()
    assert existing.duty_officer == officers[0]
