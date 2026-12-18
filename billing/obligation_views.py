"""Club Obligations: a checklist of recurring club paperwork with reminders."""

from functools import wraps

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from billing.decorators import billing_app_required
from billing.models import ClubObligation
from billing.obligation_forms import ClubObligationForm, ObligationCompletionForm
from billing.obligations import (
    STATUS_LABELS,
    Status,
    can_manage_obligations,
    can_view_obligation,
    interval_label,
    obligation_status,
    record_completion,
    reset_reminders,
    visible_obligations,
)
from members.decorators import active_member_required
from siteconfig.timezone_utils import get_club_today

STATUS_ORDER = (Status.OVERDUE, Status.DUE_SOON, Status.ON_TRACK)


def obligations_view(view_func):
    """Billing must be on, and the visitor must be a signed-in active member."""
    return billing_app_required(active_member_required(view_func))


def _forbidden(request):
    return render(request, "403.html", status=403)


def manager_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not can_manage_obligations(request.user):
            return _forbidden(request)
        return view_func(request, *args, **kwargs)

    return wrapper


def _decorate(obligation, today):
    obligation.status = obligation_status(obligation, today)
    obligation.status_label = STATUS_LABELS[obligation.status]
    obligation.days_until = (obligation.next_due_date - today).days
    obligation.days_late = -obligation.days_until
    obligation.interval = interval_label(obligation.interval_months)
    return obligation


@obligations_view
def obligation_list(request):
    can_manage = can_manage_obligations(request.user)
    obligations = list(visible_obligations(request.user))
    if not can_manage and not obligations:
        return _forbidden(request)
    today = get_club_today()
    active = [_decorate(o, today) for o in obligations if o.is_active]
    inactive = [_decorate(o, today) for o in obligations if not o.is_active]
    counts = {
        status: sum(1 for o in active if o.status == status) for status in STATUS_ORDER
    }
    return render(
        request,
        "billing/obligations/obligation_list.html",
        {
            "active": active,
            "inactive": inactive,
            "counts": counts,
            "can_manage": can_manage,
            "today": today,
        },
    )


def _visible_or_404(request, obligation_id):
    obligation = get_object_or_404(
        ClubObligation.objects.select_related("responsible"), pk=obligation_id
    )
    return obligation, can_view_obligation(request.user, obligation)


@obligations_view
def obligation_detail(request, obligation_id):
    obligation, allowed = _visible_or_404(request, obligation_id)
    if not allowed:
        return _forbidden(request)
    form = ObligationCompletionForm(user=request.user, obligation=obligation)
    return _render_detail(request, obligation, form)


def _render_detail(request, obligation, form, status=200):
    _decorate(obligation, get_club_today())
    completions = obligation.completions.select_related(
        "completed_by", "recorded_by"
    ).all()
    return render(
        request,
        "billing/obligations/obligation_detail.html",
        {
            "obligation": obligation,
            "completions": completions,
            "form": form,
            "can_manage": can_manage_obligations(request.user),
        },
        status=status,
    )


@require_POST
@obligations_view
def obligation_complete(request, obligation_id):
    obligation, allowed = _visible_or_404(request, obligation_id)
    if not allowed:
        return _forbidden(request)
    form = ObligationCompletionForm(
        request.POST, user=request.user, obligation=obligation
    )
    if not form.is_valid():
        return _render_detail(request, obligation, form, status=400)
    data = form.cleaned_data
    try:
        record_completion(
            obligation,
            expected_due_date=data["due_date"],
            completed_on=data["completed_on"],
            completed_by=data["completed_by"],
            amount_paid=data["amount_paid"],
            confirmation=data["confirmation"],
            document_link=data["document_link"],
            notes=data["notes"],
            recorded_by=request.user,
        )
    except ValidationError as error:
        messages.info(request, error.messages[0])
        return redirect("billing:obligation_detail", obligation_id=obligation.pk)
    obligation.refresh_from_db()
    if obligation.is_active:
        messages.success(
            request,
            f"Recorded. {obligation.name} is next due "
            f"{obligation.next_due_date:%B %-d, %Y}.",
        )
    else:
        messages.success(request, f"Recorded. {obligation.name} is complete.")
    return redirect("billing:obligation_detail", obligation_id=obligation.pk)


@obligations_view
@manager_required
def obligation_edit(request, obligation_id=None):
    obligation = (
        get_object_or_404(ClubObligation, pk=obligation_id) if obligation_id else None
    )
    form = ClubObligationForm(request.POST or None, instance=obligation)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        if not saved.pk:
            saved.created_by = request.user
        elif {"next_due_date", "reminder_days", "is_active"} & set(form.changed_data):
            # A new schedule starts its reminders over.
            reset_reminders(saved)
        saved.save()
        messages.success(request, f"Saved {saved.name}.")
        return redirect("billing:obligation_detail", obligation_id=saved.pk)
    return render(
        request,
        "billing/obligations/obligation_form.html",
        {"form": form, "obligation": obligation},
    )
