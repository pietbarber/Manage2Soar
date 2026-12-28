import csv
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from billing.ledger_services import account_balance, post_expense
from billing.models import Account, JournalEntry
from billing.services import get_balance, post_manual_credit
from members.models import Member
from siteconfig.timezone_utils import get_club_today

GET_PAGES = (
    "billing:club_ledger",
    "billing:club_ledger_csv",
    "billing:chart_of_accounts",
    "billing:account_create",
    "billing:record_expense",
    "billing:record_member_expense",
    "billing:record_member_reimbursement",
    "billing:record_income",
    "billing:cash_transfer",
    "billing:general_journal",
    "billing:go_live",
)


@pytest.fixture(autouse=True)
def club_books(enable_club_accounting):
    return enable_club_accounting


@pytest.fixture
def member(db):
    return Member.objects.create_user(
        username="books-member", is_active=True, membership_status="Full Member"
    )


@pytest.fixture
def treasurer(db):
    return Member.objects.create_user(
        username="books-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )


@pytest.fixture
def checking(db):
    return Account.objects.create(
        code="101", name="Club Checking", type=Account.Type.ASSET, is_cash=True
    )


def expense(treasurer, checking, memo="Field rent", amount="400.00"):
    return post_expense(
        actor=treasurer,
        date=get_club_today(),
        paid_from=checking,
        expense_account=Account.objects.get(code="500"),
        amount=amount,
        memo=memo,
    )


@pytest.mark.parametrize("name", GET_PAGES)
def test_club_books_pages_require_treasurer(
    client, member, treasurer, name, books_started
):
    url = reverse(name)
    assert client.get(url).status_code == 302

    client.force_login(member)
    assert client.get(url).status_code == 403

    client.force_login(treasurer)
    assert client.get(url).status_code == 200


def test_entry_pages_require_treasurer(
    client, member, treasurer, checking, books_started
):
    entry = expense(treasurer, checking)
    urls = (
        reverse("billing:journal_detail", args=[entry.pk]),
        reverse("billing:account_register", args=[checking.pk]),
        reverse("billing:account_register_csv", args=[checking.pk]),
        reverse("billing:account_edit", args=[checking.pk]),
    )
    client.force_login(member)
    for url in urls:
        assert client.get(url).status_code == 403
    response = client.post(
        reverse("billing:journal_reverse", args=[entry.pk]),
        {"date": get_club_today().isoformat(), "reason": "No"},
    )
    assert response.status_code == 403
    assert not hasattr(JournalEntry.objects.get(pk=entry.pk), "reversal")

    client.force_login(treasurer)
    for url in urls:
        assert client.get(url).status_code == 200


def test_club_books_redirect_when_disabled(client, treasurer, club_books):
    club_books.club_accounting_enabled = False
    club_books.save(update_fields=["club_accounting_enabled"])
    client.force_login(treasurer)
    response = client.get(reverse("billing:club_ledger"))
    assert response.status_code == 302
    assert response.url == reverse("billing:ledger_list")


def test_record_expense_posts_and_redirects(client, treasurer, checking, books_started):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:record_expense"),
        {
            "date": get_club_today().isoformat(),
            "payee": "Airport authority",
            "expense_account": Account.objects.get(code="500").pk,
            "amount": "425.00",
            "paid_from": checking.pk,
            "memo": "October field rent",
            "reference": "1043",
        },
    )
    entry = JournalEntry.objects.get(source=JournalEntry.Source.MANUAL)
    assert response.status_code == 302
    assert response.url == reverse("billing:journal_detail", args=[entry.pk])
    assert entry.created_by == treasurer
    assert str(account_balance(checking)) == "-425.00"


def test_record_expense_shows_service_errors(
    client, treasurer, checking, books_started
):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:record_expense"),
        {
            "date": "2099-01-01",
            "expense_account": Account.objects.get(code="500").pk,
            "amount": "5",
            "paid_from": checking.pk,
            "memo": "Future",
        },
    )
    assert response.status_code == 200
    assert "Future dates are not allowed" in response.content.decode()
    assert list(JournalEntry.objects.all()) == [books_started]


