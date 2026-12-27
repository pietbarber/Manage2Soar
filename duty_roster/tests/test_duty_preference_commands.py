"""Tests for ``import_duty_constraints`` and ``backfill_duty_preferences``.

The import must not turn an explicit zero rate into a positive one and must
be safe to rerun; the backfill must create only rows that the member's own
preference form would accept, and must never touch an existing row.
"""

import json
import re
from datetime import date
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse

from duty_roster.forms import DutyPreferenceForm
from duty_roster.models import (
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    DutyRoleDefinition,
    MemberBlackout,
)
from duty_roster.roster_generator import (
    clear_operational_season_cache,
    generate_roster_legacy,
)
from duty_roster.utils.preference_policy import (
    DUTY_ROLE_FIELDS,
    even_split_role_percentages,
    percent_total_is_valid,
    scheduled_preference_roles,
)
from members.models import Member
from siteconfig.models import SiteConfiguration

PERCENT_FIELDS = (
    "instructor_percent",
    "duty_officer_percent",
    "ado_percent",
    "towpilot_percent",
    "commercial_pilot_percent",
)
ALL_ROLES = {
    "instructor",
    "duty_officer",
    "assistant_duty_officer",
    "towpilot",
    "commercial_pilot",
}


@pytest.fixture(autouse=True)
def _fresh_roster_caches():
    # The tenant default rate and the operational season bounds are cached
    # outside the test transaction.
    clear_operational_season_cache()
    yield
    clear_operational_season_cache()


def _member(username, first_name, last_name, **flags):
    return Member.objects.create(
        username=username,
        email=f"{username}@example.com",
        first_name=first_name,
        last_name=last_name,
        membership_status="Full Member",
        is_active=True,
        **flags,
    )


def _site_config(**overrides):
    values = {
        "schedule_instructors": True,
        "schedule_tow_pilots": True,
        "schedule_duty_officers": True,
        "schedule_assistant_duty_officers": True,
        "schedule_commercial_pilots": True,
    }
    values.update(overrides)
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        **values,
    )


def _percents(pref):
    return {field: getattr(pref, field) for field in PERCENT_FIELDS}


def _snapshot():
    """Every row the two commands can write, for exact before/after checks."""
    return {
        "preferences": sorted(
            DutyPreference.objects.values_list(
                "member__username",
                "preferred_day",
                "comment",
                "dont_schedule",
                "scheduling_suspended",
                "suspended_reason",
                "last_duty_date",
                *PERCENT_FIELDS,
                "max_assignments_per_month",
                "allow_weekend_double",
            )
        ),
        "pairings": sorted(
            DutyPairing.objects.values_list("member__username", "pair_with__username")
        ),
        "avoidances": sorted(
            DutyAvoidance.objects.values_list(
                "member__username", "avoid_with__username"
            )
        ),
        "blackouts": sorted(
            MemberBlackout.objects.values_list("member__username", "date")
        ),
    }


# ---------------------------------------------------------------------------
# import_duty_constraints
# ---------------------------------------------------------------------------


