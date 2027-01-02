"""Treasurer views for member billing: ledgers, statements, billing periods.

Every view here requires the billing app to be enabled and
``has_billing_access``. The views validate forms and hand writes to
``billing.services`` and ``billing.periods``, showing any ``ValidationError``
to the user as a message or form error.

Reversing an entry from here dates the reversal on the original entry's
effective date, and a guest remittance is dated with the club's current date.

``treasurer_required`` is defined in this module; ``billing.decorators`` has
one of the same name that ``billing.ledger_views`` uses. Club books views are
in ``billing.ledger_views`` and obligations in ``billing.obligation_views``.
"""

import csv
from datetime import date
from functools import wraps

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from billing.decorators import billing_app_required
from billing.forms import (
    GuestRemittanceForm,
    ManualEntryForm,
    OpeningBalanceOverrideForm,
    ReverseEntryForm,
)
from billing.ledger_forms import MemberReimbursementForm
from billing.ledger_services import (
    active_closing_entry,
    lock_books,
    member_books_live,
    year_needs_closing,
)
from billing.models import BillingPeriod, Ledger, LedgerEntry
from billing.periods import (
    close_period,
    is_period_closed,
    reopen_period,
    unresolved_split_requests_for_period,
)
from billing.permissions import has_billing_access
from billing.services import (
    get_balance,
    get_statement_rows,
    member_label,
    override_opening_balance,
    post_manual_charge,
    post_manual_credit,
    post_manual_payment,
    post_opening_balance,
    remit_guest_payment,
    reverse_manual_entry,
)
from logsheet.permissions import has_logsheet_finance_access
from members.models import Member
from utils.csv import sanitize_csv_cell


def treasurer_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not has_billing_access(request.user):
            return HttpResponseForbidden(
                "Billing management permission (billing.can_manage_billing) is required."
            )
        return view_func(request, *args, **kwargs)

    return wrapper


@billing_app_required
@treasurer_required
def ledger_list(request):
    query = request.GET.get("q", "").strip()
    members = Member.objects.all().order_by("last_name", "first_name", "username")
    if query:
        members = members.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
        )

    rows = []
    ledgers = (
        Ledger.objects.filter(member__in=members)
        .select_related("member")
        .annotate(
            running_balance=Coalesce(
                Sum(
                    Case(
                        When(
                            entries__effect=LedgerEntry.Effect.CREDIT,
                            then=-F("entries__amount"),
                        ),
                        default=F("entries__amount"),
                        output_field=DecimalField(max_digits=12, decimal_places=2),
                    )
                ),
                Value(0),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            )
        )
    )
    ledger_by_member = {ledger.member_id: ledger for ledger in ledgers}
    for member in members:
        ledger = ledger_by_member.get(member.pk)
        rows.append(
            {
                "member": member,
                "balance": ledger.running_balance if ledger else 0,
            }
        )
    return render(request, "billing/ledger_list.html", {"rows": rows, "query": query})


@require_POST
@billing_app_required
@treasurer_required
def close_billing_period(request):
    """Close a month, but ask first if it's December of a year not closed yet."""
    reason = request.POST.get("reason", "")
    try:
        year = int(request.POST.get("year", ""))
        month = int(request.POST.get("month", ""))
        first_day = date(year, month, 1)
        with transaction.atomic():
            # Nothing can post between checking the year and closing the month.
            lock_books()
            ask_first = (
                month == 12
                and bool(reason.strip())
                and "confirm_unclosed_year" not in request.POST
                and not is_period_closed(first_day)
                and year_needs_closing(year)
            )
            if not ask_first:
                close_period(year=year, month=month, actor=request.user, reason=reason)
    except (TypeError, ValueError, ValidationError) as exc:
        messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        return redirect("billing:period_list")
    if ask_first:
        from siteconfig.timezone_utils import get_club_today

        return _render_period_list(
            request,
            period_form={"year": year, "month": month, "reason": reason},
            unclosed_year=year,
            year_over=year < get_club_today().year,
            closed_before=active_closing_entry(year) is not None,
        )
    messages.success(request, f"Closed billing period {year}-{month:02d}.")
    return redirect("billing:period_list")


@require_POST
@billing_app_required
@treasurer_required
def reopen_billing_period(request, period_id):
    period = get_object_or_404(BillingPeriod, pk=period_id)
    try:
        reopen_period(
            period=period, actor=request.user, reason=request.POST.get("reason", "")
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request, f"Reopened billing period {period.year}-{period.month:02d}."
        )
    return redirect("billing:period_list")


