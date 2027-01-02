from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError

from billing.models import BillingPeriod, BillingPeriodEvent
from billing.periods import (
    automatic_close_at,
    close_due_periods,
    close_period,
    is_period_closed,
    reopen_period,
)
from members.models import Member
from siteconfig.models import BillingPeriodClosePolicy


@pytest.fixture
def treasurer(db, seeded_treasurer_group):
    member = Member.objects.create_user(
        username="period-treasurer",
        treasurer=True,
        membership_status="Full Member",
    )
    member.groups.add(seeded_treasurer_group)
    return member


def test_manual_policy_does_not_automatically_close_period(enable_billing_app):
    enable_billing_app.billing_period_close_policy = BillingPeriodClosePolicy.MANUAL
    enable_billing_app.save(update_fields=["billing_period_close_policy"])

    assert not is_period_closed(
        date(2026, 7, 1), now=datetime(2026, 8, 4, tzinfo=ZoneInfo("UTC"))
    )


def test_nth_weekday_policy_closes_at_1159_pm_club_time(enable_billing_app):
    enable_billing_app.club_timezone = "UTC"
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.NTH_WEEKDAY
    )
    enable_billing_app.save(
        update_fields=["club_timezone", "billing_period_close_policy"]
    )
    close_at = automatic_close_at(2026, 7)
    assert close_at is not None
    assert close_at == datetime(2026, 8, 3, 23, 59, tzinfo=ZoneInfo("UTC"))
    assert not is_period_closed(date(2026, 7, 1), now=close_at.replace(minute=58))
    assert is_period_closed(date(2026, 7, 1), now=close_at)


def test_days_before_month_end_policy_closes_at_1159_pm_club_time(enable_billing_app):
    enable_billing_app.club_timezone = "UTC"
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.DAYS_BEFORE_MONTH_END
    )
    enable_billing_app.billing_period_close_month_offset = 0
    enable_billing_app.save(
        update_fields=[
            "club_timezone",
            "billing_period_close_policy",
            "billing_period_close_month_offset",
        ]
    )
    close_at = automatic_close_at(2026, 7)
    assert close_at is not None
    assert close_at == datetime(2026, 7, 31, 23, 59, tzinfo=ZoneInfo("UTC"))
    assert not is_period_closed(date(2026, 7, 1), now=close_at.replace(minute=58))
    assert is_period_closed(date(2026, 7, 1), now=close_at)


def test_nth_weekday_policy_supports_any_weekday_and_month(enable_billing_app):
    enable_billing_app.club_timezone = "UTC"
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.NTH_WEEKDAY
    )
    enable_billing_app.billing_period_close_week_number = 2
    enable_billing_app.billing_period_close_weekday = 2
    enable_billing_app.save(
        update_fields=[
            "club_timezone",
            "billing_period_close_policy",
            "billing_period_close_week_number",
            "billing_period_close_weekday",
        ]
    )
    close_at = automatic_close_at(2026, 7)
    assert close_at is not None
    assert close_at == datetime(2026, 8, 12, 23, 59, tzinfo=ZoneInfo("UTC"))
    assert not is_period_closed(date(2026, 7, 1), now=close_at.replace(minute=58))
    assert is_period_closed(date(2026, 7, 1), now=close_at)


def test_treasurer_can_close_and_reopen_a_period(treasurer):
    period = close_period(
        year=2026, month=7, actor=treasurer, reason="Month reconciled"
    )

    assert period.is_closed
    assert (
        BillingPeriodEvent.objects.get(period=period).action
        == BillingPeriodEvent.Action.CLOSED
    )

    period = reopen_period(period=period, actor=treasurer, reason="Late correction")

    assert not period.is_closed
    assert list(
        BillingPeriodEvent.objects.filter(period=period).values_list(
            "action", flat=True
        )
    ) == [
        BillingPeriodEvent.Action.REOPENED,
        BillingPeriodEvent.Action.CLOSED,
    ]


def test_reopened_period_stays_open_until_closed_by_hand(enable_billing_app, treasurer):
    """The automatic close leaves a reopened period alone, also after its time."""
    from logsheet.models import Airfield, Logsheet

    enable_billing_app.club_timezone = "UTC"
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.NTH_WEEKDAY
    )
    enable_billing_app.save(
        update_fields=["club_timezone", "billing_period_close_policy"]
    )
    airfield = Airfield.objects.create(identifier="KFRR", name="Front Royal")
    Logsheet.objects.create(
        log_date=date(2026, 7, 4), airfield=airfield, created_by=treasurer
    )
    close_at = automatic_close_at(2026, 7)
    assert close_at is not None
    later = close_at + timedelta(days=7)

    period = close_period(year=2026, month=7, actor=treasurer, reason="Month end")
    reopen_period(period=period, actor=treasurer, reason="Late correction")

    assert not is_period_closed(date(2026, 7, 1), now=later)
    assert close_due_periods(now=later) == []
    period.refresh_from_db()
    assert not period.is_closed

    close_period(year=2026, month=7, actor=treasurer, reason="Correction made")
    assert is_period_closed(date(2026, 7, 1), now=later)


def test_month_past_its_cutoff_shows_closed_and_can_be_reopened(
    client, enable_billing_app, treasurer
):
    """Its row may not be marked closed yet, but entries are already refused."""
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.NTH_WEEKDAY
    )
    enable_billing_app.save(update_fields=["billing_period_close_policy"])
    period = BillingPeriod.objects.create(year=2026, month=7)
    client.force_login(treasurer)
    reopen_url = f"/billing/periods/{period.pk}/reopen/"

    page = client.get("/billing/periods/").content.decode()
    assert ">Closed<" in page
    assert reopen_url in page

    client.post(reopen_url, {"reason": "Late bill"})
    assert not is_period_closed(date(2026, 7, 1))
    assert ">Open<" in client.get("/billing/periods/").content.decode()


def test_period_page_tells_the_treasurer_a_reopened_period_stays_open(
    client, enable_billing_app, treasurer
):
    client.force_login(treasurer)

    response = client.get("/billing/periods/")

    assert response.status_code == 200
    assert "A period you have reopened is not closed automatically again" in (
        response.content.decode()
    )


def test_period_actions_require_a_treasurer(treasurer):
    member = Member.objects.create_user(username="period-member")
    with pytest.raises(ValidationError, match="Billing management permission"):
        close_period(year=2026, month=7, actor=member, reason="Not authorized")

    period = close_period(
        year=2026, month=7, actor=treasurer, reason="Month reconciled"
    )
    with pytest.raises(ValidationError, match="Billing management permission"):
        reopen_period(period=period, actor=member, reason="Not authorized")


def test_treasurer_period_views_require_reason(client, treasurer):
    client.force_login(treasurer)
    response = client.post(
        "/billing/periods/close/", {"year": 2026, "month": 7, "reason": ""}
    )

    assert response.status_code == 302
    assert not BillingPeriod.objects.exists()