def _run_import(tmp_path, records):
    path = tmp_path / "membership.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    out = StringIO()
    call_command("import_duty_constraints", str(path), stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_import_keeps_explicit_zero_cap_across_repeated_runs(tmp_path):
    """A zero rate is an opt-out, not a missing value."""
    member = _member("zero_cap", "Zara", "Zero", instructor=True)
    DutyPreference.objects.create(
        member=member, max_assignments_per_month=Decimal("0.00")
    )
    records = [{"name": "Zara Zero", "preferred-day": "sat"}]

    for _run in range(3):
        _run_import(tmp_path, records)
        pref = DutyPreference.objects.get(member=member)
        assert pref.max_assignments_per_month == Decimal("0.00")

    assert DutyPreference.objects.count() == 1
    assert DutyPreference.objects.get(member=member).preferred_day == "sat"


@pytest.mark.django_db
@pytest.mark.parametrize("rate", ["0.50", "1.25", "3.00", "12.00"])
def test_import_leaves_existing_non_zero_and_fractional_caps(tmp_path, rate):
    member = _member("has_cap", "Casey", "Capped", towpilot=True)
    DutyPreference.objects.create(member=member, max_assignments_per_month=rate)

    _run_import(tmp_path, [{"name": "Casey Capped"}])
    _run_import(tmp_path, [{"name": "Casey Capped"}])

    assert DutyPreference.objects.get(
        member=member
    ).max_assignments_per_month == Decimal(rate)


TENANT_DEFAULT_CASES = [
    # (tenant default, or None for no SiteConfiguration row; expected new rate)
    pytest.param(0, Decimal("0.00"), id="zero-disables"),
    pytest.param(5, Decimal("5.00"), id="five"),
    pytest.param(12, Decimal("12.00"), id="field-maximum"),
    pytest.param(20, Decimal("12.00"), id="clamped-to-field-maximum"),
    # get_default_max_assignments_per_month() returns 8 with no configuration.
    pytest.param(None, Decimal("8.00"), id="no-site-configuration"),
]


def _tenant_default(value):
    if value is not None:
        _site_config(duty_default_max_assignments_per_month=value)


@pytest.mark.django_db
@pytest.mark.parametrize("tenant_default,expected_rate", TENANT_DEFAULT_CASES)
def test_import_created_row_gets_tenant_default_rate(
    tmp_path, tenant_default, expected_rate
):
    """Creating the row must not change the cap the member had without one."""
    _tenant_default(tenant_default)
    member = _member("new_row", "Nora", "Newrow", duty_officer=True)

    _run_import(tmp_path, [{"name": "Nora Newrow"}])

    pref = DutyPreference.objects.get(member=member)
    assert pref.max_assignments_per_month == expected_rate
    pref.full_clean()


@pytest.mark.django_db
def test_import_rerun_changes_nothing(tmp_path):
    """Exact row counts and values are the same after a second and third run."""
    alice = _member("alice", "Alice", "Anders", instructor=True)
    bob = _member("bob", "Bob", "Baker", towpilot=True)
    carol = _member("carol", "Carol", "Clark", duty_officer=True)
    DutyPreference.objects.create(
        member=bob,
        max_assignments_per_month=Decimal("0.00"),
        towpilot_percent=100,
        allow_weekend_double=True,
    )
    DutyPreference.objects.create(
        member=carol,
        max_assignments_per_month=Decimal("0.50"),
        duty_officer_percent=100,
        scheduling_suspended=True,
        suspended_reason="Medical",
    )
    MemberBlackout.objects.create(member=carol, date=date(2026, 7, 4))
    records = [
        {
            "name": "Alice Anders",
            "preferred-day": "sun",
            "comment": "Mornings only",
            "dont-schedule": "false",
            "last-duty-date": "2026-05-02",
            "schedule-with-member": "Bob Baker",
            "dont-schedule-with-member": "Carol Clark",
            "blackouts": ["06/06/2026", "06/07/2026"],
        },
        {"name": "Bob Baker", "dont-schedule": "true", "blackouts": ["06/13/2026"]},
        {"name": "Carol Clark"},
        {"name": "Nobody Matching This"},
    ]

    first_output = _run_import(tmp_path, records)
    after_first = _snapshot()

    assert "Skipping Nobody Matching This" in first_output
    assert DutyPreference.objects.count() == 3
    assert DutyPairing.objects.count() == 1
    assert DutyAvoidance.objects.count() == 1
    assert MemberBlackout.objects.count() == 4
    alice_pref = DutyPreference.objects.get(member=alice)
    assert alice_pref.preferred_day == "sun"
    assert alice_pref.comment == "Mornings only"
    assert alice_pref.last_duty_date == date(2026, 5, 2)
    # No SiteConfiguration row: the created row takes the built-in default of 8.
    assert alice_pref.max_assignments_per_month == Decimal("8.00")
    assert alice_pref.dont_schedule is False
    bob_pref = DutyPreference.objects.get(member=bob)
    # Bob's row already existed, so the file's "true" does not change it.
    assert bob_pref.dont_schedule is False
    assert bob_pref.max_assignments_per_month == Decimal("0.00")
    assert bob_pref.towpilot_percent == 100
    assert bob_pref.allow_weekend_double is True
    carol_pref = DutyPreference.objects.get(member=carol)
    assert carol_pref.max_assignments_per_month == Decimal("0.50")
    assert carol_pref.scheduling_suspended is True
    assert carol_pref.suspended_reason == "Medical"

    _run_import(tmp_path, records)
    assert _snapshot() == after_first
    _run_import(tmp_path, records)
    assert _snapshot() == after_first


@pytest.mark.django_db
def test_import_record_without_dont_schedule_keeps_existing_opt_out(tmp_path):
    """A record that says nothing about ``dont-schedule`` leaves the flag alone."""
    member = _member("opted_out", "Olive", "Optout", instructor=True)
    DutyPreference.objects.create(
        member=member, dont_schedule=True, suspended_reason="Travelling"
    )

    _run_import(tmp_path, [{"name": "Olive Optout", "comment": "note"}])

    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.suspended_reason == "Travelling"
    assert pref.comment == "note"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "file_value,expected",
    [
        ("true", True),
        ("yes", True),
        (1, True),
        (True, True),
        ("1", True),
        (" true ", True),
        ("TRUE", True),
        ("Y", True),
        ("Yes ", True),
        ("false", False),
        ("no", False),
        ("N", False),
        (" False", False),
        ("0", False),
        (0, False),
        (False, False),
        # A null or empty value says nothing, like a missing key.
        (None, False),
        ("", False),
        ("  ", False),
    ],
)
def test_import_created_row_gets_dont_schedule_from_file(
    tmp_path, file_value, expected
):
    member = _member("created", "Cleo", "Created", instructor=True)

    output = _run_import(
        tmp_path, [{"name": "Cleo Created", "dont-schedule": file_value}]
    )

    assert "dont-schedule" not in output
    assert DutyPreference.objects.get(member=member).dont_schedule is expected


@pytest.mark.django_db
@pytest.mark.parametrize("file_value", ["on", "maybe", "true-ish", 2, ["true"]])
def test_import_skips_whole_record_with_unrecognised_dont_schedule(
    tmp_path, file_value
):
    """Guessing "false" would hide an opt-out for good, so nothing is imported."""
    member = _member("unsure", "Uma", "Unsure", instructor=True)
    _member("pal", "Pat", "Pal", towpilot=True)
    _member("foe", "Finn", "Foe", towpilot=True)
    record = {
        "name": "Uma Unsure",
        "dont-schedule": file_value,
        "preferred-day": "sat",
        "comment": "note",
        "schedule-with-member": "Pat Pal",
        "dont-schedule-with-member": "Finn Foe",
        "blackouts": ["06/06/2026"],
    }
    before = _snapshot()

    output = _run_import(tmp_path, [record, {"name": "Pat Pal"}])

    assert f"Skipping Uma Unsure: unrecognised dont-schedule value {file_value!r}" in (
        output
    )
    assert "Imported constraints for Uma Unsure" not in output
    # The record after it is still imported.
    assert "Imported constraints for Pat Pal" in output
    assert not DutyPreference.objects.filter(member=member).exists()
    after = _snapshot()
    assert after["pairings"] == before["pairings"] == []
    assert after["avoidances"] == before["avoidances"] == []
    assert after["blackouts"] == before["blackouts"] == []
    assert DutyPreference.objects.count() == 1

    # The operator corrects the file and runs it again.
    _run_import(tmp_path, [{**record, "dont-schedule": "true"}])

    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.preferred_day == "sat"
    assert DutyPairing.objects.count() == 1
    assert DutyAvoidance.objects.count() == 1
    assert MemberBlackout.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "second_name",
    [
        pytest.param("Dana Duplicate", id="duplicate-name"),
        pytest.param("Dana Duplicat", id="fuzzy-match-on-same-member"),
    ],
)
def test_import_later_record_for_skipped_member_is_skipped_too(tmp_path, second_name):
    """Otherwise the later record would create the row without the opt-out."""
    member = _member("dana", "Dana", "Duplicate", instructor=True)
    _member("pal2", "Pia", "Pal", towpilot=True)
    records = [
        {
            "name": "Dana Duplicate",
            "dont-schedule": "maybe",
            "blackouts": ["06/06/2026"],
        },
        {
            "name": second_name,
            "comment": "second",
            "schedule-with-member": "Pia Pal",
            "blackouts": ["06/07/2026"],
        },
    ]

    output = _run_import(tmp_path, records)

    assert "unrecognised dont-schedule value 'maybe'" in output
    assert (
        f"Skipping {second_name}: an earlier record for Dana Duplicate was skipped"
        in output
    )
    assert "Imported constraints" not in output
    assert not DutyPreference.objects.filter(member=member).exists()
    assert DutyPairing.objects.count() == 0
    assert MemberBlackout.objects.count() == 0

    records[0]["dont-schedule"] = "true"
    _run_import(tmp_path, records)

    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.comment == "second"
    assert DutyPairing.objects.count() == 1
    assert MemberBlackout.objects.count() == 2


