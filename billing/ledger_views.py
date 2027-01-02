"""Treasurer views for the double-entry club books (Club Finances menu)."""

import csv
from datetime import date
from decimal import Decimal
from functools import wraps
from typing import cast

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from billing.decorators import (
    billing_app_required,
    club_accounting_required,
    treasurer_required,
)
from billing.ledger_forms import (
    AccountForm,
    BankBalanceFormSet,
    ClubLedgerFilterForm,
    ExpenseForm,
    GoLiveForm,
    IncomeForm,
    JournalHeaderForm,
    JournalLineFormSet,
    MemberPaidExpenseForm,
    MemberReimbursementForm,
    MemberTransferForm,
    ReverseJournalForm,
    TransferForm,
)
from billing.ledger_services import (
    BOOKS_NOT_STARTED,
    BankBalance,
    Line,
    account_balance,
    account_balances,
    account_register,
    active_opening_entry,
    bank_accounts,
    books_start_date,
    close_year,
    go_live,
    go_live_locked,
    next_year_close,
    post_cash_transfer,
    post_expense,
    post_income,
    post_journal_entry,
    post_member_paid_expense,
    post_member_reimbursement,
    post_member_transfer,
    reverse_journal_entry,
    verify_books,
)
from billing.models import Account, JournalEntry, JournalLine, Ledger
from billing.periods import is_period_closed
from billing.services import get_balance, member_label
from members.models import Member
from siteconfig.timezone_utils import get_club_today
from utils.csv import sanitize_csv_cell

ENTRIES_PER_PAGE = 50


def club_books_view(view_func):
    """Apply the billing, treasurer, and club-accounting gates in order."""
    return billing_app_required(treasurer_required(club_accounting_required(view_func)))


def books_started_required(view_func):
    """Send the treasurer to Finances Setup until the books have an opening entry."""

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if active_opening_entry() is None:
            messages.info(request, BOOKS_NOT_STARTED)
            return redirect("billing:go_live")
        return view_func(request, *args, **kwargs)

    return wrapper


def _year_start():
    return date(get_club_today().year, 1, 1)


def _filtered_entries(request):
    form = ClubLedgerFilterForm(request.GET or None)
    entries = JournalEntry.objects.all()
    filters = {}
    if form.is_valid():
        filters = form.cleaned_data
        if filters.get("start"):
            entries = entries.filter(date__gte=filters["start"])
        if filters.get("end"):
            entries = entries.filter(date__lte=filters["end"])
        if filters.get("account"):
            entries = entries.filter(lines__account=filters["account"])
        if filters.get("source"):
            entries = entries.filter(source=filters["source"])
        if filters.get("q"):
            query = filters["q"]
            entries = entries.filter(
                Q(memo__icontains=query)
                | Q(payee__icontains=query)
                | Q(reference__icontains=query)
            )
    entries = entries.distinct().select_related(
        "created_by", "reverses", "reversal", "member_entry"
    )
    entries = entries.prefetch_related(
        Prefetch(
            "lines",
            queryset=JournalLine.objects.select_related("account", "member").order_by(
                "-debit", "id"
            ),
        )
    )
    return form, entries


@club_books_view
def club_ledger(request):
    form, entries = _filtered_entries(request)
    page = Paginator(
        entries.order_by("-date", "-created_at", "-id"), ENTRIES_PER_PAGE
    ).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request,
        "billing/books/club_ledger.html",
        {
            "form": form,
            "page": page,
            "querystring": query.urlencode(),
            "cash_rows": [row for row in account_balances() if row["account"].is_cash],
            "problems": verify_books(),
            "needs_go_live": active_opening_entry() is None and not go_live_locked(),
        },
    )


@club_books_view
def club_ledger_csv(request):
    form, entries = _filtered_entries(request)
    if form.errors:
        return _back_to_filter(request, reverse("billing:club_ledger"))
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="club_ledger.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Date",
            "Entry",
            "Source",
            "Description",
            "Payee",
            "Reference",
            "Account Code",
            "Account",
            "Member",
            "Debit",
            "Credit",
            "Line Memo",
            "Created By",
            "Internal Note",
        ]
    )
    for entry in entries.order_by("date", "created_at", "id"):
        for line in entry.lines.all():
            member = line.member
            writer.writerow(
                [
                    entry.date.isoformat(),
                    entry.pk,
                    entry.get_source_display(),
                    sanitize_csv_cell(entry.memo),
                    sanitize_csv_cell(entry.payee),
                    sanitize_csv_cell(entry.reference),
                    sanitize_csv_cell(line.account.code),
                    sanitize_csv_cell(line.account.name),
                    sanitize_csv_cell(member_label(member) if member else ""),
                    f"{line.debit:.2f}" if line.debit else "",
                    f"{line.credit:.2f}" if line.credit else "",
                    sanitize_csv_cell(line.memo),
                    sanitize_csv_cell(member_label(entry.created_by)),
                    sanitize_csv_cell(entry.internal_note),
                ]
            )
    return response


