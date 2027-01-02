"""Billing period state: closing, reopening and the automatic cutoff.

A month is treated as closed when its ``BillingPeriod`` row has ``is_closed``
set, or, under an automatic close policy in ``SiteConfiguration``, once the
configured cutoff time has passed. ``is_period_closed`` answers both. A period
that has a reopen event is no longer treated as closed by the automatic
cutoff, and ``close_due_periods`` does not close it again.

``close_period`` and ``reopen_period`` record a ``BillingPeriodEvent`` when
they change the state. ``close_period`` refuses while the month still has
pending or locked flight split requests that have not expired.
``close_due_periods`` is what the ``close_billing_periods`` cron command runs.

``lock_period_for_date``, ``lock_period_for_correction`` and
``require_open_period`` take a row lock on the period with
``select_for_update``, so they must run inside a transaction.
``billing.ledger_services``, ``logsheet.services`` and ``logsheet.views``
use the first and ``billing.services`` all three. ``close_period`` takes the same lock, so
a close and a posting dated in that month take turns: the posting is either
committed before the period closes or refused.
"""

from calendar import monthrange
from datetime import date, datetime, time, timedelta

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from billing.models import BillingPeriod, BillingPeriodEvent
from billing.permissions import require_manual_transaction_access
from siteconfig.models import BillingPeriodClosePolicy, SiteConfiguration
from siteconfig.timezone_utils import get_club_now, get_club_tzinfo


class UnresolvedSplitRequestsError(ValidationError):
    pass


def unresolved_split_requests_for_period(year, month, now=None):
    FlightSplitRequest = apps.get_model("logsheet", "FlightSplitRequest")
    return FlightSplitRequest.objects.filter(
        flight__logsheet__log_date__year=year,
        flight__logsheet__log_date__month=month,
        status__in=(
            FlightSplitRequest.Status.PENDING,
            FlightSplitRequest.Status.LOCKED,
        ),
        expires_at__gt=now or timezone.now(),
    )


def can_member_resolve_split_request(split_request, now=None):
    """Allow an existing request through the automatic cutoff, but not a closed book."""
    from logsheet.models import FlightSplitRequest

    current_time = now or timezone.now()
    if (
        split_request.status != FlightSplitRequest.Status.PENDING
        or split_request.expires_at <= current_time
    ):
        return False
    log_date = split_request.flight.logsheet.log_date
    return not BillingPeriod.objects.filter(
        year=log_date.year, month=log_date.month, is_closed=True
    ).exists()


def close_month(year, month, offset):
    absolute_month = month + offset
    return year + (absolute_month - 1) // 12, (absolute_month - 1) % 12 + 1


def nth_weekday(year, month, weekday, occurrence):
    first_day = date(year, month, 1)
    day = 1 + (weekday - first_day.weekday()) % 7 + 7 * (occurrence - 1)
    last_day = monthrange(year, month)[1]
    # A requested fifth weekday falls back to that month's final occurrence.
    return date(year, month, day if day <= last_day else day - 7)


def automatic_close_at(year, month):
    config = SiteConfiguration.objects.only(
        "billing_period_close_policy",
        "billing_period_close_month_offset",
        "billing_period_close_week_number",
        "billing_period_close_weekday",
        "billing_period_close_days_before_month_end",
    ).first()
    if not config:
        return None
    close_year, close_month_number = close_month(
        year, month, config.billing_period_close_month_offset
    )
    if config.billing_period_close_policy == BillingPeriodClosePolicy.NTH_WEEKDAY:
        close_date = nth_weekday(
            close_year,
            close_month_number,
            config.billing_period_close_weekday,
            config.billing_period_close_week_number,
        )
    else:
        close_date = date(
            close_year,
            close_month_number,
            monthrange(close_year, close_month_number)[1],
        ) - timedelta(days=config.billing_period_close_days_before_month_end)
    return datetime.combine(close_date, time(23, 59), tzinfo=get_club_tzinfo())


def is_period_closed(period_date, now=None):
    period = (
        BillingPeriod.objects.filter(year=period_date.year, month=period_date.month)
        .only("is_closed")
        .first()
    )
    if period is not None and period.is_closed:
        return True

    config = SiteConfiguration.objects.only("billing_period_close_policy").first()
    if (
        not config
        or config.billing_period_close_policy == BillingPeriodClosePolicy.MANUAL
    ):
        return False
    if (
        period is not None
        and period.events.filter(action=BillingPeriodEvent.Action.REOPENED).exists()
    ):
        return False
    current_time = now or get_club_now()
    close_at = automatic_close_at(period_date.year, period_date.month)
    if close_at is None or current_time < close_at:
        return False
    return True