@pytest.mark.django_db
def test_import_unrecognised_second_record_cannot_undo_the_first(tmp_path):
    """Valid first, unrecognised second: the first's row stands, the second is skipped.

    The row then exists without the second record's opt-out, and a corrected
    rerun only warns; the operator has to set the flag by hand.
    """
    member = _member("dana2", "Dane", "Doubled", instructor=True)
    records = [
        {"name": "Dane Doubled", "comment": "first"},
        {"name": "Dane Doubled", "dont-schedule": "maybe", "blackouts": ["06/06/2026"]},
    ]

    output = _run_import(tmp_path, records)

    assert "Imported constraints for Dane Doubled" in output
    assert "Skipping Dane Doubled: unrecognised dont-schedule value 'maybe'" in output
    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is False
    assert pref.comment == "first"
    assert MemberBlackout.objects.count() == 0

    records[1]["dont-schedule"] = "true"
    rerun_output = _run_import(tmp_path, records)

    assert "the file says True. Not changed." in rerun_output
    assert DutyPreference.objects.get(member=member).dont_schedule is False
    assert MemberBlackout.objects.count() == 1


@pytest.mark.django_db
def test_import_unrecognised_dont_schedule_leaves_existing_row_untouched(tmp_path):
    member = _member("unsure2", "Una", "Unsuretwo", instructor=True)
    DutyPreference.objects.create(member=member)
    before = _snapshot()

    output = _run_import(
        tmp_path,
        [{"name": "Una Unsuretwo", "dont-schedule": "on", "comment": "not filled"}],
    )

    assert "Skipping Una Unsuretwo: unrecognised dont-schedule value 'on'" in output
    assert _snapshot() == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "existing,file_value,file_meaning",
    [(True, "false", False), (False, "true", True)],
)
def test_import_warns_when_file_opt_out_differs_from_existing_row(
    tmp_path, existing, file_value, file_meaning
):
    member = _member("differs", "Dov", "Differs", instructor=True)
    DutyPreference.objects.create(
        member=member, dont_schedule=existing, suspended_reason="x"
    )

    output = _run_import(
        tmp_path, [{"name": "Dov Differs", "dont-schedule": file_value}]
    )

    assert (
        f"Dov Differs already has a preference with dont_schedule={existing}; "
        f"the file says {file_meaning}. Not changed."
    ) in output
    assert DutyPreference.objects.get(member=member).dont_schedule is existing


@pytest.mark.django_db
@pytest.mark.parametrize(
    "existing,record",
    [
        (True, {"dont-schedule": "yes"}),
        (False, {"dont-schedule": "no"}),
        (True, {}),
        (True, {"dont-schedule": None}),
    ],
)
def test_import_does_not_warn_when_opt_out_agrees_or_is_unstated(
    tmp_path, existing, record
):
    member = _member("agrees", "Aggie", "Agrees", instructor=True)
    DutyPreference.objects.create(
        member=member, dont_schedule=existing, suspended_reason="x"
    )

    output = _run_import(tmp_path, [{"name": "Aggie Agrees", **record}])

    assert "Not changed" not in output
    assert DutyPreference.objects.get(member=member).dont_schedule is existing


@pytest.mark.django_db
def test_backfill_before_import_blocks_the_file_opt_out(tmp_path):
    """Why the docs say to import first: the backfilled row counts as existing."""
    _site_config()
    member = _member("order", "Orla", "Order", instructor=True)
    call_command("backfill_duty_preferences", stdout=StringIO())
    assert DutyPreference.objects.get(member=member).dont_schedule is False

    output = _run_import(tmp_path, [{"name": "Orla Order", "dont-schedule": "true"}])

    assert "the file says True. Not changed." in output
    assert DutyPreference.objects.get(member=member).dont_schedule is False


@pytest.mark.django_db
@pytest.mark.parametrize("file_value", ["false", "no", None, "", "true"])
def test_import_never_clears_existing_opt_out(tmp_path, file_value):
    member = _member("stated", "Stan", "Stated", instructor=True)
    DutyPreference.objects.create(
        member=member, dont_schedule=True, suspended_reason="Travelling"
    )

    for _run in range(2):
        _run_import(tmp_path, [{"name": "Stan Stated", "dont-schedule": file_value}])

    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.suspended_reason == "Travelling"


@pytest.mark.django_db
def test_import_never_sets_opt_out_on_existing_row(tmp_path):
    """A member who opted back in after the first import stays opted in."""
    member = _member("optin", "Opal", "Optin", instructor=True)
    records = [{"name": "Opal Optin", "dont-schedule": "true"}]

    _run_import(tmp_path, records)
    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    # The member opts back in on the preference page.
    pref.dont_schedule = False
    pref.save()

    _run_import(tmp_path, records)

    assert DutyPreference.objects.get(member=member).dont_schedule is False


