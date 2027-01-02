"""The Monthly Dues page: review who owes dues for a month, then charge them."""

from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode

from billing.decorators import billing_app_required, treasurer_required
from billing.dues import (
    charge_dues,
    dues_rows,
    members_without_amount,
    recent_months,
)
from billing.dues_forms import DuesMonthForm
from billing.periods import is_period_closed


def _reviewed(values):
    """Turn the ticked boxes' ``<member id>:<snapshot>`` values into a dict."""
    reviewed = {}
    for value in values:
        member_id, _, snapshot = value.partition(":")
        try:
            reviewed[int(member_id)] = snapshot
        except ValueError:
            raise ValidationError(
                "The list couldn't be read. Nothing was charged. Check it again."
            ) from None
    return reviewed


def _selection(request):
    """The form, month and account: defaults at first, no month if invalid."""
    if request.method == "POST":
        form = DuesMonthForm(request.POST)
    else:
        form = DuesMonthForm(request.GET if "month" in request.GET else None)
    if form.is_bound:
        if not form.is_valid():
            return form, None, None
        return form, form.cleaned_data["month"], form.cleaned_data.get("book_account")
    account = form.fields.get("book_account")
    month = form.fields["month"]
    return form, month.coerce(month.initial), account.initial if account else None


@billing_app_required
@treasurer_required
def monthly_dues(request):
    form, month, account = _selection(request)
    needs_account = "book_account" in form.fields and account is None
    ticked = None
    if request.method == "POST" and not month:
        form.add_error(None, "Nothing was charged. Check the choices below.")
    elif request.method == "POST":
        try:
            reviewed = _reviewed(request.POST.getlist("charge"))
            ticked = reviewed
            entries = charge_dues(
                actor=request.user,
                month=month,
                reviewed=reviewed,
                book_account=account,
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            total = sum(entry.amount for entry in entries)
            people = "1 member" if len(entries) == 1 else f"{len(entries)} members"
            where = f" to {account.name}" if account else ""
            messages.success(
                request,
                f"Charged {people} ${total:,.2f} in dues for {month:%B %Y}{where}.",
            )
            query = {"month": month.isoformat()}
            if account:
                query["book_account"] = account.pk
            return redirect(f"{reverse('billing:monthly_dues')}?{urlencode(query)}")

    closed = bool(month) and is_period_closed(month)
    rows = []
    if month:
        for row in dues_rows(month, account):
            if closed or needs_account or row.charged:
                tick = False
            elif ticked is None:
                tick = row.suggested
            else:
                # A row that changed has to be looked at and ticked again.
                tick = ticked.get(row.member.pk) == row.snapshot
            rows.append({"dues": row, "tick": tick})
    return render(
        request,
        "billing/monthly_dues.html",
        {
            "form": form,
            "month": month,
            "account": account,
            "needs_account": needs_account,
            "rows": rows,
            "to_charge": any(not row["dues"].charged for row in rows),
            "total": sum((r["dues"].amount for r in rows if r["tick"]), Decimal("0")),
            "closed": closed,
            "past_month": bool(month) and month < recent_months(1)[0],
            "without_amount": members_without_amount(),
        },
    )