def test_general_journal_posts_balanced_entry(
    client, treasurer, checking, books_started
):
    client.force_login(treasurer)
    payable = Account.objects.get(code="200")
    maintenance = Account.objects.get(code="510")
    data = {
        "date": get_club_today().isoformat(),
        "memo": "Annual inspection invoice, unpaid",
        "lines-TOTAL_FORMS": "4",
        "lines-INITIAL_FORMS": "0",
        "lines-0-account": maintenance.pk,
        "lines-0-debit": "800.00",
        "lines-1-account": payable.pk,
        "lines-1-credit": "800.00",
    }
    response = client.post(reverse("billing:general_journal"), data)
    assert response.status_code == 302
    assert account_balance(payable) == 800
    assert account_balance(maintenance) == 800


def test_general_journal_rejects_unbalanced_entry(
    client, treasurer, checking, books_started
):
    client.force_login(treasurer)
    data = {
        "date": get_club_today().isoformat(),
        "memo": "Lopsided",
        "lines-TOTAL_FORMS": "2",
        "lines-INITIAL_FORMS": "0",
        "lines-0-account": Account.objects.get(code="510").pk,
        "lines-0-debit": "10.00",
        "lines-1-account": checking.pk,
        "lines-1-credit": "9.00",
    }
    response = client.post(reverse("billing:general_journal"), data)
    assert response.status_code == 200
    assert "must equal credits" in response.content.decode()
    assert list(JournalEntry.objects.all()) == [books_started]


def test_general_journal_shows_each_line_error(
    client, treasurer, checking, books_started
):
    retired = Account.objects.create(
        code="598", name="Retired expense", type=Account.Type.EXPENSE, is_active=False
    )
    client.force_login(treasurer)
    data = {
        "date": get_club_today().isoformat(),
        "memo": "Bad lines",
        "lines-TOTAL_FORMS": "2",
        "lines-INITIAL_FORMS": "0",
        "lines-0-account": retired.pk,
        "lines-0-debit": "10.00",
        "lines-1-account": checking.pk,
        "lines-1-credit": "12345678901.00",
    }
    response = client.post(reverse("billing:general_journal"), data)
    html = response.content.decode()
    assert response.status_code == 200
    assert "That account is no longer available" in html
    assert "Amounts can be at most $9,999,999,999.99." in html
    assert "Choose an account for this line" not in html
    assert "not both" not in html
    assert list(JournalEntry.objects.all()) == [books_started]


def test_reverse_entry_view(client, treasurer, checking, books_started):
    entry = expense(treasurer, checking)
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:journal_reverse", args=[entry.pk]),
        {"date": get_club_today().isoformat(), "reason": "Paid twice"},
    )
    reversal = JournalEntry.objects.get(reverses=entry)
    assert response.url == reverse("billing:journal_detail", args=[reversal.pk])
    assert account_balance(checking) == 0


def test_club_ledger_filters(client, treasurer, checking, books_started):
    expense(treasurer, checking, memo="Fuel delivery")
    expense(treasurer, checking, memo="Insurance premium")
    client.force_login(treasurer)
    content = client.get(reverse("billing:club_ledger"), {"q": "fuel"}).content.decode()
    assert "Fuel delivery" in content
    assert "Insurance premium" not in content


def test_club_ledger_csv_sanitizes_cells(client, treasurer, checking, books_started):
    expense(treasurer, checking, memo='=HYPERLINK("http://x")')
    client.force_login(treasurer)
    response = client.get(reverse("billing:club_ledger_csv"))
    rows = list(csv.reader(StringIO(response.content.decode())))
    assert rows[0][:4] == ["Date", "Entry", "Source", "Description"]
    expense_rows = [row for row in rows[1:] if row[1] != str(books_started.pk)]
    assert len(expense_rows) == 2
    assert all(row[3].startswith("'=") for row in expense_rows)
    assert {row[9] or row[10] for row in expense_rows} == {"400.00"}


def test_inverted_date_range_shows_error_and_blocks_csv(
    client, treasurer, checking, books_started
):
    today = get_club_today()
    query = {"start": today.isoformat(), "end": (today - timedelta(days=1)).isoformat()}
    client.force_login(treasurer)
    for page, export, args in (
        ("billing:club_ledger", "billing:club_ledger_csv", []),
        ("billing:account_register", "billing:account_register_csv", [checking.pk]),
    ):
        response = client.get(reverse(page, args=args), query)
        assert "The From date must be on or before the To date." in (
            response.content.decode()
        )
        response = client.get(reverse(export, args=args), query)
        assert response.status_code == 302
        assert response["Location"].startswith(reverse(page, args=args) + "?")


def test_account_register_shows_running_balance(
    client, treasurer, checking, books_started
):
    expense(treasurer, checking, amount="100.00")
    expense(treasurer, checking, amount="50.00")
    client.force_login(treasurer)
    response = client.get(reverse("billing:account_register", args=[checking.pk]))
    assert response.context["register"]["closing_balance"] == -150