@pytest.mark.django_db
def test_import_rerun_keeps_values_the_member_changed(tmp_path):
    member = _member("edited", "Edie", "Edited", instructor=True)
    records = [
        {
            "name": "Edie Edited",
            "preferred-day": "sat",
            "comment": "From the file",
            "last-duty-date": "2026-05-02",
        }
    ]
    _run_import(tmp_path, records)
    pref = DutyPreference.objects.get(member=member)
    assert (pref.preferred_day, pref.comment) == ("sat", "From the file")
    assert pref.last_duty_date == date(2026, 5, 2)
    pref.preferred_day = "sun"
    pref.comment = "My own note"
    pref.last_duty_date = date(2026, 6, 6)
    pref.max_assignments_per_month = Decimal("1.50")
    pref.save()

    _run_import(tmp_path, records)

    pref.refresh_from_db()
    assert pref.preferred_day == "sun"
    assert pref.comment == "My own note"
    assert pref.last_duty_date == date(2026, 6, 6)
    assert pref.max_assignments_per_month == Decimal("1.50")


@pytest.mark.django_db
def test_import_fills_only_empty_fields_of_existing_row(tmp_path):
    member = _member("partial", "Paz", "Partial", instructor=True)
    DutyPreference.objects.create(member=member, preferred_day="sun", comment="")
    records = [
        {
            "name": "Paz Partial",
            "preferred-day": "sat",
            "web-comment": "Filled in",
            "last-duty-date": "05/02/2026",
        }
    ]

    _run_import(tmp_path, records)

    pref = DutyPreference.objects.get(member=member)
    assert pref.preferred_day == "sun"
    assert pref.comment == "Filled in"
    assert pref.last_duty_date == date(2026, 5, 2)


@pytest.mark.django_db
@pytest.mark.parametrize("file_value", [False, 0, []])
@pytest.mark.parametrize("existing_row", [False, True])
def test_import_ignores_falsy_non_string_web_comment(
    tmp_path, file_value, existing_row
):
    """Only a comment with content is used; ``false``, ``0`` and ``[]`` are not."""
    member = _member("nocomment", "Nora", "Nocomment", instructor=True)
    if existing_row:
        DutyPreference.objects.create(member=member, comment="")
    stored_before = "" if existing_row else None

    _run_import(tmp_path, [{"name": "Nora Nocomment", "web-comment": file_value}])

    assert DutyPreference.objects.get(member=member).comment == stored_before


@pytest.mark.django_db
def test_import_comment_wins_over_web_comment(tmp_path):
    member = _member("twocomments", "Tova", "Twocomments", instructor=True)

    _run_import(
        tmp_path,
        [{"name": "Tova Twocomments", "comment": "Main", "web-comment": "Web"}],
    )

    assert DutyPreference.objects.get(member=member).comment == "Main"


@pytest.mark.django_db
def test_import_unparseable_last_duty_date_is_warned_and_left_out(tmp_path):
    member = _member("baddate", "Bo", "Baddate", instructor=True)

    output = _run_import(
        tmp_path, [{"name": "Bo Baddate", "last-duty-date": "May 2", "comment": "Kept"}]
    )

    assert "Bad last-duty-date for Bo Baddate: May 2" in output
    pref = DutyPreference.objects.get(member=member)
    assert pref.last_duty_date is None
    assert pref.comment == "Kept"


@pytest.mark.django_db
def test_import_spaces_only_preferred_day_is_ignored_without_warning(tmp_path):
    member = _member("blankday", "Blair", "Blankday", instructor=True)

    output = _run_import(tmp_path, [{"name": "Blair Blankday", "preferred-day": "   "}])

    assert "Bad preferred-day" not in output
    assert DutyPreference.objects.get(member=member).preferred_day is None


@pytest.mark.django_db
def test_import_rerun_recreates_related_rows_a_member_deleted(tmp_path):
    """Known limit: the command cannot tell a deleted row from one never made."""
    member = _member("deleter", "Dee", "Deleter", instructor=True)
    _member("friend", "Fran", "Friend", towpilot=True)
    records = [
        {
            "name": "Dee Deleter",
            "schedule-with-member": "Fran Friend",
            "blackouts": ["06/06/2026"],
        }
    ]
    _run_import(tmp_path, records)
    assert DutyPairing.objects.count() == 1
    assert MemberBlackout.objects.count() == 1
    DutyPairing.objects.filter(member=member).delete()
    MemberBlackout.objects.filter(member=member).delete()

    _run_import(tmp_path, records)

    assert DutyPairing.objects.count() == 1
    assert MemberBlackout.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "file_value,stored",
    [
        ("sat", "sat"),
        ("Sat", "sat"),
        ("SUN", "sun"),
        (" sun ", "sun"),
        ("Saturday", "sat"),
        ("sunday", "sun"),
    ],
)
def test_import_normalises_preferred_day(tmp_path, file_value, stored):
    """Case, surrounding spaces and full day names all reach the stored choice."""
    member = _member("dayform", "Daya", "Dayform", instructor=True)

    output = _run_import(
        tmp_path, [{"name": "Daya Dayform", "preferred-day": file_value}]
    )

    assert "Bad preferred-day" not in output
    pref = DutyPreference.objects.get(member=member)
    assert pref.preferred_day == stored
    pref.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize("file_value", ["weekend", "satur", "Sat/Sun", 6])
def test_import_unknown_preferred_day_is_warned_and_skipped(tmp_path, file_value):
    member = _member("dayunknown", "Dru", "Dayunknown", instructor=True)

    output = _run_import(
        tmp_path,
        [
            {
                "name": "Dru Dayunknown",
                "preferred-day": file_value,
                "comment": "Still imported",
                "dont-schedule": "true",
            }
        ],
    )

    assert f"Bad preferred-day for Dru Dayunknown: {file_value}" in output
    pref = DutyPreference.objects.get(member=member)
    assert pref.preferred_day is None
    assert pref.comment == "Still imported"
    assert pref.dont_schedule is True


