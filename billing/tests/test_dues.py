from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from billing.dues import charge_dues, dues_rows, members_without_amount, recent_months
from billing.models import Account, JournalEntry, LedgerEntry
from billing.periods import close_period
from billing.services import post_manual_charge, reverse_entry
from members.models import Member
from siteconfig.models import BillingPeriodClosePolicy, MembershipStatus
from siteconfig.timezone_utils import get_club_today

pytestmark = pytest.mark.django_db


@pytest.fixture
def month():
    return get_club_today().replace(day=1)


@pytest.fixture(autouse=True)
def statuses(db):
    """Full pays 55, owners half and service nothing; the rest are undecided."""
    for name, dues in (
        ("Full Member", "55.00"),
        ("Owner Member", "27.50"),
        ("Service Member", "0"),
        ("Student Member", None),
        ("Inactive", None),
    ):
        MembershipStatus.objects.update_or_create(
            name=name,
            defaults={"monthly_dues": dues, "is_active": name != "Inactive"},
        )


def make_member(username, status="Full Member", **extra):
    return Member.objects.create_user(
        username=username, last_name=username, membership_status=status, **extra
    )


@pytest.fixture
def treasurer(seeded_treasurer_group):
    member = make_member("dues-treasurer", "Service Member", treasurer=True)
    member.groups.add(seeded_treasurer_group)
    return member


@pytest.fixture
def full(db):
    return make_member("full")


@pytest.fixture
def owner(db):
    return make_member("owner", "Owner Member")


def row_for(member, month, account=None):
    return next(row for row in dues_rows(month, account) if row.member == member)


def review(month, *members, account=None):
    """What the page submits when these members are ticked."""
    return {m.pk: row_for(m, month, account).snapshot for m in members}


def charge_by_hand(member, actor, on, **extra):
    return post_manual_charge(
        member=member,
        actor=actor,
        amount="55.00",
        effective_date=on,
        description="Club dues",
        reason="By hand",
        **extra,
    )


def dues_entries():
    return LedgerEntry.objects.filter(source_key__startswith="dues:")


def test_rows_use_the_amount_on_each_status(full, owner, treasurer, month):
    make_member("gone", "Inactive")
    student = make_member("student", "Student Member")

    assert {row.member: row.amount for row in dues_rows(month)} == {
        full: Decimal("55.00"),
        owner: Decimal("27.50"),
    }
    # Zero dues and inactive statuses are settled; only a blank needs attention.
    assert list(members_without_amount()) == [student]