@billing_app_required
@treasurer_required
def billing_period_list(request):
    today = date.today()
    return _render_period_list(
        request,
        period_form={
            "year": request.GET.get("year", today.year),
            "month": request.GET.get("month", today.month),
        },
    )


def _render_period_list(request, **extra):
    periods = list(BillingPeriod.objects.prefetch_related("events__actor"))
    totals_by_month = _billing_period_totals_by_month() if periods else {}
    for period in periods:
        period.closed_now = is_period_closed(date(period.year, period.month, 1))
        totals = totals_by_month.get(
            (period.year, period.month), {"debit_total": 0, "credit_total": 0}
        )
        period.debit_total = totals["debit_total"]
        period.credit_total = totals["credit_total"]
    can_review_split_requests = has_logsheet_finance_access(request.user)
    split_requests = []
    if can_review_split_requests:
        from logsheet.models import FlightSplitRequest

        split_requests = (
            FlightSplitRequest.objects.filter(
                status__in=(
                    FlightSplitRequest.Status.PENDING,
                    FlightSplitRequest.Status.LOCKED,
                ),
                expires_at__gt=timezone.now(),
            )
            .select_related("flight__logsheet", "requester", "requested_member")
            .order_by("flight__logsheet__log_date", "created_at")
        )
    return render(
        request,
        "billing/period_list.html",
        {
            "periods": periods,
            "split_requests": split_requests,
            "can_review_split_requests": can_review_split_requests,
            **extra,
        },
    )


def _billing_period_entries(period):
    return LedgerEntry.objects.filter(
        effective_date__year=period.year,
        effective_date__month=period.month,
    )


def _billing_period_totals(period):
    amount_field = DecimalField(max_digits=12, decimal_places=2)
    return _billing_period_entries(period).aggregate(
        debit_total=Coalesce(
            Sum("amount", filter=Q(effect=LedgerEntry.Effect.DEBIT)),
            Value(0, output_field=amount_field),
            output_field=amount_field,
        ),
        credit_total=Coalesce(
            Sum("amount", filter=Q(effect=LedgerEntry.Effect.CREDIT)),
            Value(0, output_field=amount_field),
            output_field=amount_field,
        ),
    )


def _billing_period_totals_by_month():
    amount_field = DecimalField(max_digits=12, decimal_places=2)
    totals = LedgerEntry.objects.values(
        "effective_date__year", "effective_date__month"
    ).annotate(
        debit_total=Coalesce(
            Sum("amount", filter=Q(effect=LedgerEntry.Effect.DEBIT)),
            Value(0, output_field=amount_field),
            output_field=amount_field,
        ),
        credit_total=Coalesce(
            Sum("amount", filter=Q(effect=LedgerEntry.Effect.CREDIT)),
            Value(0, output_field=amount_field),
            output_field=amount_field,
        ),
    )
    return {
        (row["effective_date__year"], row["effective_date__month"]): row
        for row in totals
    }


@billing_app_required
@treasurer_required
def billing_period_detail(request, period_id):
    period = get_object_or_404(BillingPeriod, pk=period_id)
    can_review_split_requests = has_logsheet_finance_access(request.user)
    split_requests = []
    if can_review_split_requests:
        split_requests = (
            unresolved_split_requests_for_period(period.year, period.month)
            .select_related("flight", "requester", "requested_member")
            .order_by("created_at")
        )
    entries = (
        _billing_period_entries(period)
        .select_related("ledger__member", "created_by", "flight", "flight__split_with")
        .order_by("effective_date", "created_at", "id")
    )
    totals = _billing_period_totals(period)
    return render(
        request,
        "billing/period_detail.html",
        {
            "period": period,
            "closed_now": is_period_closed(date(period.year, period.month, 1)),
            "entries": entries,
            "split_requests": split_requests,
            "can_review_split_requests": can_review_split_requests,
            **totals,
            "net_change": totals["debit_total"] - totals["credit_total"],
        },
    )


def _reimbursable(member):
    """True if the reimbursement form would accept this member."""
    choices = MemberReimbursementForm().fields["member"].queryset
    return choices.filter(pk=member.pk).exists()