BAD_VALUE_RECORDS = [
    # (extra record fields, text the warning must contain)
    pytest.param(
        {"last-duty-date": 20260502}, "Bad last-duty-date", id="non-string-date"
    ),
    pytest.param(
        {"preferred-day": "no preference"}, "Bad preferred-day", id="unknown-day"
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("bad_fields,warning", BAD_VALUE_RECORDS)
def test_import_skips_bad_value_and_created_row_keeps_opt_out(
    tmp_path, bad_fields, warning
):
    """A value the row cannot hold is warned about and left out, nothing more."""
    member = _member("badvalue", "Bea", "Badvalue", instructor=True)
    record = {
        "name": "Bea Badvalue",
        "dont-schedule": "true",
        "comment": "Kept",
        **bad_fields,
    }

    output = _run_import(tmp_path, [record])

    assert warning in output
    assert "Imported constraints for Bea Badvalue" in output
    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.comment == "Kept"
    assert pref.preferred_day is None
    assert pref.last_duty_date is None


@pytest.mark.django_db
@pytest.mark.parametrize("bad_fields,_warning", BAD_VALUE_RECORDS)
def test_import_corrected_rerun_after_bad_record_ends_opted_out(
    tmp_path, bad_fields, _warning
):
    """A first run with a bad value may not leave a row that hides the opt-out."""
    member = _member("retry", "Rhea", "Retry", instructor=True)
    good = {
        "name": "Rhea Retry",
        "dont-schedule": "true",
        "preferred-day": "sat",
        "last-duty-date": "2026-05-02",
    }

    _run_import(tmp_path, [{**good, **bad_fields}])
    _run_import(tmp_path, [good])

    assert DutyPreference.objects.get(member=member).dont_schedule is True


@pytest.mark.django_db
def test_import_failure_after_row_creation_leaves_complete_row(tmp_path):
    """The preference is written in one INSERT, so a later crash cannot split it."""
    member = _member("crash", "Cray", "Crash", instructor=True)
    record = {
        "name": "Cray Crash",
        "dont-schedule": "true",
        "preferred-day": "sun",
        "comment": "Whole row",
        "last-duty-date": "2026-05-02",
        # Not a list: the blackout loop raises after the preference exists.
        "blackouts": 5,
    }

    with pytest.raises(TypeError):
        _run_import(tmp_path, [record])

    pref = DutyPreference.objects.get(member=member)
    assert pref.dont_schedule is True
    assert pref.preferred_day == "sun"
    assert pref.comment == "Whole row"
    assert pref.last_duty_date == date(2026, 5, 2)


@pytest.mark.django_db
def test_import_non_string_blackout_is_warned_and_skipped(tmp_path):
    member = _member("blk", "Blake", "Blackout", instructor=True)

    output = _run_import(
        tmp_path, [{"name": "Blake Blackout", "blackouts": [20260606, "06/07/2026"]}]
    )

    assert "Invalid blackout date for Blake Blackout: 20260606" in output
    assert list(
        MemberBlackout.objects.filter(member=member).values_list("date", flat=True)
    ) == [date(2026, 6, 7)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "second_name",
    [
        pytest.param("Jon Smyth", id="duplicate-name"),
        # No member is called this; the fuzzy match lands on Jon Smyth.
        pytest.param("Jon Smythe", id="fuzzy-match-on-same-member"),
    ],
)
def test_import_first_record_wins_when_two_resolve_to_one_member(tmp_path, second_name):
    """The second record meets an existing row and may only fill empty fields."""
    member = _member("jon", "Jon", "Smyth", instructor=True)
    records = [
        {"name": "Jon Smyth", "preferred-day": "sat", "dont-schedule": "false"},
        {
            "name": second_name,
            "preferred-day": "sun",
            "dont-schedule": "true",
            "comment": "From the second record",
            "blackouts": ["06/06/2026"],
        },
    ]

    _run_import(tmp_path, records)

    assert DutyPreference.objects.count() == 1
    pref = DutyPreference.objects.get(member=member)
    assert pref.preferred_day == "sat"
    assert pref.dont_schedule is False
    # Empty after the first record, so the second one fills it.
    assert pref.comment == "From the second record"
    assert MemberBlackout.objects.filter(member=member).count() == 1


# ---------------------------------------------------------------------------
# backfill_duty_preferences
# ---------------------------------------------------------------------------


def _run_backfill():
    out = StringIO()
    call_command("backfill_duty_preferences", stdout=out)
    return out.getvalue()


def _assert_form_accepts_unchanged(pref, scheduled_roles):
    """The member's own preference form must accept the row as stored.

    Posting the stored values back through ``DutyPreferenceForm`` is the same
    validation ``views.blackout_manage`` applies; the form must neither reject
    the row nor rewrite any percentage.
    """
    data = {field: str(getattr(pref, field)) for field in PERCENT_FIELDS}
    data["max_assignments_per_month"] = str(pref.max_assignments_per_month)
    form = DutyPreferenceForm(data, member=pref.member, scheduled_roles=scheduled_roles)
    assert form.is_valid(), form.errors
    assert {f: form.cleaned_data[f] for f in PERCENT_FIELDS} == _percents(pref)
    pref.full_clean()


ROLE_MIXES = [
    # (member flags, expected non-zero percentages)
    pytest.param({"instructor": True}, {"instructor_percent": 100}, id="one-role"),
    pytest.param(
        {"glider_rating": "commercial"},
        {"commercial_pilot_percent": 100},
        id="commercial-only",
    ),
    pytest.param(
        {"instructor": True, "towpilot": True},
        {"instructor_percent": 50, "towpilot_percent": 50},
        id="two-roles",
    ),
    pytest.param(
        {"instructor": True, "duty_officer": True, "towpilot": True},
        {"instructor_percent": 33, "duty_officer_percent": 33, "towpilot_percent": 33},
        id="three-roles",
    ),
    pytest.param(
        {
            "instructor": True,
            "duty_officer": True,
            "assistant_duty_officer": True,
            "towpilot": True,
        },
        {
            "instructor_percent": 25,
            "duty_officer_percent": 25,
            "ado_percent": 25,
            "towpilot_percent": 25,
        },
        id="four-roles",
    ),
    pytest.param(
        {
            "instructor": True,
            "duty_officer": True,
            "assistant_duty_officer": True,
            "towpilot": True,
            "glider_rating": "commercial",
        },
        {
            "instructor_percent": 20,
            "duty_officer_percent": 20,
            "ado_percent": 20,
            "towpilot_percent": 20,
            "commercial_pilot_percent": 20,
        },
        id="five-roles",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("flags,expected", ROLE_MIXES)
def test_backfill_creates_row_the_form_accepts(flags, expected):
    _site_config()
    member = _member("mix", "Mick", "Mixed", **flags)

    _run_backfill()

    pref = DutyPreference.objects.get(member=member)
    assert _percents(pref) == {
        field: expected.get(field, 0) for field in PERCENT_FIELDS
    }
    _assert_form_accepts_unchanged(pref, ALL_ROLES)
    assert DutyPreference.objects.count() == 1


@pytest.mark.django_db
def test_backfill_without_site_configuration_treats_every_role_as_scheduled():
    member = _member("noconfig", "Nick", "Noconfig", instructor=True, towpilot=True)

    _run_backfill()

    pref = DutyPreference.objects.get(member=member)
    assert _percents(pref) == {
        "instructor_percent": 50,
        "duty_officer_percent": 0,
        "ado_percent": 0,
        "towpilot_percent": 50,
        "commercial_pilot_percent": 0,
    }
    _assert_form_accepts_unchanged(pref, None)


@pytest.mark.django_db
def test_backfill_ignores_held_roles_the_club_does_not_schedule():
    """An unscheduled role stays at zero and the rest is split over the others."""
    _site_config(schedule_tow_pilots=False, schedule_commercial_pilots=False)
    member = _member(
        "partly",
        "Pat",
        "Partly",
        instructor=True,
        duty_officer=True,
        towpilot=True,
        glider_rating="commercial",
    )
    sole = _member("sole", "Sam", "Sole", duty_officer=True, towpilot=True)

    _run_backfill()

    scheduled = {"instructor", "duty_officer", "assistant_duty_officer"}
    pref = DutyPreference.objects.get(member=member)
    assert _percents(pref) == {
        "instructor_percent": 50,
        "duty_officer_percent": 50,
        "ado_percent": 0,
        "towpilot_percent": 0,
        "commercial_pilot_percent": 0,
    }
    _assert_form_accepts_unchanged(pref, scheduled)
    # Tow pilot is not scheduled, so duty officer is this member's only role.
    sole_pref = DutyPreference.objects.get(member=sole)
    assert sole_pref.duty_officer_percent == 100
    assert sole_pref.towpilot_percent == 0
    _assert_form_accepts_unchanged(sole_pref, scheduled)


@pytest.mark.django_db
def test_backfill_uses_dynamic_role_definitions_when_enabled():
    """With dynamic roles on, only roles an active definition maps to count."""
    config = _site_config(enable_dynamic_duty_roles=True)
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="am_instructor",
        display_name="AM Instructor",
        legacy_role_key="instructor",
    )
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="ride_pilot",
        display_name="Ride Pilot",
        legacy_role_key="commercial_pilot",
    )
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="retired_tow",
        display_name="Retired Tow",
        legacy_role_key="towpilot",
        is_active=False,
    )
    DutyRoleDefinition.objects.create(
        site_configuration=config, key="greeter", display_name="Greeter"
    )
    member = _member(
        "dynamic",
        "Dana",
        "Dynamic",
        instructor=True,
        towpilot=True,
        duty_officer=True,
        glider_rating="commercial",
    )

    _run_backfill()

    pref = DutyPreference.objects.get(member=member)
    assert _percents(pref) == {
        "instructor_percent": 50,
        "duty_officer_percent": 0,
        "ado_percent": 0,
        "towpilot_percent": 0,
        "commercial_pilot_percent": 50,
    }
    _assert_form_accepts_unchanged(pref, {"instructor", "commercial_pilot"})


@pytest.mark.django_db
def test_backfill_skips_members_with_no_applicable_role_and_reports_them():
    """No applicable role means nothing to derive, so no row is invented."""
    _site_config(schedule_tow_pilots=False)
    _member("norole", "Nina", "Norole")
    _member("towonly", "Tom", "Towonly", towpilot=True)
    _member("inst", "Ivy", "Inst", instructor=True)
    inactive = _member("inactive", "Ian", "Inactive", instructor=True)
    Member.objects.filter(pk=inactive.pk).update(is_active=False)

    output = _run_backfill()

    assert list(DutyPreference.objects.values_list("member__username", flat=True)) == [
        "inst"
    ]
    assert "Backfilled 1 duty preference" in output
    assert "Skipped 2 active members with no scheduled duty role" in output


@pytest.mark.django_db
def test_backfill_never_changes_existing_rows_and_rerun_is_a_no_op():
    _site_config()
    existing = _member("existing", "Erin", "Existing", instructor=True, towpilot=True)
    # Deliberately unlike what the backfill would derive, including a zero rate
    # and an all-zero split.
    DutyPreference.objects.create(
        member=existing,
        instructor_percent=0,
        towpilot_percent=0,
        max_assignments_per_month=Decimal("0.00"),
        comment="hands off",
    )
    uneven = _member("uneven", "Una", "Uneven", instructor=True, duty_officer=True)
    DutyPreference.objects.create(
        member=uneven,
        instructor_percent=75,
        duty_officer_percent=25,
        max_assignments_per_month=Decimal("0.50"),
    )
    fresh = _member("fresh", "Fay", "Fresh", instructor=True, duty_officer=True)
    before = _snapshot()
    assert DutyPreference.objects.count() == 2

    first_output = _run_backfill()

    assert DutyPreference.objects.count() == 3
    assert "Backfilled 1 duty preference" in first_output
    after_first = _snapshot()
    assert [row for row in after_first["preferences"] if row[0] != "fresh"] == before[
        "preferences"
    ]
    fresh_pref = DutyPreference.objects.get(member=fresh)
    assert fresh_pref.instructor_percent == 50
    assert fresh_pref.duty_officer_percent == 50
    # _site_config() leaves the tenant default at 8.
    assert fresh_pref.max_assignments_per_month == Decimal("8.00")

    second_output = _run_backfill()

    assert "Backfilled 0 duty preference" in second_output
    assert DutyPreference.objects.count() == 3
    assert _snapshot() == after_first


@pytest.mark.django_db
def test_backfill_skips_and_counts_a_split_that_is_not_valid(monkeypatch):
    """A split the form would reject is warned about, counted and not stored."""
    from duty_roster.management.commands import backfill_duty_preferences

    _site_config()
    _member("badsplit", "Bix", "Badsplit", instructor=True, towpilot=True)
    _member("goodsplit", "Gia", "Goodsplit", instructor=True, towpilot=True)

    def split(member, scheduled_roles=None):
        percentages = even_split_role_percentages(member, scheduled_roles)
        if member.username == "badsplit":
            percentages["towpilot_percent"] = 10
        return percentages

    monkeypatch.setattr(backfill_duty_preferences, "even_split_role_percentages", split)

    output = _run_backfill()

    assert "Skipping Bix Badsplit" in output
    assert "role percentages total 60" in output
    assert "Skipped 1 members whose preference failed validation." in output
    assert "Backfilled 1 duty preference" in output
    # The member after the skipped one is still processed.
    assert list(DutyPreference.objects.values_list("member__username", flat=True)) == [
        "goodsplit"
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("tenant_default,expected_rate", TENANT_DEFAULT_CASES)
def test_backfill_created_row_gets_tenant_default_rate(tenant_default, expected_rate):
    _tenant_default(tenant_default)
    member = _member("rate", "Rae", "Rate", instructor=True, towpilot=True)

    _run_backfill()

    pref = DutyPreference.objects.get(member=member)
    assert pref.max_assignments_per_month == expected_rate
    pref.full_clean()


@pytest.mark.django_db
def test_backfill_keeps_members_unscheduled_when_tenant_default_is_zero():
    """A tenant default of 0 disables members without preferences; it must stay so."""
    _site_config(duty_default_max_assignments_per_month=0)
    member = _member("disabled", "Dina", "Disabled", instructor=True)
    window = {"start_date": date(2026, 6, 1), "end_date": date(2026, 6, 30)}

    def assigned_days():
        roster = generate_roster_legacy(roles=["instructor"], **window)
        assert len(roster) == 8
        return sum(1 for day in roster if day["slots"].get("instructor") == member.id)

    assert assigned_days() == 0

    _run_backfill()

    assert DutyPreference.objects.get(
        member=member
    ).max_assignments_per_month == Decimal("0.00")
    assert assigned_days() == 0


# ---------------------------------------------------------------------------
# The preference page shows and keeps a backfilled row
# ---------------------------------------------------------------------------

SELECT_RE = re.compile(
    r'<select name="(?P<name>\w+_percent)"[^>]*>(?P<body>.*?)</select>', re.DOTALL
)
SELECTED_OPTION_RE = re.compile(r'<option value="(\d+)"\s+selected')
OPTION_RE = re.compile(r'<option value="(\d+)"')
HIDDEN_PERCENT_RE = re.compile(
    r'<input type="hidden" name="(\w+_percent)" value="(\d+)">'
)
RATE_INPUT_RE = re.compile(
    r'name="max_assignments_per_month".*?value="([^"]*)"', re.DOTALL
)
PAGE_NAME_TO_FIELD = {
    "instructor_percent": "instructor_percent",
    "duty_officer_percent": "duty_officer_percent",
    "ado_percent": "ado_percent",
    "towpilot_percent": "towpilot_percent",
    "commercial_pilot_percent": "commercial_pilot_percent",
}


def _assert_page_round_trips_backfilled_row(client, member, expected):
    """Backfill, load ``blackout_manage`` as ``member`` and save it unedited.

    ``expected`` holds the member's non-zero percentages. The page has to
    select every stored value, and the save has to change nothing.
    """
    _run_backfill()
    pref = DutyPreference.objects.get(member=member)
    assert _percents(pref) == {
        field: expected.get(field, 0) for field in PERCENT_FIELDS
    }
    # The page stores an untouched empty comment as "", not NULL; give the row
    # that value up front so the comparison below is about everything else.
    pref.comment = ""
    pref.save()
    before = _snapshot()
    client.force_login(member)
    url = reverse("duty_roster:blackout_manage")

    response = client.get(url)

    assert response.status_code == 200
    html = response.content.decode()
    selects = {m["name"]: m["body"] for m in SELECT_RE.finditer(html)}
    # The page shows the role selects only to members with several roles.
    assert len(selects) == (len(expected) if len(expected) > 1 else 0)
    post_data = {}
    for name, body in selects.items():
        selected = SELECTED_OPTION_RE.findall(body)
        assert selected == [str(getattr(pref, PAGE_NAME_TO_FIELD[name]))], name
        options = [int(value) for value in OPTION_RE.findall(body)]
        assert options == sorted(options)
        post_data[name] = selected[0]
    if selects:
        assert set(selects) == {
            name for name, field in PAGE_NAME_TO_FIELD.items() if field in expected
        }

    # Post back exactly what the page holds, as a save with no edits does.
    post_data.update(dict(HIDDEN_PERCENT_RE.findall(html)))
    rate_input = RATE_INPUT_RE.search(html)
    assert rate_input is not None
    post_data["max_assignments_per_month"] = rate_input.group(1)
    post_data.update({"preferred_day": "", "comment": "", "suspended_reason": ""})

    response = client.post(url, data=post_data)

    assert response.status_code == 302
    assert _snapshot() == before


@pytest.mark.django_db
@pytest.mark.parametrize("flags,expected", ROLE_MIXES)
def test_preference_page_shows_and_round_trips_backfilled_row(client, flags, expected):
    """The page selects every stored value, and saving it back changes nothing."""
    _site_config()
    member = _member("pageuser", "Page", "User", **flags)

    _assert_page_round_trips_backfilled_row(client, member, expected)


@pytest.mark.django_db
def test_preference_page_round_trips_backfilled_row_with_unscheduled_roles(client):
    """Held roles the club does not schedule stay at zero through a page save."""
    _site_config(schedule_tow_pilots=False, schedule_commercial_pilots=False)
    member = _member(
        "flagsuser",
        "Flag",
        "User",
        instructor=True,
        duty_officer=True,
        towpilot=True,
        glider_rating="commercial",
    )

    _assert_page_round_trips_backfilled_row(
        client, member, {"instructor_percent": 50, "duty_officer_percent": 50}
    )


@pytest.mark.django_db
def test_preference_page_round_trips_backfilled_row_with_dynamic_roles(client):
    """With dynamic roles on, the page and the backfill agree on the roles."""
    config = _site_config(enable_dynamic_duty_roles=True)
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="am_instructor",
        display_name="AM Instructor",
        legacy_role_key="instructor",
    )
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="ride_pilot",
        display_name="Ride Pilot",
        legacy_role_key="commercial_pilot",
    )
    member = _member(
        "dynuser",
        "Dyn",
        "User",
        instructor=True,
        towpilot=True,
        duty_officer=True,
        glider_rating="commercial",
    )

    _assert_page_round_trips_backfilled_row(
        client, member, {"instructor_percent": 50, "commercial_pilot_percent": 50}
    )