def _back_to_filter(request, url):
    """Send an export with bad filters back to the page that shows the errors."""
    redirect_url = f"{url}?{request.GET.urlencode()}"
    if not url_has_allowed_host_and_scheme(
        redirect_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(url)
    return redirect(redirect_url)


def _register_range(request):
    if not request.GET:
        start = _year_start()
        return ClubLedgerFilterForm(initial={"start": start}), start, None
    form = ClubLedgerFilterForm(request.GET)
    if not form.is_valid():
        return form, None, None
    return form, form.cleaned_data.get("start"), form.cleaned_data.get("end")


@club_books_view
def account_register_view(request, account_id):
    account = get_object_or_404(Account, pk=account_id)
    form, start, end = _register_range(request)
    register = account_register(account, start=start, end=end)
    return render(
        request,
        "billing/books/account_register.html",
        {
            "account": account,
            "form": form,
            "start": start,
            "end": end,
            "register": register,
            "rows": list(reversed(register["rows"])),
        },
    )


@club_books_view
def account_register_csv(request, account_id):
    account = get_object_or_404(Account, pk=account_id)
    form, start, end = _register_range(request)
    if form.errors:
        return _back_to_filter(
            request, reverse("billing:account_register", args=[account.pk])
        )
    register = account_register(account, start=start, end=end)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="account_{account.code}_register.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(
        [
            "Date",
            "Entry",
            "Description",
            "Payee",
            "Other Accounts",
            "Increase",
            "Decrease",
            "Balance",
        ]
    )
    writer.writerow(
        [
            start.isoformat() if start else "",
            "",
            "Opening balance",
            "",
            "",
            "",
            "",
            f"{register['opening_balance']:.2f}",
        ]
    )
    for row in register["rows"]:
        entry = row["entry"]
        writer.writerow(
            [
                entry.date.isoformat(),
                entry.pk,
                sanitize_csv_cell(entry.memo),
                sanitize_csv_cell(entry.payee),
                sanitize_csv_cell("; ".join(row["other_accounts"])),
                f"{row['increase']:.2f}" if row["increase"] else "",
                f"{row['decrease']:.2f}" if row["decrease"] else "",
                f"{row['balance']:.2f}",
            ]
        )
    return response


@club_books_view
def chart_of_accounts(request):
    rows = account_balances()
    groups = []
    for account_type, label in Account.Type.choices:
        type_rows = [row for row in rows if row["account"].type == account_type]
        groups.append(
            {
                "label": label,
                "rows": type_rows,
                "total": sum((row["balance"] for row in type_rows), 0),
            }
        )
    return render(
        request,
        "billing/books/chart_of_accounts.html",
        {
            "groups": groups,
            "problems": verify_books(),
            "start_date": books_start_date(),
        },
    )


@club_books_view
def account_edit(request, account_id=None):
    account = get_object_or_404(Account, pk=account_id) if account_id else None
    form = AccountForm(request.POST or None, instance=account)
    if request.method == "POST" and form.is_valid():
        try:
            saved = form.save()
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, f"Saved account {saved}.")
            return redirect("billing:chart_of_accounts")
    return render(
        request,
        "billing/books/account_form.html",
        {"form": form, "account": account},
    )


# Largest BigAutoField primary key: a bigger number can't be a member, so
# skip the lookup rather than rely on the database to find nothing.
MAX_PK = 2**63 - 1


def _reimbursement_initial(request):
    """Prefill the member, and their credit as the amount, from ``?member=``.

    The member ledger page links here this way.
    """
    try:
        member_id = int(request.GET.get("member", ""))
    except ValueError:  # Not a number, including digit-like "²".
        return {}
    if not 0 < member_id <= MAX_PK:
        return {}
    member = Member.objects.filter(pk=member_id).first()
    if member is None:
        return {}
    initial = {"member": member.pk}
    ledger = Ledger.objects.filter(member=member).first()
    balance = get_balance(ledger) if ledger else Decimal("0")
    if balance < 0:
        initial["amount"] = -balance
    return initial