def lock_period_for_date(period_date):
    """Lock period state so a concurrent close cannot pass a split approval."""
    BillingPeriod.objects.get_or_create(year=period_date.year, month=period_date.month)
    BillingPeriod.objects.select_for_update().get(
        year=period_date.year, month=period_date.month
    )
    return is_period_closed(period_date)


def require_open_period(period_date, *, allow_automatic_cutoff=False):
    """Lock the period of ``period_date`` and refuse a posting if it is closed.

    This is the member ledger's own check, made whether or not the club books
    are live. A period counts as closed as ``is_period_closed`` has it: marked
    closed (``is_closed``, set by a treasurer or by the automatic close), or
    past its automatic cutoff and not reopened. With ``allow_automatic_cutoff``
    only a period marked closed refuses; flight charge corrections use that.

    Like ``lock_period_for_date``, this creates the period row for the month
    when there is none yet, so that there is a row to lock.

    The two cases get different messages, because the Billing Periods page
    offers Reopen only for a period marked closed: one that is only past its
    cutoff has to be closed there first.

    Raises:
        ValidationError: If the period is closed for this posting.
    """
    if not lock_period_for_date(period_date):
        return
    if BillingPeriod.objects.filter(
        year=period_date.year, month=period_date.month, is_closed=True
    ).exists():
        raise ValidationError(
            f"The {period_date:%B %Y} billing period is closed. Reopen the "
            "billing period before posting transactions dated in that month."
        )
    if allow_automatic_cutoff:
        return
    raise ValidationError(
        f"The {period_date:%B %Y} billing period is past its automatic "
        "closing date. To post transactions dated in that month, close the "
        "period on the Billing Periods page and then reopen it with a reason."
    )


def lock_period_for_correction(period_date):
    """Reject corrections to an explicitly closed period, regardless of books."""
    period, _ = BillingPeriod.objects.get_or_create(
        year=period_date.year, month=period_date.month
    )
    period = BillingPeriod.objects.select_for_update().get(pk=period.pk)
    if period.is_closed:
        raise ValidationError(
            f"The {period_date:%B %Y} billing period is closed. Reopen it before "
            "correcting charges."
        )
    return period


@transaction.atomic
def close_period(*, year, month, actor=None, reason):
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError("A period-close reason is required.")
    if actor is not None:
        require_manual_transaction_access(actor)

    period, _ = BillingPeriod.objects.select_for_update().get_or_create(
        year=year, month=month
    )
    if period.is_closed:
        return period
    unresolved_count = unresolved_split_requests_for_period(year, month).count()
    if unresolved_count:
        raise UnresolvedSplitRequestsError(
            f"Resolve all {unresolved_count} open flight split request(s) for "
            f"{year}-{month:02d} before closing the billing period."
        )
    period.is_closed = True
    period.save(update_fields=["is_closed"])
    BillingPeriodEvent.objects.create(
        period=period,
        action=BillingPeriodEvent.Action.CLOSED,
        actor=actor,
        reason=reason.strip(),
    )

    return period


@transaction.atomic
def reopen_period(*, period, actor, reason):
    require_manual_transaction_access(actor)
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError("A period-reopen reason is required.")
    period = BillingPeriod.objects.select_for_update().get(pk=period.pk)
    if not period.is_closed:
        raise ValidationError("This billing period is already open.")
    period.is_closed = False
    period.save(update_fields=["is_closed"])
    BillingPeriodEvent.objects.create(
        period=period,
        action=BillingPeriodEvent.Action.REOPENED,
        actor=actor,
        reason=reason.strip(),
    )
    return period


def close_due_periods(now=None, dry_run=False):
    now = now or get_club_now()
    config = SiteConfiguration.objects.only("billing_period_close_policy").first()
    if (
        not config
        or config.billing_period_close_policy == BillingPeriodClosePolicy.MANUAL
    ):
        return []

    from logsheet.models import Logsheet

    closed = []
    for year, month in Logsheet.objects.values_list(
        "log_date__year", "log_date__month"
    ).distinct():
        close_at = automatic_close_at(year, month)
        if close_at is None or now < close_at:
            continue

        period = BillingPeriod.objects.filter(year=year, month=month).first()
        reopened = (
            period
            and period.events.filter(action=BillingPeriodEvent.Action.REOPENED).exists()
        )
        if period is None or (not period.is_closed and not reopened):
            if dry_run:
                if not unresolved_split_requests_for_period(
                    year, month, now=now
                ).exists():
                    closed.append((year, month))
            else:
                if unresolved_split_requests_for_period(year, month, now=now).exists():
                    continue
                try:
                    closed.append(
                        close_period(
                            year=year,
                            month=month,
                            reason="Automatically closed by the configured billing-period policy.",
                        )
                    )
                except UnresolvedSplitRequestsError:
                    continue
    return closed
