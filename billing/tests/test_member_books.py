"""Member ledger entries reaching the club books through Member Receivables."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse

from billing.exceptions import OverdrawNotConfirmed
from billing.ledger_services import (
    BankBalance,
    account_balance,
    go_live,
    member_balance_after_debit,
    member_entries_missing_from_books,
    post_expense,
    post_member_reimbursement,
    post_member_transfer,
    reverse_journal_entry,
    verify_books,
)
from billing.models import Account, BillingPeriod, JournalEntry, LedgerEntry
from billing.services import (
    correct_flight_charges,
    get_balance,
    post_flight_charges,
    post_guest_payment_pending,
    post_manual_charge,
    post_manual_credit,
    post_manual_payment,
    remit_guest_payment,
    reverse_manual_entry,
)
from logsheet.models import Airfield, Flight, Logsheet
from members.models import Member
from siteconfig.timezone_utils import get_club_today

TODAY = get_club_today
D = Decimal


@pytest.fixture(autouse=True)
def club_books(enable_club_accounting):
    return enable_club_accounting


@pytest.fixture
def treasurer(db, seeded_treasurer_group):
    member = Member.objects.create_user(
        username="mb-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    member.groups.add(seeded_treasurer_group)
    return member


@pytest.fixture
def member(db):
    return Member.objects.create_user(username="mb-member", is_active=True)


@pytest.fixture
def other_member(db):
    return Member.objects.create_user(username="mb-other", is_active=True)


def account(code):
    return Account.objects.get(code=code)


def receivables():
    return Account.objects.get(system_role=Account.Role.MEMBER_RECEIVABLES)


def start_books(treasurer, amount: Decimal = D("1000")):
    return go_live(
        actor=treasurer,
        start_date=TODAY(),
        rows=[BankBalance(account=account("110"), name="Checking", amount=amount)],
    )


@pytest.fixture
def live(treasurer):
    return start_books(treasurer)


def charge(member, treasurer, amount="60", when=None, **kwargs):
    return post_manual_charge(
        member=member,
        actor=treasurer,
        amount=amount,
        effective_date=when or TODAY(),
        description="Charge",
        reason="Test",
        **kwargs,
    )


def payment(member, treasurer, amount="100", when=None, **kwargs):
    return post_manual_payment(
        member=member,
        actor=treasurer,
        amount=amount,
        effective_date=when or TODAY(),
        description="Payment",
        reason="Test",
        **kwargs,
    )


def test_go_live_folds_member_balances_into_the_opening_entry(
    treasurer, member, other_member
):
    yesterday = TODAY() - timedelta(days=1)
    charge(member, treasurer, "60", when=yesterday)
    payment(other_member, treasurer, "100", when=yesterday)

    opening = start_books(treasurer, amount=D("1000"))

    lines = {
        line.member_id: line for line in opening.lines.filter(member__isnull=False)
    }
    assert (lines[member.pk].debit, lines[member.pk].credit) == (D("60"), D("0"))
    assert (lines[other_member.pk].debit, lines[other_member.pk].credit) == (
        D("0"),
        D("100"),
    )
    assert account_balance(receivables()) == D("-40.00")
    general_fund = Account.objects.get(system_role=Account.Role.GENERAL_FUND)
    assert account_balance(general_fund) == D("960.00")
    assert not JournalEntry.objects.filter(member_entry__isnull=False).exists()
    assert verify_books() == []


def test_go_live_with_no_bank_balance_opens_with_member_balances(treasurer, member):
    charge(member, treasurer, "60", when=TODAY() - timedelta(days=1))

    start_books(treasurer, amount=D("0"))

    assert account_balance(receivables()) == D("60.00")
    general_fund = Account.objects.get(system_role=Account.Role.GENERAL_FUND)
    assert account_balance(general_fund) == D("60.00")
    assert verify_books() == []


def test_member_entries_wait_for_go_live(treasurer, member):
    entry = charge(member, treasurer)
    assert not JournalEntry.objects.exists()

    start_books(treasurer)

    # Dated on the start date, so Finances Setup posts it on its own.
    journal = JournalEntry.objects.get(member_entry=entry)
    assert journal.date == TODAY()
    assert account_balance(account("450")) == D("60.00")
    assert verify_books() == []


def test_default_accounts_for_each_kind(treasurer, member, live):
    charge(member, treasurer, "60")
    payment(member, treasurer, "100")
    post_manual_credit(
        member=member,
        actor=treasurer,
        amount="15",
        effective_date=TODAY(),
        description="Volunteer credit",
        reason="Test",
    )
    pending = post_guest_payment_pending(
        member=member,
        actor=treasurer,
        amount="80",
        effective_date=TODAY(),
        guest_name="Guest",
        payment_method="cash",
        description="Guest flight",
    )
    remit_guest_payment(entry=pending, actor=treasurer, effective_date=TODAY())

    assert account_balance(account("450")) == D("60.00")
    assert account_balance(account("440")) == D("80.00")
    assert account_balance(account("580")) == D("15.00")
    assert account_balance(account("100")) == D("180.00")
    assert account_balance(receivables()) == get_balance(member.billing_ledger)
    assert get_balance(member.billing_ledger) == D("-55.00")
    assert verify_books() == []


def test_chosen_accounts_are_used(treasurer, member, live):
    charge(member, treasurer, "50", book_account=account("400"))
    payment(member, treasurer, "50", book_account=account("110"))
    pending = post_guest_payment_pending(
        member=member,
        actor=treasurer,
        amount="80",
        effective_date=TODAY(),
        guest_name="Guest",
        payment_method="zelle",
        description="Guest flight",
    )
    remit_guest_payment(
        entry=pending,
        actor=treasurer,
        effective_date=TODAY(),
        deposit_account=account("110"),
    )

    assert account_balance(account("400")) == D("50.00")
    assert account_balance(account("110")) == D("1130.00")
    assert account_balance(account("100")) == D("0.00")
    assert verify_books() == []


def test_wrong_account_for_kind_posts_nothing(treasurer, member, live):
    with pytest.raises(ValidationError, match="cash or bank account"):
        payment(member, treasurer, book_account=account("400"))
    with pytest.raises(ValidationError, match="income account"):
        charge(member, treasurer, book_account=account("110"))
    assert not LedgerEntry.objects.exists()


def test_flight_charge_splits_revenue(treasurer, member, live):
    logsheet = Logsheet.objects.create(
        log_date=TODAY(),
        airfield=Airfield.objects.create(identifier="KMB1", name="Books Field"),
        created_by=treasurer,
    )
    flight = Flight.objects.create(logsheet=logsheet, pilot=member, flight_type="solo")
    post_flight_charges(
        flight=flight,
        actor=treasurer,
        allocations=[
            {
                "member": member,
                "tow": D("20.00"),
                "rental": D("15.00"),
                "instruction": D("0.00"),
                "total": D("35.00"),
                "source_key": f"flight:{flight.pk}:member:{member.pk}:v1",
            }
        ],
    )

    assert account_balance(account("410")) == D("20.00")
    assert account_balance(account("420")) == D("15.00")
    assert account_balance(account("430")) == D("0.00")
    assert account_balance(receivables()) == D("35.00")
    assert verify_books() == []


def flight_allocation(flight, member, version, total):
    return {
        "member": member,
        "tow": D(total),
        "rental": D("0.00"),
        "instruction": D("0.00"),
        "total": D(total),
        "allocation_version": version,
        "source_key": f"flight:{flight.pk}:member:{member.pk}:v{version}",
    }


def test_member_can_accept_a_split_once_books_are_live(
    treasurer, member, other_member, live
):
    logsheet = Logsheet.objects.create(
        log_date=TODAY(),
        airfield=Airfield.objects.create(identifier="KMB2", name="Split Field"),
        created_by=treasurer,
    )
    flight = Flight.objects.create(logsheet=logsheet, pilot=member, flight_type="solo")
    post_flight_charges(
        flight=flight,
        actor=treasurer,
        allocations=[flight_allocation(flight, member, 1, "40.00")],
    )

    # The split partner approves the request; they aren't a treasurer.
    correct_flight_charges(
        flight=flight,
        actor=other_member,
        allocations=[
            flight_allocation(flight, member, 2, "20.00"),
            flight_allocation(flight, other_member, 2, "20.00"),
        ],
        effective_date=TODAY(),
        reason="Approved split request #1: shared flight",
    )

    reversal = JournalEntry.objects.get(source=JournalEntry.Source.REVERSAL)
    assert reversal.created_by == other_member
    assert reversal.member_entry.kind == LedgerEntry.Kind.REVERSAL
    assert account_balance(receivables()) == D("40.00")
    assert verify_books() == []


def test_split_correction_rejects_persistently_closed_period_with_live_books(
    treasurer, member, other_member, live
):
    logsheet = Logsheet.objects.create(
        log_date=TODAY(),
        airfield=Airfield.objects.create(identifier="KMB3", name="Closed Split Field"),
        created_by=treasurer,
    )
    flight = Flight.objects.create(logsheet=logsheet, pilot=member, flight_type="solo")
    post_flight_charges(
        flight=flight,
        actor=treasurer,
        allocations=[flight_allocation(flight, member, 1, "40.00")],
    )
    BillingPeriod.objects.update_or_create(
        year=TODAY().year,
        month=TODAY().month,
        defaults={"is_closed": True},
    )

    with pytest.raises(ValidationError, match="billing period is closed"):
        correct_flight_charges(
            flight=flight,
            actor=other_member,
            allocations=[
                flight_allocation(flight, member, 2, "20.00"),
                flight_allocation(flight, other_member, 2, "20.00"),
            ],
            effective_date=TODAY(),
            reason="Approved split request #1",
        )

    assert LedgerEntry.objects.filter(flight=flight).count() == 1
    assert JournalEntry.objects.filter(member_entry__flight=flight).count() == 1


def test_reversal_mirrors_the_posted_entry(treasurer, member, live):
    entry = payment(member, treasurer, "100", book_account=account("110"))
    reversal = reverse_manual_entry(
        entry=entry, actor=treasurer, effective_date=TODAY(), reason="Bounced"
    )

    original = JournalEntry.objects.get(member_entry=entry)
    assert original.reversal.member_entry == reversal
    assert account_balance(account("110")) == D("1000.00")
    assert account_balance(receivables()) == D("0.00")
    assert verify_books() == []


def test_reversing_an_entry_from_before_go_live(treasurer, member):
    entry = charge(member, treasurer, "60", when=TODAY() - timedelta(days=1))
    start_books(treasurer)

    reverse_manual_entry(
        entry=entry, actor=treasurer, effective_date=TODAY(), reason="Not owed"
    )

    # The charge lives in the opening entry, so its reversal uses the
    # default revenue account for a manual charge.
    assert account_balance(account("450")) == D("-60.00")
    assert account_balance(receivables()) == D("0.00")
    assert verify_books() == []


def test_late_entry_dated_before_start_posts_on_start_date(treasurer, member, live):
    entry = charge(member, treasurer, "60", when=TODAY() - timedelta(days=3))

    journal = JournalEntry.objects.get(member_entry=entry)
    assert journal.date == TODAY()
    assert account_balance(receivables()) == D("60.00")
    assert verify_books() == []


def test_cleared_start_date_falls_back_to_the_opening_entry(
    treasurer, member, live, club_books
):
    club_books.club_accounting_start_date = None
    club_books.save(update_fields=["club_accounting_start_date"])

    entry = charge(member, treasurer, "60", when=TODAY() - timedelta(days=3))

    assert JournalEntry.objects.get(member_entry=entry).date == TODAY()
    with pytest.raises(ValidationError, match="Keep that start date"):
        go_live(
            actor=treasurer,
            start_date=TODAY() - timedelta(days=1),
            rows=[BankBalance(account=account("110"), name="Checking", amount=D("1"))],
        )


def test_retrying_a_charge_counted_in_the_opening_posts_nothing(treasurer, member):
    flight = Flight.objects.create(
        logsheet=Logsheet.objects.create(
            log_date=TODAY() - timedelta(days=1),
            airfield=Airfield.objects.create(identifier="KMB3", name="Retry Field"),
            created_by=treasurer,
        ),
        pilot=member,
        flight_type="solo",
    )
    allocations = [flight_allocation(flight, member, 1, "60.00")]
    post_flight_charges(flight=flight, actor=treasurer, allocations=allocations)
    start_books(treasurer)

    post_flight_charges(flight=flight, actor=treasurer, allocations=allocations)

    assert not JournalEntry.objects.filter(member_entry__isnull=False).exists()
    assert account_balance(receivables()) == D("60.00")
    assert verify_books() == []


def test_reversals_work_after_their_bank_account_is_deactivated(
    treasurer, member, live
):
    bank = Account.objects.create(
        code="115", name="Old Bank", type=Account.Type.ASSET, is_cash=True
    )
    expense = post_expense(
        actor=treasurer,
        date=TODAY(),
        paid_from=bank,
        expense_account=account("520"),
        amount="5",
        memo="Fuel",
    )
    deposit = payment(member, treasurer, "100", book_account=bank)
    bank.is_active = False
    bank.save()

    reverse_journal_entry(entry=expense, actor=treasurer, date=TODAY(), reason="Wrong")
    reverse_manual_entry(
        entry=deposit, actor=treasurer, effective_date=TODAY(), reason="Bounced"
    )

    assert account_balance(bank) == D("0.00")
    assert verify_books() == []
    # New entries still can't use the inactive account.
    with pytest.raises(ValidationError, match="is inactive"):
        post_expense(
            actor=treasurer,
            date=TODAY(),
            paid_from=bank,
            expense_account=account("520"),
            amount="5",
            memo="Fuel",
        )


def test_long_member_name_is_trimmed_to_fit_the_payee(treasurer, live):
    member = Member.objects.create_user(
        username="mb-long-name", is_active=True, first_name="A" * 80, last_name="B" * 80
    )
    entry = charge(member, treasurer, "60")

    journal = JournalEntry.objects.get(member_entry=entry)
    assert journal.payee == member.full_display_name[:150]
    assert len(journal.payee) == 150
    assert verify_books() == []


def test_closed_month_refuses_member_entry_once_books_are_live(treasurer, member, live):
    BillingPeriod.objects.update_or_create(
        year=TODAY().year, month=TODAY().month, defaults={"is_closed": True}
    )
    with pytest.raises(ValidationError, match="billing period is closed"):
        charge(member, treasurer)
    assert not LedgerEntry.objects.exists()


def test_go_live_rerun_keeps_member_activity(treasurer, member, live):
    charge(member, treasurer, "60")

    start_books(treasurer, amount=D("1200"))

    assert account_balance(account("110")) == D("1200.00")
    assert account_balance(receivables()) == D("60.00")
    assert verify_books() == []
    with pytest.raises(ValidationError, match="Keep that start date"):
        go_live(
            actor=treasurer,
            start_date=TODAY() - timedelta(days=1),
            rows=[BankBalance(account=account("110"), name="Checking", amount=D("1"))],
        )


def test_verify_flags_entries_missing_from_books_and_sync_posts_them(
    treasurer, member, live, club_books
):
    club_books.club_accounting_enabled = False
    club_books.save(update_fields=["club_accounting_enabled"])
    payment(member, treasurer, "25")
    club_books.club_accounting_enabled = True
    club_books.save(update_fields=["club_accounting_enabled"])

    problems = verify_books()
    assert any("mb-member" in problem for problem in problems)
    assert any("missing from the books" in problem for problem in problems)

    call_command("sync_member_books", "--post", "--actor", treasurer.username)

    assert verify_books() == []


# The sync command runs outside any transaction, so this test does too.
@pytest.mark.django_db(transaction=True)
def test_sync_posts_a_missing_reversal_of_a_posted_entry(
    treasurer, member, live, club_books
):
    entry = charge(member, treasurer, "60")
    club_books.club_accounting_enabled = False
    club_books.save(update_fields=["club_accounting_enabled"])
    reverse_manual_entry(
        entry=entry, actor=treasurer, effective_date=TODAY(), reason="Oops"
    )
    club_books.club_accounting_enabled = True
    club_books.save(update_fields=["club_accounting_enabled"])

    call_command("sync_member_books", "--post", "--actor", treasurer.username)

    assert JournalEntry.objects.filter(source=JournalEntry.Source.REVERSAL).exists()
    assert account_balance(receivables()) == D("0.00")
    assert verify_books() == []


def test_ledger_page_posts_to_chosen_account(client, treasurer, member, live):
    client.force_login(treasurer)
    url = reverse("billing:ledger_detail", args=[member.pk])
    data = {
        "kind": "payment",
        "amount": "40.00",
        "effective_date": TODAY().isoformat(),
        "description": "Zelle payment",
        "reason": "Received",
    }

    response = client.post(url, {**data, "book_account": account("400").pk})
    assert response.status_code == 200
    assert "book_account" in response.context["form"].errors

    response = client.post(url, {**data, "book_account": account("110").pk})
    assert response.status_code == 302
    assert account_balance(account("110")) == D("1040.00")


def reimburse(member, treasurer, amount="60", paid_from=None, **kwargs):
    return post_member_reimbursement(
        actor=treasurer,
        date=TODAY(),
        member=member,
        paid_from=paid_from or account("110"),
        amount=amount,
        memo="Reimbursed overpayment",
        reference="Check 1042",
        **kwargs,
    )


def test_reimbursement_pays_out_member_credit(treasurer, member, live):
    payment(member, treasurer, "100", book_account=account("110"))

    journal = reimburse(member, treasurer, "60")

    entry = journal.member_entry
    assert entry.kind == LedgerEntry.Kind.REIMBURSEMENT
    assert entry.effect == LedgerEntry.Effect.DEBIT
    assert journal.reference == "Check 1042"
    assert get_balance(entry.ledger) == D("-40.00")
    assert account_balance(account("110")) == D("1040.00")
    assert account_balance(receivables()) == D("-40.00")
    assert verify_books() == []


def test_unconfirmed_overdraw_is_refused(treasurer, member, live):
    payment(member, treasurer, "20", book_account=account("110"))

    with pytest.raises(OverdrawNotConfirmed) as refused:
        reimburse(member, treasurer, "50")

    assert refused.value.balance_before == D("-20.00")
    assert refused.value.balance_after == D("30.00")
    assert not LedgerEntry.objects.filter(kind=LedgerEntry.Kind.REIMBURSEMENT).exists()


def test_confirmed_overdraw_is_rechecked_when_the_balance_moves(
    treasurer, member, live
):
    payment(member, treasurer, "20", book_account=account("110"))
    confirmed = member_balance_after_debit(member, "50")
    charge(member, treasurer, "10")  # Lands after the treasurer confirmed.

    with pytest.raises(OverdrawNotConfirmed) as refused:
        reimburse(member, treasurer, "50", confirmed_balance_after=confirmed)

    assert refused.value.balance_after == D("40.00")
    assert not LedgerEntry.objects.filter(kind=LedgerEntry.Kind.REIMBURSEMENT).exists()


def test_reimbursement_may_leave_member_owing(treasurer, member, live):
    payment(member, treasurer, "20", book_account=account("110"))
    assert member_balance_after_debit(member, "50") == D("30.00")

    journal = reimburse(member, treasurer, "50", confirmed_balance_after=D("30"))

    assert get_balance(journal.member_entry.ledger) == D("30.00")
    assert account_balance(receivables()) == D("30.00")
    assert verify_books() == []


def test_balance_after_reimbursement_without_a_ledger(member):
    assert member_balance_after_debit(member, "25") == D("25.00")


def test_reimbursement_must_come_from_cash(treasurer, member, live):
    with pytest.raises(ValidationError, match="cash or bank"):
        reimburse(member, treasurer, paid_from=account("400"))
    assert not LedgerEntry.objects.filter(kind=LedgerEntry.Kind.REIMBURSEMENT).exists()


def test_reimbursement_waits_for_finances_setup(treasurer, member):
    with pytest.raises(ValidationError, match="Finish Finances Setup"):
        reimburse(member, treasurer, paid_from=account("110"))


def test_reversing_a_reimbursement_restores_both_sides(treasurer, member, live):
    payment(member, treasurer, "100", book_account=account("110"))
    entry = reimburse(member, treasurer, "60").member_entry

    reverse_manual_entry(
        entry=entry, actor=treasurer, effective_date=TODAY(), reason="Check voided"
    )

    assert get_balance(entry.ledger) == D("-100.00")
    assert account_balance(account("110")) == D("1100.00")
    assert verify_books() == []


def transfer(sender, recipient, treasurer, amount="60", **kwargs):
    return post_member_transfer(
        actor=treasurer,
        date=kwargs.pop("date", TODAY()),
        from_member=sender,
        to_member=recipient,
        amount=amount,
        memo=kwargs.pop("memo", "Shared tow"),
        **kwargs,
    )


def balance(member):
    return get_balance(member.billing_ledger)


def test_transfer_moves_credit_between_members_only(
    treasurer, member, other_member, live
):
    payment(member, treasurer, "100", book_account=account("110"))
    charge(other_member, treasurer, "75")
    before = {row.code: account_balance(row) for row in Account.objects.all()}

    journal = transfer(member, other_member, treasurer, "60")

    assert balance(member) == D("-40.00")
    assert balance(other_member) == D("15.00")
    # No account moves, not even Member Receivables in total.
    assert {row.code: account_balance(row) for row in Account.objects.all()} == before
    assert [
        (line.account, line.member, line.debit, line.credit)
        for line in journal.lines.order_by("id")
    ] == [
        (receivables(), member, D("60.00"), D("0.00")),
        (receivables(), other_member, D("0.00"), D("60.00")),
    ]
    sent, received = journal.member_entry, journal.counterpart_entry
    assert sent.member_description == "Transfer to mb-other: Shared tow"
    assert received.member_description == "Transfer from mb-member: Shared tow"
    # The club ledger search reads the memo and payee, so both names are there.
    assert journal.memo == sent.member_description
    assert journal.payee == "mb-member"
    assert not member_entries_missing_from_books().exists()
    assert verify_books() == []


def test_transfer_overdraw_needs_confirming(treasurer, member, other_member, live):
    payment(member, treasurer, "20", book_account=account("110"))

    with pytest.raises(OverdrawNotConfirmed) as refused:
        transfer(member, other_member, treasurer, "50")
    assert refused.value.member == member
    assert refused.value.balance_after == D("30.00")
    assert not LedgerEntry.objects.filter(
        kind=LedgerEntry.Kind.MEMBER_TRANSFER
    ).exists()

    transfer(member, other_member, treasurer, "50", confirmed_balance_after=D("30.00"))
    assert balance(member) == D("30.00")
    assert balance(other_member) == D("-50.00")
    assert verify_books() == []


def test_transfer_to_the_same_member_is_refused(treasurer, member, live):
    payment(member, treasurer, "100", book_account=account("110"))
    with pytest.raises(ValidationError, match="two different members"):
        transfer(member, member, treasurer)


def test_transfer_waits_for_finances_setup(treasurer, member, other_member):
    with pytest.raises(ValidationError, match="Finish Finances Setup"):
        transfer(member, other_member, treasurer)


@pytest.mark.parametrize("side", ("member_entry", "counterpart_entry"))
def test_reversing_either_half_of_a_transfer_reverses_both(
    treasurer, member, other_member, live, side
):
    payment(member, treasurer, "100", book_account=account("110"))
    journal = transfer(member, other_member, treasurer, "60")
    halves = {"member_entry", "counterpart_entry"}
    other_side = getattr(journal, (halves - {side}).pop())

    reversal = reverse_manual_entry(
        entry=getattr(journal, side),
        actor=treasurer,
        effective_date=TODAY(),
        reason="Wrong member",
    )

    assert reversal.reverses == getattr(journal, side)
    assert balance(member) == D("-100.00")
    assert balance(other_member) == D("0.00")
    mirror = JournalEntry.objects.get(reverses=journal)
    assert mirror.member_entry.reverses == journal.member_entry
    assert mirror.counterpart_entry.reverses == journal.counterpart_entry
    assert verify_books() == []

    with pytest.raises(ValidationError, match="already been reversed"):
        reverse_manual_entry(
            entry=other_side,
            actor=treasurer,
            effective_date=TODAY(),
            reason="Again",
        )


def test_entry_with_a_full_length_description_can_be_reversed(
    treasurer, member, other_member, live
):
    """ "Reversal: " used to push a long description past the field's limit."""
    entry = post_manual_charge(
        member=member,
        actor=treasurer,
        amount="10",
        effective_date=TODAY(),
        description="x" * 255,
        reason="Test",
    )
    halves = transfer(
        member,
        other_member,
        treasurer,
        "10",
        memo="y" * 255,
        confirmed_balance_after=D("20.00"),
    )

    for original in (entry, halves.member_entry):
        reversal = reverse_manual_entry(
            entry=original, actor=treasurer, effective_date=TODAY(), reason="Oops"
        )
        assert reversal.member_description.startswith("Reversal: ")
        assert len(reversal.member_description) == 255
    assert verify_books() == []


