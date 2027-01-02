"""Closing a finished year: the posted entry, re-closing, reversing, and the page."""

from datetime import date
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse

from billing.ledger_services import (
    BankBalance,
    Line,
    account_balance,
    close_year,
    go_live,
    next_year_close,
    post_expense,
    post_income,
    post_journal_entry,
    reverse_journal_entry,
    verify_books,
)
from billing.models import Account, BillingPeriod, JournalEntry
from members.models import Member
from siteconfig.models import BillingPeriodClosePolicy
from siteconfig.timezone_utils import get_club_today


@pytest.fixture
def treasurer(db, seeded_treasurer_group):
    member = Member.objects.create_user(
        username="close-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    member.groups.add(seeded_treasurer_group)
    return member


@pytest.fixture
def last_year():
    return get_club_today().year - 1


def account(code):
    return Account.objects.get(code=code)


def spend(treasurer, day, amount, code="500"):
    return post_expense(
        actor=treasurer,
        date=day,
        paid_from=account("110"),
        expense_account=account(code),
        amount=amount,
        memo="Sample expense",
    )


@pytest.fixture
def activity(treasurer, books_started, last_year):
    """Books opened with $1,000; $1,140 dues and $840 rent last year, $70 rent now."""
    post_income(
        actor=treasurer,
        date=date(last_year, 3, 1),
        deposit_to=account("110"),
        income_account=account("400"),
        amount="1140",
        memo="Dues",
    )
    spend(treasurer, date(last_year, 12, 31), "840")
    spend(treasurer, get_club_today(), "70")


def close_december(year):
    BillingPeriod.objects.update_or_create(
        year=year, month=12, defaults={"is_closed": True}
    )


def test_close_year_zeroes_accounts_after_december_is_closed(
    treasurer, activity, last_year
):
    rent = account("500")
    rent.is_active = False
    rent.save()
    close_december(last_year)

    entry = close_year(actor=treasurer, year=last_year)

    assert entry.date == date(last_year, 12, 31)
    assert entry.source == JournalEntry.Source.CLOSING
    assert account_balance(account("400")) == 0
    assert account_balance(rent, as_of=entry.date) == 0
    assert account_balance(rent) == 70
    assert account_balance(account("300")) == 1300
    assert account_balance(account("110")) == 1230
    assert verify_books() == []
    assert next_year_close() is None
    with pytest.raises(ValidationError, match="nothing left to close"):
        close_year(actor=treasurer, year=last_year)
    # Only the closing entry gets past the closed month.
    with pytest.raises(ValidationError, match="billing period is closed"):
        spend(treasurer, date(last_year, 12, 31), "5", code="530")


def test_closing_again_posts_only_the_difference(treasurer, activity, last_year):
    first = close_year(actor=treasurer, year=last_year)
    spend(treasurer, date(last_year, 12, 28), "120", code="540")

    pending = next_year_close()
    assert pending.previous == first
    assert pending.surplus == -120
    second = close_year(actor=treasurer, year=last_year)
    assert [
        (line.account.code, line.debit, line.credit)
        for line in second.lines.order_by("id")
    ] == [("540", 0, 120), ("300", 120, 0)]
    assert account_balance(account("300")) == 1180
    assert next_year_close() is None


def test_late_correction_that_keeps_the_surplus_still_closes(
    treasurer, activity, last_year
):
    close_year(actor=treasurer, year=last_year)
    post_journal_entry(
        actor=treasurer,
        date=date(last_year, 12, 28),
        memo="Utilities recorded as rent",
        lines=[
            Line(account=account("540"), debit=Decimal("120")),
            Line(account=account("500"), credit=Decimal("120")),
        ],
    )
    entry = close_year(actor=treasurer, year=last_year)
    assert {line.account.code for line in entry.lines.all()} == {"500", "540"}
    assert account_balance(account("500"), as_of=entry.date) == 0
    assert account_balance(account("540")) == 0
    assert account_balance(account("300")) == 1300
    assert next_year_close() is None


def test_reversing_a_close_keeps_its_date(treasurer, activity, last_year):
    close_december(last_year)
    entry = close_year(actor=treasurer, year=last_year)
    reversal = reverse_journal_entry(
        entry=entry, actor=treasurer, date=get_club_today(), reason="Too early"
    )
    assert reversal.date == entry.date
    assert account_balance(account("500")) == 910
    pending = next_year_close()
    assert pending.previous is None
    assert pending.surplus == 300


def test_years_close_oldest_first(treasurer, enable_club_accounting, last_year):
    go_live(
        actor=treasurer,
        start_date=date(last_year - 1, 1, 1),
        rows=[BankBalance(account=account("110"), name="Checking", amount="1000")],
    )
    spend(treasurer, date(last_year - 1, 6, 1), "50")
    spend(treasurer, date(last_year, 6, 1), "60")
    with pytest.raises(ValidationError, match=f"Close {last_year - 1} first"):
        close_year(actor=treasurer, year=last_year)
    with pytest.raises(ValidationError, match="hasn't ended"):
        close_year(actor=treasurer, year=last_year + 1)

    for year, loss in ((last_year - 1, 50), (last_year, 60)):
        entry = close_year(actor=treasurer, year=year)
        fund_line = entry.lines.get(account=account("300"))
        assert fund_line.debit == loss
        assert fund_line.memo == f"{year} deficit"

    # A late entry stays in its own year's result, even after a newer close.
    spend(treasurer, date(last_year - 1, 7, 1), "5")
    assert next_year_close().year == last_year - 1


def test_close_year_page_previews_then_posts(client, treasurer, activity, last_year):
    url = reverse("billing:close_year")
    close_december(last_year)
    client.force_login(treasurer)
    response = client.get(url)
    assert response.context["total"] == 1140
    assert response.context["fund_before"] == 1000
    assert response.context["fund_after"] == 1300
    assert date(last_year, 11, 1) in response.context["open_periods"]
    assert date(last_year, 12, 1) not in response.context["open_periods"]
    assert not JournalEntry.objects.filter(source="closing").exists()

    response = client.post(url, {"year": last_year})
    assert "December's billing period" not in str(
        next(iter(get_messages(response.wsgi_request)))
    )
    entry = JournalEntry.objects.get(source="closing")
    detail = reverse("billing:journal_detail", args=[entry.pk])
    assert response.url == detail
    assert "Every finished year is closed" in client.get(url).content.decode()

    # Submitting again, or sending junk, posts nothing more.
    client.post(url, {"year": last_year})
    client.post(url, {"year": "junk"})
    assert JournalEntry.objects.filter(source="closing").count() == 1

    assert client.get(detail).context["can_reverse"]
    client.post(
        reverse("billing:journal_reverse", args=[entry.pk]),
        {"date": entry.date.isoformat(), "reason": "Too early"},
    )
    assert account_balance(account("300")) == Decimal("1000")


def submit_period(client, year, month=12, **extra):
    data = {"year": year, "month": month, "reason": "All entered", **extra}
    return client.post(reverse("billing:period_close"), data)


def is_closed(year, month=12):
    return BillingPeriod.objects.filter(year=year, month=month, is_closed=True).exists()


def test_closing_december_first_asks_for_confirmation(
    client, treasurer, activity, last_year
):
    client.force_login(treasurer)
    response = submit_period(client, last_year)
    assert f"{last_year} hasn't been closed yet." in response.content.decode()
    assert response.context["period_form"]["reason"] == "All entered"
    assert not is_closed(last_year)

    response = submit_period(client, last_year, confirm_unclosed_year="1")
    assert response.status_code == 302
    assert is_closed(last_year)
    assert close_year(actor=treasurer, year=last_year)


def test_closing_december_before_the_year_ends_asks_too(
    client, treasurer, activity, last_year
):
    client.force_login(treasurer)
    response = submit_period(client, last_year + 1)
    page = response.content.decode()
    assert f"{last_year + 1} isn't over yet." in page
    assert "Go to Close the Year" not in page
    assert not is_closed(last_year + 1)

    submit_period(client, last_year + 1, confirm_unclosed_year="1")
    assert is_closed(last_year + 1)


def test_december_closes_without_asking_once_year_is_closed(
    client, treasurer, activity, last_year
):
    client.force_login(treasurer)
    response = client.post(reverse("billing:close_year"), {"year": last_year})
    assert "close December's billing period" in str(
        next(iter(get_messages(response.wsgi_request)))
    )

    # A late bill brings the question back until the year is closed again.
    spend(treasurer, date(last_year, 12, 28), "120", code="540")
    assert submit_period(client, last_year).context["closed_before"]
    close_year(actor=treasurer, year=last_year)
    assert submit_period(client, last_year).status_code == 302
    assert is_closed(last_year)


def test_other_closes_do_not_ask(
    client, treasurer, activity, last_year, enable_club_accounting
):
    client.force_login(treasurer)
    assert submit_period(client, last_year, month=11).status_code == 302
    assert is_closed(last_year, month=11)

    config = enable_club_accounting
    config.club_accounting_enabled = False
    config.save(update_fields=["club_accounting_enabled"])
    assert submit_period(client, last_year).status_code == 302
    assert is_closed(last_year)


def test_december_past_its_automatic_cutoff_does_not_ask(
    client, treasurer, activity, last_year, enable_club_accounting
):
    """Entries are already refused then, so the warning would be wrong."""
    config = enable_club_accounting
    config.billing_period_close_policy = BillingPeriodClosePolicy.DAYS_BEFORE_MONTH_END
    config.billing_period_close_month_offset = 0
    config.billing_period_close_days_before_month_end = 0
    config.save()
    client.force_login(treasurer)
    assert submit_period(client, last_year).status_code == 302
    assert is_closed(last_year)