def test_preference_form_without_member_zeroes_every_percentage():
    """No member means no accepted role, so no posted percentage is kept."""
    form = DutyPreferenceForm(
        {**{field: "20" for field in PERCENT_FIELDS}, "max_assignments_per_month": "4"}
    )

    assert form.is_valid(), form.errors
    assert {field: form.cleaned_data[field] for field in PERCENT_FIELDS} == {
        field: 0 for field in PERCENT_FIELDS
    }


# ---------------------------------------------------------------------------
# The shared policy
# ---------------------------------------------------------------------------


def _unsaved_member(role_attrs):
    flags: dict[str, object] = {
        attr: True for attr in role_attrs if attr != "commercial_pilot"
    }
    if "commercial_pilot" in role_attrs:
        flags["glider_rating"] = "commercial"
    return Member(username="unsaved", **flags)


def test_even_split_is_valid_for_every_number_of_roles():
    """Zero to five roles: all zero, 100, 50s, 33s (99), 25s, 20s."""
    role_attrs = [role_attr for role_attr, _field in DUTY_ROLE_FIELDS]
    expected_share = {0: 0, 1: 100, 2: 50, 3: 33, 4: 25, 5: 20}

    for count, share in expected_share.items():
        held = role_attrs[:count]
        split = even_split_role_percentages(_unsaved_member(held))

        assert set(split) == set(PERCENT_FIELDS)
        assert split == {
            field: (share if role_attr in held else 0)
            for role_attr, field in DUTY_ROLE_FIELDS
        }
        assert percent_total_is_valid(sum(split.values()))
        assert sum(split.values()) == {0: 0, 3: 99}.get(count, 100)


