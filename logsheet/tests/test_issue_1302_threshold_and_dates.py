"""Regression tests for issue #1302.

Three corrections in ``logsheet.models``: the ``TowplaneChargeScheme.is_active``
help text, the shared maintenance warning threshold used when a logsheet is
finalized, and the club-local fallback for ``MaintenanceIssue.report_date``.
"""

from datetime import date, datetime, time
from datetime import timezone as dt_timezone
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model

import logsheet.models as logsheet_models
from logsheet.models import (
    MAINTENANCE_WARNING_HOURS,
    Airfield,
    Flight,
    Glider,
    Logsheet,
    MaintenanceIssue,
    Towplane,
    TowplaneChargeScheme,
    TowplaneCloseout,
)
from siteconfig.models import SiteConfiguration

User = get_user_model()

DUE = Decimal("100.0")


@pytest.fixture
def member(db):
    return User.objects.create_user(
        username="issue-1302-member",
        is_active=True,
        membership_status="Full Member",
    )


@pytest.fixture
def logsheet(member):
    airfield = Airfield.objects.create(identifier="KFRR", name="Front Royal")
    return Logsheet.objects.create(
        log_date=date(2026, 6, 6), airfield=airfield, created_by=member
    )


def _site_config(**extra):
    SiteConfiguration.objects.all().delete()
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        **extra,
    )


def _towplane(**extra):
    return Towplane.objects.create(
        name="Pawnee", n_number="N1302T", make="Piper", model="PA-25", **extra
    )


def _finalize(logsheet):
    logsheet.finalized = True
    logsheet.save()


# ---------------------------------------------------------------------------
# 1. TowplaneChargeScheme.is_active help text and unchanged pricing
# ---------------------------------------------------------------------------


def test_is_active_help_text_does_not_promise_a_fallback_rate():
    help_text = TowplaneChargeScheme._meta.get_field("is_active").help_text

    assert "TowRate" not in help_text
    assert "falls back" not in help_text
    assert "no fallback rate" in help_text
    assert "no tow price" in help_text


@pytest.mark.parametrize(
    "scheme_active,flight_flags,waive_on_retrieve,expected",
    [
        pytest.param(True, {}, False, Decimal("25.00"), id="active"),
        pytest.param(False, {}, False, None, id="inactive-has-no-price"),
        pytest.param(
            False, {"free_tow": True}, False, Decimal("0.00"), id="inactive-free-tow"
        ),
        pytest.param(
            False,
            {"is_retrieve": True},
            True,
            Decimal("0.00"),
            id="inactive-waived-retrieve",
        ),
        pytest.param(
            False,
            {"is_retrieve": True},
            False,
            None,
            id="inactive-retrieve-not-waived",
        ),
    ],
)
def test_tow_cost_for_active_inactive_free_and_waived_tows(
    member, logsheet, scheme_active, flight_flags, waive_on_retrieve, expected
):
    _site_config(waive_tow_fee_on_retrieve=waive_on_retrieve)
    towplane = _towplane()
    TowplaneChargeScheme.objects.create(
        towplane=towplane,
        name="Flat hookup",
        hookup_fee=Decimal("25.00"),
        is_active=scheme_active,
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        towplane=towplane,
        release_altitude=2000,
        **flight_flags,
    )

    cost = flight.tow_cost_calculated

    # None (no price) and Decimal("0.00") (free) are different outcomes.
    if expected is None:
        assert cost is None
    else:
        assert cost == expected


# ---------------------------------------------------------------------------
# 2. Maintenance warning threshold at finalization
# ---------------------------------------------------------------------------


def _glider_100hr(member, logsheet, remaining, requires=True):
    """A glider with ``remaining`` hours to its 100-hour, flown on the logsheet.

    The flight has no landing time, so it adds no flight time of its own.
    """
    glider = Glider.objects.create(
        n_number="N1302G",
        club_owned=True,
        is_active=True,
        requires_100hr_inspection=requires,
        next_100hr_due=DUE,
        initial_hours=DUE - remaining,
    )
    Flight.objects.create(
        logsheet=logsheet, pilot=member, glider=glider, launch_time=time(10, 0)
    )
    return {"glider": glider}


def _towplane_100hr(member, logsheet, remaining, requires=True):
    towplane = _towplane(requires_100hr_inspection=requires, next_100hr_due=DUE)
    TowplaneCloseout.objects.create(
        logsheet=logsheet, towplane=towplane, end_tach=DUE - remaining
    )
    return {"towplane": towplane}


def _towplane_oil(member, logsheet, remaining, requires=True):
    towplane = _towplane(next_oil_change_due=DUE)
    TowplaneCloseout.objects.create(
        logsheet=logsheet, towplane=towplane, end_tach=DUE - remaining
    )
    return {"towplane": towplane}


INSPECTIONS = [
    pytest.param(_glider_100hr, id="glider-100hr"),
    pytest.param(_towplane_100hr, id="towplane-100hr"),
    pytest.param(_towplane_oil, id="towplane-oil-change"),
]


def test_warning_threshold_is_still_ten_hours():
    assert MAINTENANCE_WARNING_HOURS == 10