def test_create_and_edit_account(client, treasurer):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:account_create"),
        {
            "code": "103",
            "name": "Credit Union",
            "type": "asset",
            "is_cash": "on",
            "is_active": "on",
        },
    )
    assert response.status_code == 302
    account = Account.objects.get(code="103")
    assert account.is_cash

    response = client.post(
        reverse("billing:account_edit", args=[account.pk]),
        {
            "code": "103",
            "name": "Credit Union Checking",
            "type": "asset",
            "is_cash": "on",
            "is_active": "on",
        },
    )
    assert response.status_code == 302
    account.refresh_from_db()
    assert account.name == "Credit Union Checking"


def test_system_account_type_is_locked_in_form(client, treasurer):
    receivables = Account.objects.get(system_role=Account.Role.MEMBER_RECEIVABLES)
    client.force_login(treasurer)
    client.post(
        reverse("billing:account_edit", args=[receivables.pk]),
        {"code": "120", "name": "Receivables", "type": "liability", "is_active": ""},
    )
    receivables.refresh_from_db()
    assert receivables.type == Account.Type.ASSET
    assert receivables.is_active
    assert receivables.name == "Receivables"


def test_undeposited_funds_stays_a_cash_account(client, treasurer):
    funds = Account.objects.get(system_role=Account.Role.UNDEPOSITED_FUNDS)
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:account_edit", args=[funds.pk]),
        {"code": funds.code, "name": "Deposits to make", "description": ""},
    )
    assert response.status_code == 302
    funds.refresh_from_db()
    assert funds.is_cash
    assert funds.name == "Deposits to make"

    # Other edit paths, such as Django admin, hit the model rule.
    funds.is_cash = False
    with pytest.raises(ValidationError, match="must stay a cash account"):
        funds.save()


def test_club_finances_nav_for_treasurer_only(client, member, treasurer, club_books):
    client.force_login(treasurer)
    content = client.get("/").content.decode()
    assert 'id="clubFinancesDropdown"' in content
    assert reverse("billing:club_ledger") in content

    client.force_login(member)
    assert 'id="clubFinancesDropdown"' not in client.get("/").content.decode()


def test_club_finances_nav_hidden_when_disabled(client, treasurer, club_books):
    club_books.club_accounting_enabled = False
    club_books.save(update_fields=["club_accounting_enabled"])
    client.force_login(treasurer)
    assert 'id="clubFinancesDropdown"' not in client.get("/").content.decode()


def go_live_post(**extra):
    checking = Account.objects.get(code="110")
    data = {
        "start_date": (get_club_today() - timedelta(days=1)).isoformat(),
        "banks-TOTAL_FORMS": "2",
        "banks-INITIAL_FORMS": "1",
        "banks-MIN_NUM_FORMS": "0",
        "banks-MAX_NUM_FORMS": "1000",
        "banks-0-account": str(checking.pk),
        "banks-0-name": "Wells Fargo Checking",
        "banks-0-amount": "5000.00",
        "banks-1-account": "",
        "banks-1-name": "",
        "banks-1-amount": "",
    }
    data.update(extra)
    return data


@pytest.mark.parametrize(
    "name",
    (
        "billing:record_expense",
        "billing:record_member_expense",
        "billing:record_member_reimbursement",
        "billing:record_income",
        "billing:cash_transfer",
        "billing:general_journal",
    ),
)
def test_entry_pages_send_treasurer_to_setup_first(client, treasurer, name):
    client.force_login(treasurer)
    response = client.get(reverse(name), follow=True)
    assert response.redirect_chain == [(reverse("billing:go_live"), 302)]
    assert "Finish Finances Setup" in response.content.decode()


def test_go_live_page_posts_opening_entry(client, treasurer, club_books):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:go_live"),
        go_live_post(
            **{"banks-1-name": "Credit Union Savings", "banks-1-amount": "250"}
        ),
    )
    entry = JournalEntry.objects.get(source=JournalEntry.Source.OPENING)
    assert response.status_code == 302
    assert response["Location"] == reverse("billing:journal_detail", args=[entry.pk])
    assert Account.objects.get(code="110").name == "Wells Fargo Checking"
    assert account_balance(Account.objects.get(code="111")) == 250
    general_fund = Account.objects.get(system_role=Account.Role.GENERAL_FUND)
    assert account_balance(general_fund) == 5250