def test_even_split_leaves_unscheduled_and_unheld_roles_at_zero():
    member = _unsaved_member(["instructor", "towpilot", "commercial_pilot"])

    split = even_split_role_percentages(member, {"instructor", "duty_officer"})

    assert split == {
        "instructor_percent": 100,
        "duty_officer_percent": 0,
        "ado_percent": 0,
        "towpilot_percent": 0,
        "commercial_pilot_percent": 0,
    }
    assert even_split_role_percentages(member, set()) == dict.fromkeys(
        PERCENT_FIELDS, 0
    )
    assert even_split_role_percentages(None) == dict.fromkeys(PERCENT_FIELDS, 0)


@pytest.mark.parametrize(
    "total,valid",
    [
        (0, True),
        (1, False),
        (50, False),
        (98, False),
        (99, True),
        (100, True),
        (101, False),
    ],
)
def test_percent_total_rule(total, valid):
    assert percent_total_is_valid(total) is valid


@pytest.mark.django_db
def test_scheduled_preference_roles_sources():
    """No config: every role. Flags otherwise, unless dynamic definitions exist."""
    assert scheduled_preference_roles(None) == ALL_ROLES

    config = _site_config(
        schedule_tow_pilots=False,
        schedule_commercial_pilots=False,
        enable_dynamic_duty_roles=True,
    )
    flag_roles = {"instructor", "duty_officer", "assistant_duty_officer"}
    # Dynamic mode with no active definition falls back to the flags.
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="old_tow",
        display_name="Old Tow",
        legacy_role_key="towpilot",
        is_active=False,
    )
    assert scheduled_preference_roles(config) == flag_roles

    # An active definition with no legacy mapping switches the flags off and
    # leaves no role with a percentage.
    DutyRoleDefinition.objects.create(
        site_configuration=config, key="greeter", display_name="Greeter"
    )
    assert scheduled_preference_roles(config) == set()

    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="pm_tow",
        display_name="PM Tow",
        legacy_role_key="towpilot",
    )
    DutyRoleDefinition.objects.create(
        site_configuration=config,
        key="surge",
        display_name="Surge Tow",
        legacy_role_key="surge_towpilot",
    )
    assert scheduled_preference_roles(config) == {"towpilot"}