@pytest.mark.parametrize("build", INSPECTIONS)
@pytest.mark.parametrize(
    "remaining,expected_grounded",
    [
        pytest.param(Decimal("10.1"), None, id="above-threshold"),
        pytest.param(Decimal("10.0"), False, id="exact-threshold"),
        pytest.param(Decimal("5.0"), False, id="within-threshold"),
        pytest.param(Decimal("0.0"), True, id="due"),
        pytest.param(Decimal("-1.0"), True, id="overdue"),
    ],
)
def test_finalizing_warns_inside_the_threshold_and_grounds_when_due(
    member, logsheet, build, remaining, expected_grounded
):
    aircraft = build(member, logsheet, remaining)

    _finalize(logsheet)

    issues = list(MaintenanceIssue.objects.filter(**aircraft))
    if expected_grounded is None:
        assert issues == []
    else:
        assert len(issues) == 1
        assert issues[0].grounded is expected_grounded
        assert issues[0].resolved is False
        assert issues[0].logsheet == logsheet


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_glider_100hr, id="glider"),
        pytest.param(_towplane_100hr, id="towplane"),
    ],
)
@pytest.mark.parametrize("remaining", [Decimal("5.0"), Decimal("-1.0")])
def test_aircraft_not_requiring_100hr_inspection_get_no_issue(
    member, logsheet, build, remaining
):
    aircraft = build(member, logsheet, remaining, requires=False)

    _finalize(logsheet)

    assert not MaintenanceIssue.objects.filter(**aircraft).exists()


@pytest.mark.parametrize("build", INSPECTIONS)
@pytest.mark.parametrize(
    "threshold,remaining,expect_warning",
    [
        # Outside the real 10-hour threshold, inside a raised one.
        pytest.param(20, Decimal("15.0"), True, id="raised-threshold"),
        # Inside the real 10-hour threshold, outside a lowered one.
        pytest.param(5, Decimal("8.0"), False, id="lowered-threshold"),
    ],
)
def test_every_inspection_warning_follows_the_shared_threshold(
    monkeypatch, member, logsheet, build, threshold, remaining, expect_warning
):
    monkeypatch.setattr(logsheet_models, "MAINTENANCE_WARNING_HOURS", threshold)
    aircraft = build(member, logsheet, remaining)

    _finalize(logsheet)

    issues = list(MaintenanceIssue.objects.filter(**aircraft))
    if expect_warning:
        assert len(issues) == 1
        assert issues[0].grounded is False
    else:
        assert issues == []


# ---------------------------------------------------------------------------
# 3. MaintenanceIssue.report_date fallback
# ---------------------------------------------------------------------------


def _freeze(monkeypatch, moment):
    monkeypatch.setattr("django.utils.timezone.now", lambda: moment)


def _report_issue(**extra):
    glider = Glider.objects.create(n_number="N1302D", club_owned=True, is_active=True)
    return MaintenanceIssue.objects.create(
        glider=glider, description="Canopy latch is stiff", **extra
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "club_timezone,utc_now,expected",
    [
        # 20:30 on the 25th in New York is already the 26th in UTC.
        pytest.param(
            "America/New_York",
            datetime(2026, 12, 26, 1, 30, tzinfo=dt_timezone.utc),
            date(2026, 12, 25),
            id="behind-utc",
        ),
        # 01:00 on the 26th in Auckland is still the 25th in UTC.
        pytest.param(
            "Pacific/Auckland",
            datetime(2026, 12, 25, 12, 0, tzinfo=dt_timezone.utc),
            date(2026, 12, 26),
            id="ahead-of-utc",
        ),
        pytest.param(
            "UTC",
            datetime(2026, 12, 26, 1, 30, tzinfo=dt_timezone.utc),
            date(2026, 12, 26),
            id="utc-club",
        ),
    ],
)
def test_report_date_defaults_to_the_club_local_date(
    monkeypatch, club_timezone, utc_now, expected
):
    _site_config(club_timezone=club_timezone)
    _freeze(monkeypatch, utc_now)

    issue = _report_issue()

    assert MaintenanceIssue.objects.get(pk=issue.pk).report_date == expected


@pytest.mark.django_db
def test_report_date_falls_back_to_utc_without_a_site_configuration(monkeypatch):
    SiteConfiguration.objects.all().delete()
    _freeze(monkeypatch, datetime(2026, 12, 26, 1, 30, tzinfo=dt_timezone.utc))

    issue = _report_issue()

    assert MaintenanceIssue.objects.get(pk=issue.pk).report_date == date(2026, 12, 26)


def test_linked_logsheet_date_overrides_clock_and_supplied_date(monkeypatch, logsheet):
    _site_config(club_timezone="America/New_York")
    _freeze(monkeypatch, datetime(2026, 12, 26, 1, 30, tzinfo=dt_timezone.utc))

    defaulted = _report_issue(logsheet=logsheet)
    supplied = MaintenanceIssue.objects.create(
        glider=defaulted.glider,
        logsheet=logsheet,
        report_date=date(2026, 1, 1),
        description="Tyre is worn",
    )

    assert defaulted.report_date == logsheet.log_date
    assert supplied.report_date == logsheet.log_date


@pytest.mark.django_db
def test_supplied_date_without_logsheet_survives_a_later_save(monkeypatch):
    _site_config(club_timezone="America/New_York")
    _freeze(monkeypatch, datetime(2026, 12, 26, 1, 30, tzinfo=dt_timezone.utc))
    issue = _report_issue(report_date=date(2026, 3, 14))
    assert issue.report_date == date(2026, 3, 14)

    _freeze(monkeypatch, datetime(2027, 2, 1, 12, 0, tzinfo=dt_timezone.utc))
    issue = MaintenanceIssue.objects.get(pk=issue.pk)
    issue.resolved = True
    issue.save()

    assert MaintenanceIssue.objects.get(pk=issue.pk).report_date == date(2026, 3, 14)