def test_go_live_page_requires_name_for_new_account(client, treasurer):
    client.force_login(treasurer)
    response = client.post(
        reverse("billing:go_live"), go_live_post(**{"banks-1-amount": "10"})
    )
    assert response.status_code == 200
    assert "Name the new bank account." in response.content.decode()
    assert not JournalEntry.objects.exists()


def test_go_live_page_locked_after_other_entries(client, treasurer):
    client.force_login(treasurer)
    client.post(reverse("billing:go_live"), go_live_post())
    expense(treasurer, Account.objects.get(code="110"))

    response = client.get(reverse("billing:go_live"))
    assert "can no longer be changed here" in response.content.decode()
    response = client.post(reverse("billing:go_live"), go_live_post())
    assert response.status_code == 200
    assert JournalEntry.objects.filter(source=JournalEntry.Source.OPENING).count() == 1


def test_record_member_expense_posts_both_sides(client, treasurer, member):
    client.force_login(treasurer)
    client.post(
        reverse("billing:go_live"),
        go_live_post(start_date=get_club_today().isoformat()),
    )
    response = client.post(
        reverse("billing:record_member_expense"),
        {
            "date": get_club_today().isoformat(),
            "member": member.pk,
            "expense_account": Account.objects.get(code="500").pk,
            "amount": "700.00",
            "memo": "Field rent paid in cash to landowner",
        },
    )
    entry = JournalEntry.objects.get(source=JournalEntry.Source.MEMBER_POSTING)
    assert response.status_code == 302
    assert response["Location"] == reverse("billing:journal_detail", args=[entry.pk])
    assert entry.member_entry.ledger.member == member


def _start_books_today(client):
    client.post(
        reverse("billing:go_live"),
        go_live_post(start_date=get_club_today().isoformat()),
    )


def _reimbursement_post(member, amount, **extra):
    return {
        "date": get_club_today().isoformat(),
        "member": member.pk,
        "amount": amount,
        "paid_from": Account.objects.get(code="110").pk,
        "memo": "Refund of unused credit",
        **extra,
    }


def test_record_member_reimbursement_posts_both_sides(client, treasurer, member):
    client.force_login(treasurer)
    _start_books_today(client)
    post_manual_credit(
        member=member,
        actor=treasurer,
        amount="80",
        effective_date=get_club_today(),
        description="Overpaid dues",
        reason="Test",
    )

    response = client.post(
        reverse("billing:record_member_reimbursement"),
        _reimbursement_post(member, "80.00"),
    )

    entry = JournalEntry.objects.get(member_entry__kind="reimbursement")
    assert response.status_code == 302
    assert response["Location"] == reverse("billing:journal_detail", args=[entry.pk])
    assert get_balance(entry.member_entry.ledger) == 0
    assert account_balance(Account.objects.get(code="110")) == Decimal("4920.00")


def test_member_reimbursement_warns_before_member_owes(client, treasurer, member):
    client.force_login(treasurer)
    _start_books_today(client)
    url = reverse("billing:record_member_reimbursement")
    assert "Post it anyway" not in client.get(url).content.decode()

    response = client.post(url, _reimbursement_post(member, "30.00"))

    content = response.content.decode()
    assert response.status_code == 200
    assert "leaves them owing the club $30.00" in content
    assert 'type="checkbox" name="confirm_overdraw"' in content
    assert "Post it anyway" in content
    assert not JournalEntry.objects.filter(member_entry__isnull=False).exists()

    response = client.post(
        url, _reimbursement_post(member, "30.00", confirm_overdraw="on")
    )

    entry = JournalEntry.objects.get(member_entry__kind="reimbursement")
    assert response.status_code == 302
    assert get_balance(entry.member_entry.ledger) == Decimal("30.00")


def test_member_ledger_links_to_prefilled_reimbursement(client, treasurer, member):
    client.force_login(treasurer)
    _start_books_today(client)
    post_manual_credit(
        member=member,
        actor=treasurer,
        amount="45",
        effective_date=get_club_today(),
        description="Overpaid dues",
        reason="Test",
    )
    url = reverse("billing:record_member_reimbursement")
    link = f"{url}?member={member.pk}"

    ledger_page = client.get(reverse("billing:ledger_detail", args=[member.pk]))
    assert link in ledger_page.content.decode()

    form = client.get(link).context["form"]
    assert form.initial == {"member": member.pk, "amount": Decimal("45.00")}
    assert client.get(f"{url}?member=nope").context["form"].initial == {}