def _without_confirmation(data):
    """Form data minus the overdraw warning's own fields."""
    return {
        k: v for k, v in data.items() if k not in {"confirm_overdraw", "overdraw_token"}
    }


ENTRY_FORMS = {
    "expense": {
        "form": ExpenseForm,
        "title": "Expense paid by club",
        "help": "Money the club paid out of its own accounts, such as field rent or a maintenance invoice.",
        "post": lambda actor, data: post_expense(actor=actor, **data),
    },
    "member_expense": {
        "form": MemberPaidExpenseForm,
        "title": "Expense paid by member",
        "help": (
            "Direct account reimbursements for out-of-pocket member expenses on "
            "behalf of the Club"
        ),
        "post": lambda actor, data: post_member_paid_expense(actor=actor, **data),
    },
    "member_reimbursement": {
        "form": MemberReimbursementForm,
        "title": "Reimburse a member",
        "help": (
            "Cash paid back directly to a club member from their account balance."
        ),
        "initial": _reimbursement_initial,
        "post": lambda actor, data: post_member_reimbursement(
            actor=actor, **_without_confirmation(data)
        ),
    },
    "member_transfer": {
        "form": MemberTransferForm,
        "title": "Transfer between members",
        "help": (
            "Move money from one member's account balance to another's. No cash "
            "moves, and the club's income and expenses don't change."
        ),
        "post": lambda actor, data: post_member_transfer(
            actor=actor, **_without_confirmation(data)
        ),
    },
    "income": {
        "form": IncomeForm,
        "title": "Record income",
        "help": "Money the club received that is not a member payment, such as a donation.",
        "post": lambda actor, data: post_income(actor=actor, **data),
    },
    "transfer": {
        "form": TransferForm,
        "title": "Transfer between accounts",
        "help": "Move money between bank or cash accounts.",
        "post": lambda actor, data: post_cash_transfer(actor=actor, **data),
    },
}