def test_charges_post_on_the_first_and_never_twice(full, owner, treasurer, month):
    reviewed = review(month, full, owner)
    charge_dues(actor=treasurer, month=month, reviewed=reviewed)

    assert set(
        dues_entries().values_list("ledger__member", "amount", "effective_date")
    ) == {(full.pk, Decimal("55.00"), month), (owner.pk, Decimal("27.50"), month)}
    with pytest.raises(ValidationError, match="already charged"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert dues_entries().count() == 2


def test_a_changed_amount_stops_the_whole_batch(full, owner, treasurer, month):
    reviewed = review(month, full, owner)
    MembershipStatus.objects.filter(name="Owner Member").update(monthly_dues="30.00")
    with pytest.raises(ValidationError, match="changed since"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert not dues_entries().exists()


def test_reversed_dues_can_be_charged_again_but_are_not_suggested(
    full, treasurer, month
):
    for _ in range(2):
        (entry,) = charge_dues(
            actor=treasurer, month=month, reviewed=review(month, full)
        )
        reverse_entry(
            entry=entry,
            actor=treasurer,
            effective_date=get_club_today(),
            reason="Waived",
        )
        row = row_for(full, month)
        assert row.charged is None
        assert not row.suggested

    charge_dues(actor=treasurer, month=month, reviewed=review(month, full))
    assert row_for(full, month).charged
    assert full.billing_ledger.balance == Decimal("55.00")


def test_late_joiners_and_inactive_accounts_are_not_suggested(month):
    late = make_member("late", joined_club=month + timedelta(days=1))
    on_time = make_member("on-time", joined_club=month)
    # An approved applicant who hasn't finished onboarding looks like this.
    onboarding = make_member("onboarding")
    Member.objects.filter(pk=onboarding.pk).update(is_active=False)

    assert not row_for(late, month).suggested
    assert not row_for(onboarding, month).suggested
    assert row_for(on_time, month).suggested


def test_dues_charged_by_hand_count_for_their_own_month_only(full, treasurer, month):
    last_month = recent_months(2)[1]
    charge_by_hand(full, treasurer, month - timedelta(days=1))
    assert not row_for(full, last_month).suggested
    assert row_for(full, month).suggested


def test_each_month_is_charged_separately(full, treasurer, month):
    last_month = recent_months(2)[1]
    for each in (last_month, month):
        charge_dues(actor=treasurer, month=each, reviewed=review(each, full))
    assert set(dues_entries().values_list("effective_date", flat=True)) == {
        last_month,
        month,
    }


def test_a_hand_charge_after_the_page_opened_stops_the_batch(full, treasurer, month):
    reviewed = review(month, full)
    charge_by_hand(full, treasurer, month)
    with pytest.raises(ValidationError, match="changed since"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert full.billing_ledger.balance == Decimal("55.00")


def test_every_hand_charge_is_listed_and_compared(full, treasurer):
    last_month = recent_months(2)[1]
    late_fee = charge_by_hand(full, treasurer, last_month + timedelta(days=14))
    # Ticked deliberately, having seen only the later-dated charge.
    reviewed = review(last_month, full)
    dues = charge_by_hand(full, treasurer, last_month)

    assert set(row_for(full, last_month).other_charges) == {late_fee, dues}
    with pytest.raises(ValidationError, match="changed since"):
        charge_dues(actor=treasurer, month=last_month, reviewed=reviewed)
    assert not dues_entries().exists()


def test_dues_waived_after_the_page_opened_are_not_recharged(full, treasurer, month):
    reviewed = review(month, full)
    (entry,) = charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    reverse_entry(
        entry=entry,
        actor=treasurer,
        effective_date=get_club_today(),
        reason="Waived",
    )
    with pytest.raises(ValidationError, match="changed since"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert full.billing_ledger.balance == 0


def test_closed_and_future_months_are_refused(full, treasurer, month):
    reviewed = review(month, full)
    close_period(year=month.year, month=month.month, actor=treasurer, reason="Done")
    with pytest.raises(ValidationError, match="is closed"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    with pytest.raises(ValidationError, match="hasn't started"):
        charge_dues(
            actor=treasurer,
            month=(month + timedelta(days=31)).replace(day=1),
            reviewed=reviewed,
        )
    assert not dues_entries().exists()


def test_a_month_past_the_automatic_cutoff_is_refused(
    full, treasurer, enable_billing_app
):
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.DAYS_BEFORE_MONTH_END
    )
    enable_billing_app.billing_period_close_month_offset = 0
    enable_billing_app.save()
    last_month = recent_months(2)[1]
    with pytest.raises(ValidationError, match="is closed"):
        charge_dues(
            actor=treasurer, month=last_month, reviewed=review(last_month, full)
        )
    assert not dues_entries().exists()


def test_live_books_need_an_income_account(full, treasurer, month, books_started):
    with pytest.raises(ValidationError, match="Choose an income account"):
        charge_dues(actor=treasurer, month=month, reviewed=review(month, full))
    assert not dues_entries().exists()


def test_dues_post_to_the_chosen_income_account(full, treasurer, month, books_started):
    dues = Account.objects.get(code="400")
    (entry,) = charge_dues(
        actor=treasurer,
        month=month,
        reviewed=review(month, full, account=dues),
        book_account=dues,
    )
    lines = JournalEntry.objects.get(member_entry=entry).lines
    assert lines.get(account=dues).credit == Decimal("55.00")


def test_a_hand_charge_to_the_dues_account_is_flagged(
    full, treasurer, month, books_started
):
    dues = Account.objects.get(code="400")
    post_manual_charge(
        member=full,
        actor=treasurer,
        amount="55.00",
        effective_date=month,
        description="January membership",
        reason="By hand",
        book_account=dues,
    )
    assert row_for(full, month, dues).other_charges


def test_page_requires_billing_access(client, full, treasurer):
    url = reverse("billing:monthly_dues")
    assert client.get(url).status_code == 302
    client.force_login(full)
    assert client.get(url).status_code == 403
    assert client.post(url, {"month": "2026-01-01"}).status_code == 403
    client.force_login(treasurer)
    assert client.get(url).status_code == 200


@pytest.mark.parametrize("with_books", [False, True])
def test_page_charges_only_the_ticked_members(
    client, full, owner, treasurer, month, with_books, request
):
    if with_books:
        request.getfixturevalue("books_started")
    late = make_member("late", joined_club=month + timedelta(days=1))
    client.force_login(treasurer)
    url = reverse("billing:monthly_dues")
    page = client.get(url)
    ticks = {row["dues"].member: row["tick"] for row in page.context["rows"]}
    assert ticks[full] and ticks[owner]
    assert not ticks[late]
    if with_books:
        assert page.context["account"].code == "400"

    snapshot = row_for(owner, month).snapshot
    data = {"month": month.isoformat(), "charge": [f"{owner.pk}:{snapshot}"]}
    if with_books:
        # Without an account the books would file dues under the wrong income.
        client.post(url, data)
        assert not dues_entries().exists()
        data["book_account"] = Account.objects.get(code="400").pk
    response = client.post(url, data, follow=True)

    assert "Charged 1 member $27.50" in response.content.decode()
    assert dues_entries().get().ledger.member == owner


def test_page_unticks_a_member_who_changed_after_it_opened(
    client, full, owner, treasurer, month
):
    ticked = [f"{pk}:{seen}" for pk, seen in review(month, full, owner).items()]
    charge_by_hand(full, treasurer, month)
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:monthly_dues"),
        {"month": month.isoformat(), "charge": ticked},
    )
    # Pressing the button again must not charge the member who was flagged.
    ticks = {row["dues"].member: row["tick"] for row in response.context["rows"]}
    assert ticks[owner] and not ticks[full]
    assert not dues_entries().exists()


def test_page_charges_nothing_without_a_month(client, full, treasurer, month):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:monthly_dues"),
        {"charge": [f"{full.pk}:{row_for(full, month).snapshot}"]},
    )
    assert response.status_code == 200
    assert not dues_entries().exists()


@pytest.mark.parametrize("value", ["nonsense", "1:abc", "", "999999:5.00"])
def test_page_rejects_a_tampered_selection(client, full, treasurer, month, value):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:monthly_dues"),
        {"month": month.isoformat(), "charge": [value]},
    )
    assert response.status_code == 200
    assert response.context["form"].non_field_errors()
    assert not dues_entries().exists()


def test_page_survives_an_invalid_month(client, treasurer):
    client.force_login(treasurer)
    response = client.get(reverse("billing:monthly_dues"), {"month": "2001-13-99"})
    assert response.status_code == 200
    assert response.context["form"].errors["month"]