@billing_app_required
@treasurer_required
def ledger_detail(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    ledger = Ledger.objects.filter(member=member).first()
    statement_rows = list(reversed(get_statement_rows(ledger)))
    has_opening_balance = bool(
        ledger and ledger.entries.filter(kind=LedgerEntry.Kind.OPENING_BALANCE).exists()
    )
    # Initial Debit/Credit set the starting balance, so they are offered only
    # while the member's ledger is still empty.
    has_entries = bool(ledger and ledger.entries.exists())
    club_books = member_books_live()
    form = ManualEntryForm(
        request.POST or None,
        allow_initial_balance=not has_entries,
        club_books=club_books,
    )
    context = {
        "member": member,
        "ledger": ledger,
        "statement_rows": statement_rows,
        "form": form,
        "has_opening_balance": has_opening_balance,
        "override_form": OpeningBalanceOverrideForm(),
        "balance": get_balance(ledger) if ledger else 0,
        "remittance_form": GuestRemittanceForm() if club_books else None,
        "can_reimburse": club_books and _reimbursable(member),
    }

    if request.method == "POST":
        if not form.is_valid():
            return render(request, "billing/ledger_detail.html", context)
        data = form.cleaned_data
        common = {
            "member": member,
            "actor": request.user,
            "amount": data["amount"],
            "effective_date": data["effective_date"],
            "description": data["description"],
            "reason": data["reason"],
        }
        book_account = data.get("book_account")
        try:
            if data["kind"] == "manual_charge":
                post_manual_charge(book_account=book_account, **common)
            elif data["kind"] == "payment":
                post_manual_payment(book_account=book_account, **common)
            elif data["kind"] == "credit":
                post_manual_credit(book_account=book_account, **common)
            else:
                post_opening_balance(
                    effect=ManualEntryForm.INITIAL_BALANCE_EFFECTS[data["kind"]],
                    **common,
                )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, "Ledger entry posted.")
            return redirect("billing:ledger_detail", member_id=member.pk)

    return render(request, "billing/ledger_detail.html", context)


@require_POST
@billing_app_required
@treasurer_required
def override_opening_balance_view(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    form = OpeningBalanceOverrideForm(request.POST)
    if not form.is_valid():
        messages.error(request, "A complete opening-balance override is required.")
    else:
        try:
            override_opening_balance(
                member=member, actor=request.user, **form.cleaned_data
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, "Opening balance override posted.")
    return redirect("billing:ledger_detail", member_id=member.pk)


@billing_app_required
@treasurer_required
def ledger_detail_csv(request, member_id):
    """Export one member's ledger, including staff-only audit notes."""
    member = get_object_or_404(Member, pk=member_id)
    ledger = Ledger.objects.filter(member=member).first()

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="ledger_{member.pk}.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "Date",
            "Type",
            "Description",
            "Debit",
            "Credit",
            "Balance",
            "Created By",
            "Internal Note",
        ]
    )
    for row in get_statement_rows(ledger):
        entry = row["entry"]
        writer.writerow(
            [
                entry.effective_date.isoformat(),
                sanitize_csv_cell(entry.get_kind_display()),
                sanitize_csv_cell(entry.member_description),
                (
                    f"{entry.amount:.2f}"
                    if entry.effect == LedgerEntry.Effect.DEBIT
                    else ""
                ),
                (
                    f"{entry.amount:.2f}"
                    if entry.effect == LedgerEntry.Effect.CREDIT
                    else ""
                ),
                f"{row['running_balance']:.2f}",
                sanitize_csv_cell(member_label(entry.created_by)),
                sanitize_csv_cell(entry.internal_note),
            ]
        )
    return response


@require_POST
@billing_app_required
@treasurer_required
def reverse_entry(request, entry_id):
    entry = get_object_or_404(LedgerEntry, pk=entry_id)
    form = ReverseEntryForm(request.POST)
    if form.is_valid():
        try:
            reverse_manual_entry(
                entry=entry,
                actor=request.user,
                effective_date=entry.effective_date,
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, "Ledger entry reversed.")
    else:
        messages.error(request, "A reversal reason is required.")
    return redirect("billing:ledger_detail", member_id=entry.ledger.member_id)


@require_POST
@billing_app_required
@treasurer_required
def remit_guest_payment_entry(request, entry_id):
    entry = get_object_or_404(
        LedgerEntry,
        pk=entry_id,
        kind=LedgerEntry.Kind.GUEST_PAYMENT_PENDING,
    )
    form = GuestRemittanceForm(request.POST)
    if form.is_valid():
        try:
            from siteconfig.timezone_utils import get_club_today

            remit_guest_payment(
                entry=entry,
                actor=request.user,
                effective_date=get_club_today(),
                reference=form.cleaned_data["reference"],
                deposit_account=form.cleaned_data["deposit_account"],
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, "Guest payment remitted in full.")
    else:
        messages.error(request, "A valid remittance confirmation is required.")
    return redirect("billing:ledger_detail", member_id=entry.ledger.member_id)