def _record_entry(request, kind):
    config = ENTRY_FORMS[kind]
    initial = config["initial"](request) if "initial" in config else {}
    form = config["form"](request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            entry = config["post"](request.user, form.cleaned_data)
        except ValidationError as exc:
            form.add_post_error(exc)
        else:
            messages.success(request, f"Posted journal entry #{entry.pk}.")
            return redirect("billing:journal_detail", entry_id=entry.pk)
    return render(
        request,
        "billing/books/entry_form.html",
        {
            "form": form,
            "title": config["title"],
            "help": config["help"],
            "has_cash_accounts": Account.objects.filter(
                is_cash=True, is_active=True
            ).exists(),
        },
    )


@club_books_view
@books_started_required
def record_expense(request):
    return _record_entry(request, "expense")


@club_books_view
@books_started_required
def record_member_expense(request):
    return _record_entry(request, "member_expense")


@club_books_view
@books_started_required
def record_member_reimbursement(request):
    return _record_entry(request, "member_reimbursement")


@club_books_view
@books_started_required
def record_member_transfer(request):
    return _record_entry(request, "member_transfer")


@club_books_view
@books_started_required
def record_income(request):
    return _record_entry(request, "income")


@club_books_view
@books_started_required
def cash_transfer(request):
    return _record_entry(request, "transfer")


@club_books_view
@books_started_required
def general_journal(request):
    header = JournalHeaderForm(request.POST or None)
    formset = JournalLineFormSet(request.POST or None, prefix="lines")
    if request.method == "POST" and header.is_valid() and formset.is_valid():
        data = header.cleaned_data
        lines = [
            Line(
                account=line["account"],
                debit=cast(Decimal | None, line.get("debit")) or Decimal("0"),
                credit=cast(Decimal | None, line.get("credit")) or Decimal("0"),
                memo=line.get("memo", ""),
            )
            for line in formset.filled_lines()
        ]
        try:
            entry = post_journal_entry(actor=request.user, lines=lines, **data)
        except ValidationError as exc:
            header.add_error(None, exc.messages)
        else:
            messages.success(request, f"Posted journal entry #{entry.pk}.")
            return redirect("billing:journal_detail", entry_id=entry.pk)
    return render(
        request,
        "billing/books/general_journal.html",
        {"form": header, "formset": formset},
    )


@club_books_view
def go_live_setup(request):
    opening = active_opening_entry()
    if go_live_locked():
        return render(
            request,
            "billing/books/go_live.html",
            {"locked": True, "opening": opening, "start_date": books_start_date()},
        )
    opening_amounts = {}
    if opening:
        for line in opening.lines.all():
            opening_amounts[line.account_id] = line.debit - line.credit
    initial = [
        {
            "account": account,
            "name": account.name,
            "amount": opening_amounts.get(account.pk),
        }
        for account in bank_accounts().order_by("code")
    ]
    form = GoLiveForm(
        request.POST or None,
        initial={"start_date": opening.date} if opening else None,
    )
    formset = BankBalanceFormSet(request.POST or None, initial=initial, prefix="banks")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        rows = [
            BankBalance(
                account=data.get("account"),
                name=data.get("name", ""),
                amount=cast(Decimal | None, data.get("amount")) or Decimal("0"),
            )
            for data in formset.cleaned_data
            if data.get("account") or data.get("name") or data.get("amount")
        ]
        try:
            entry = go_live(
                actor=request.user,
                start_date=form.cleaned_data["start_date"],
                rows=rows,
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(
                request,
                f"The books start on {entry.date:%Y-%m-%d}. "
                f"Posted opening entry #{entry.pk}.",
            )
            return redirect("billing:journal_detail", entry_id=entry.pk)
    return render(
        request,
        "billing/books/go_live.html",
        {"form": form, "formset": formset, "opening": opening, "locked": False},
    )


def _open_earlier_periods(year):
    """First days of the months before December that still accept entries.

    December is meant to stay open until the year is closed.
    """
    start = books_start_date()
    months = (date(year, month, 1) for month in range(1, 12))
    return [
        month
        for month in months
        if (month.year, month.month) >= (start.year, start.month)
        and not is_period_closed(month)
    ]


@club_books_view
@books_started_required
def close_year_view(request):
    """Preview the closing entry for the oldest unclosed year, and post it."""
    if request.method == "POST":
        try:
            year = int(request.POST.get("year", ""))
        except ValueError:
            messages.error(request, "Choose a year to close.")
            return redirect("billing:close_year")
        try:
            entry = close_year(actor=request.user, year=year)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("billing:close_year")
        message = f"{year} is closed. Posted journal entry #{entry.pk}."
        if not is_period_closed(entry.date):
            message = format_html(
                '{} Next, <a class="alert-link" href="{}?year={}&amp;month=12">close '
                "December's billing period</a> so no more entries can be added to it.",
                message,
                reverse("billing:period_list"),
                year,
            )
        messages.success(request, message)
        return redirect("billing:journal_detail", entry_id=entry.pk)

    close = next_year_close()
    context = {"close": close, "current_year": get_club_today().year}
    if close:
        fund = Account.objects.get(system_role=Account.Role.GENERAL_FUND)
        fund_before = account_balance(fund, as_of=close.date)
        context.update(
            {
                "total": sum(line.debit for line in close.lines),
                "fund_before": fund_before,
                "fund_after": fund_before + close.surplus,
                "open_periods": _open_earlier_periods(close.year),
            }
        )
    return render(request, "billing/books/close_year.html", context)


@club_books_view
def journal_detail(request, entry_id):
    entry = get_object_or_404(
        JournalEntry.objects.select_related(
            "created_by",
            "reverses",
            "member_entry__ledger__member",
            "counterpart_entry__ledger__member",
        ),
        pk=entry_id,
    )
    lines = entry.lines.select_related("account", "member").order_by("-debit", "id")
    reversal = getattr(entry, "reversal", None)
    can_reverse = (
        reversal is None
        and entry.source in (JournalEntry.Source.MANUAL, JournalEntry.Source.CLOSING)
        and entry.member_entry_id is None
    )
    return render(
        request,
        "billing/books/journal_detail.html",
        {
            "heading": f"Journal entry #{entry.pk}",
            "entry": entry,
            "lines": lines,
            "reversal": reversal,
            "can_reverse": can_reverse,
            "is_closing": entry.source == JournalEntry.Source.CLOSING,
            "reverse_form": ReverseJournalForm(),
        },
    )


@require_POST
@club_books_view
def journal_reverse(request, entry_id):
    entry = get_object_or_404(JournalEntry, pk=entry_id)
    form = ReverseJournalForm(request.POST)
    if not form.is_valid():
        messages.error(request, "A reversal date and reason are required.")
        return redirect("billing:journal_detail", entry_id=entry.pk)
    try:
        reversal = reverse_journal_entry(
            entry=entry,
            actor=request.user,
            date=form.cleaned_data["date"],
            reason=form.cleaned_data["reason"],
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
        return redirect("billing:journal_detail", entry_id=entry.pk)
    messages.success(request, f"Posted reversal #{reversal.pk}.")
    return redirect("billing:journal_detail", entry_id=reversal.pk)