def test_transfer_reversed_while_books_are_off_is_synced_once(
    treasurer, member, other_member, live, club_books
):
    payment(member, treasurer, "100", book_account=account("110"))
    journal = transfer(member, other_member, treasurer, "60")
    club_books.club_accounting_enabled = False
    club_books.save()
    reverse_manual_entry(
        entry=journal.counterpart_entry,
        actor=treasurer,
        effective_date=TODAY(),
        reason="Wrong member",
    )
    club_books.club_accounting_enabled = True
    club_books.save()
    assert member_entries_missing_from_books().count() == 2

    call_command("sync_member_books", "--post", "--actor", treasurer.username)

    assert JournalEntry.objects.filter(reverses=journal).count() == 1
    assert verify_books() == []


def test_closed_month_refuses_a_transfer_or_its_reversal_whole(
    treasurer, member, other_member, live
):
    def close(is_closed):
        BillingPeriod.objects.update_or_create(
            year=TODAY().year, month=TODAY().month, defaults={"is_closed": is_closed}
        )

    confirmed = {"confirmed_balance_after": D("60.00")}
    close(True)
    with pytest.raises(ValidationError, match="billing period is closed"):
        transfer(member, other_member, treasurer, **confirmed)
    assert not LedgerEntry.objects.exists()

    close(False)
    journal = transfer(member, other_member, treasurer, **confirmed)
    close(True)
    with pytest.raises(ValidationError, match="billing period is closed"):
        reverse_manual_entry(
            entry=journal.counterpart_entry,
            actor=treasurer,
            effective_date=TODAY(),
            reason="Wrong member",
        )
    assert not LedgerEntry.objects.filter(kind=LedgerEntry.Kind.REVERSAL).exists()
    assert verify_books() == []


def test_backdated_transfer_survives_rerunning_setup(treasurer, member, other_member):
    """Both halves stay out of the opening entry, since the books have them."""
    start_books(treasurer)
    yesterday = TODAY() - timedelta(days=1)
    transfer(
        member,
        other_member,
        treasurer,
        "60",
        date=yesterday,
        confirmed_balance_after=D("60.00"),
    )
    assert JournalEntry.objects.get(counterpart_entry__isnull=False).date == TODAY()

    start_books(treasurer, amount=D("2000"))

    assert verify_books() == []
