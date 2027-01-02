from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from billing.dues import charge_dues, dues_rows, members_without_amount
from billing.models import Account, JournalEntry, LedgerEntry
from billing.periods import close_period
from billing.services import post_manual_charge, reverse_entry
from members.models import Member
from siteconfig.models import MembershipStatus
from siteconfig.timezone_utils import get_club_today

pytestmark = pytest.mark.django_db


@pytest.fixture
def month():
    return get_club_today().replace(day=1)


@pytest.fixture(autouse=True)
def statuses(db):
    """Full pays 55, owners pay half, service members pay nothing."""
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
    reviewed = {full.pk: Decimal("55.00"), owner.pk: Decimal("27.50")}
    charge_dues(actor=treasurer, month=month, reviewed=reviewed)

    assert set(
        dues_entries().values_list("ledger__member", "amount", "effective_date")
    ) == {(full.pk, Decimal("55.00"), month), (owner.pk, Decimal("27.50"), month)}
    with pytest.raises(ValidationError, match="already charged"):
        charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert dues_entries().count() == 2


def test_a_changed_amount_stops_the_whole_batch(full, owner, treasurer, month):
    MembershipStatus.objects.filter(name="Owner Member").update(monthly_dues="30.00")
    with pytest.raises(ValidationError, match="Dues changed"):
        charge_dues(
            actor=treasurer,
            month=month,
            reviewed={full.pk: Decimal("55.00"), owner.pk: Decimal("27.50")},
        )
    assert not dues_entries().exists()


def test_reversed_dues_can_be_charged_again_but_are_not_suggested(
    full, treasurer, month
):
    reviewed = {full.pk: Decimal("55.00")}
    for _ in range(2):
        (entry,) = charge_dues(actor=treasurer, month=month, reviewed=reviewed)
        reverse_entry(
            entry=entry,
            actor=treasurer,
            effective_date=get_club_today(),
            reason="Waived",
        )
        row = row_for(full, month)
        assert row.charged is None
        assert not row.suggested

    charge_dues(actor=treasurer, month=month, reviewed=reviewed)
    assert row_for(full, month).charged
    assert full.billing_ledger.balance == Decimal("55.00")


def test_dues_charged_by_hand_and_late_joiners_are_not_suggested(
    full, treasurer, month
):
    late = make_member("late", joined_club=month + timedelta(days=1))
    on_time = make_member("on-time", joined_club=month)
    post_manual_charge(
        member=full,
        actor=treasurer,
        amount="55.00",
        effective_date=month,
        description="Club dues",
        reason="By hand",
    )
    assert not row_for(full, month).suggested
    assert not row_for(late, month).suggested
    assert row_for(on_time, month).suggested


def test_closed_and_future_months_are_refused(full, treasurer, month):
    reviewed = {full.pk: Decimal("55.00")}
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


def test_dues_post_to_the_chosen_income_account(full, treasurer, month, books_started):
    dues = Account.objects.get(code="400")
    (entry,) = charge_dues(
        actor=treasurer,
        month=month,
        reviewed={full.pk: Decimal("55.00")},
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
    assert row_for(full, month, dues).other_charge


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
    client.force_login(treasurer)
    url = reverse("billing:monthly_dues")
    page = client.get(url)
    assert {row["dues"].member for row in page.context["rows"] if row["tick"]} >= {
        full,
        owner,
    }

    data = {"month": month.isoformat(), "charge": [f"{owner.pk}:27.50"]}
    if with_books:
        # Without an account the books would file dues under the wrong income.
        client.post(url, data)
        assert not dues_entries().exists()
        data["book_account"] = Account.objects.get(code="400").pk
    response = client.post(url, data, follow=True)

    assert "Charged 1 member $27.50" in response.content.decode()
    assert dues_entries().get().ledger.member == owner


@pytest.mark.parametrize("value", ["nonsense", "1:abc", "1:NaN", "", "999999:5.00"])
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
