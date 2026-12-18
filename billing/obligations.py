"""Club obligations: recurring paperwork with due dates and reminders.

Treasurers keep a checklist of recurring filings and payments (tax returns,
state registrations, insurance, aircraft property tax). Recording a completion
moves the due date forward one cycle and keeps the history. A daily job sends
reminders as each reminder date arrives and weekly while an item is overdue.
"""

import calendar
import logging
from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse

from billing.models import ClubObligation, ObligationCompletion
from billing.permissions import BILLING_PERMISSION, has_billing_access
from members.models import Member
from members.utils.membership import is_active_member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import build_absolute_url, get_canonical_url

logger = logging.getLogger(__name__)

# Days ahead that count as "due soon" when an obligation has no reminder days.
DEFAULT_DUE_SOON_DAYS = 30
# How often an overdue obligation is reminded again.
OVERDUE_REMINDER_EVERY_DAYS = 7
ALREADY_RECORDED = "This cycle was already marked as done."
# Reminder stage stored once the due date itself has been reminded.
OVERDUE_STAGE = 0

INTERVAL_CHOICES = (
    ("", "One time only"),
    (1, "Every month"),
    (3, "Every 3 months"),
    (6, "Every 6 months"),
    (12, "Every year"),
    (24, "Every 2 years"),
    (36, "Every 3 years"),
    (60, "Every 5 years"),
    (84, "Every 7 years"),
)


class Status:
    OVERDUE = "overdue"
    DUE_SOON = "due_soon"
    ON_TRACK = "on_track"
    INACTIVE = "inactive"


STATUS_LABELS = {
    Status.OVERDUE: "Overdue",
    Status.DUE_SOON: "Due soon",
    Status.ON_TRACK: "On track",
    Status.INACTIVE: "Inactive",
}


def add_months(value, months):
    """Return ``value`` moved by whole months, clamped to the month's last day."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def interval_label(months):
    for value, label in INTERVAL_CHOICES:
        if value == months:
            return label
    if not months:
        return "One time only"
    return f"Every {months} months"


def due_soon_window(obligation):
    days = obligation.reminder_day_list
    return days[0] if days else DEFAULT_DUE_SOON_DAYS


def obligation_status(obligation, today):
    if not obligation.is_active:
        return Status.INACTIVE
    days_until = (obligation.next_due_date - today).days
    if days_until < 0:
        return Status.OVERDUE
    if days_until <= due_soon_window(obligation):
        return Status.DUE_SOON
    return Status.ON_TRACK


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


def can_manage_obligations(user):
    """Treasurers (anyone with billing access) add, edit and see every item."""
    return has_billing_access(user)


def can_view_obligation(user, obligation):
    """The assigned member may also see and complete their own obligation."""
    if can_manage_obligations(user):
        return True
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and obligation.responsible_id == user.pk
        and is_active_member(user)
    )


def visible_obligations(user):
    queryset = ClubObligation.objects.select_related("responsible")
    if can_manage_obligations(user):
        return queryset
    if not user or not getattr(user, "is_authenticated", False):
        return queryset.none()
    if not is_active_member(user):
        return queryset.none()
    return queryset.filter(responsible=user)


# ---------------------------------------------------------------------------
# Completing a cycle
# ---------------------------------------------------------------------------


def reset_reminders(obligation):
    obligation.reminder_stage_sent = None
    obligation.last_reminded_on = None


@transaction.atomic
def record_completion(
    obligation,
    *,
    completed_on,
    recorded_by,
    expected_due_date=None,
    completed_by=None,
    amount_paid=None,
    confirmation="",
    document_link="",
    notes="",
):
    """Record one completed cycle and move the obligation to its next due date.

    The next due date counts from the old due date, not the completion date,
    so filing early or late never shifts the schedule. A one-time obligation
    becomes inactive once completed. Pass ``expected_due_date`` (the due date
    the person saw) so a repeated submission can't complete two cycles.
    """
    obligation = ClubObligation.objects.select_for_update().get(pk=obligation.pk)
    if not obligation.is_active or (
        expected_due_date is not None
        and expected_due_date != obligation.next_due_date
    ):
        raise ValidationError(ALREADY_RECORDED)
    completion = ObligationCompletion.objects.create(
        obligation=obligation,
        due_date=obligation.next_due_date,
        completed_on=completed_on,
        completed_by=completed_by,
        amount_paid=amount_paid,
        confirmation=confirmation,
        document_link=document_link,
        notes=notes,
        recorded_by=recorded_by,
    )
    if obligation.interval_months:
        obligation.next_due_date = add_months(
            obligation.next_due_date, obligation.interval_months
        )
    else:
        obligation.is_active = False
    reset_reminders(obligation)
    obligation.save(
        update_fields=(
            "next_due_date",
            "is_active",
            "reminder_stage_sent",
            "last_reminded_on",
            "updated_at",
        )
    )
    return completion


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def reminder_stage_due(obligation, today):
    """Return the reminder stage to send today, or None if nothing is due.

    A stage is the number of days before the due date (0 once it is due).
    Only the closest stage already reached is sent, so an obligation added
    late, or a missed daily run, sends one reminder instead of several.
    """
    if not obligation.is_active:
        return None
    days_until = (obligation.next_due_date - today).days
    sent = obligation.reminder_stage_sent
    if days_until <= 0:
        if sent != OVERDUE_STAGE:
            return OVERDUE_STAGE
        last = obligation.last_reminded_on
        if last is None or (today - last).days >= OVERDUE_REMINDER_EVERY_DAYS:
            return OVERDUE_STAGE
        return None
    reached = [days for days in obligation.reminder_day_list if days_until <= days]
    if not reached:
        return None
    stage = min(reached)
    if sent is None or stage < sent:
        return stage
    return None


def treasurer_recipients():
    """Active members with billing access, other than superuser-only access."""
    permission = Permission.objects.filter(
        content_type__app_label="billing",
        codename=BILLING_PERMISSION.split(".", 1)[1],
    ).first()
    condition = Q(treasurer=True)
    if permission is not None:
        condition |= Q(user_permissions=permission) | Q(groups__permissions=permission)
    candidates = Member.objects.filter(condition, is_active=True).distinct()
    return [member for member in candidates if has_billing_access(member)]


def reminder_recipients(obligation):
    responsible = obligation.responsible
    if responsible and responsible.is_active and is_active_member(responsible):
        return [responsible]
    return treasurer_recipients()


def _email_context_base():
    config = SiteConfiguration.objects.first()
    return {
        "club_name": config.club_name if config else "Soaring Club",
        "club_logo_url": get_absolute_club_logo_url(config) if config else None,
        "base_url": get_canonical_url(config),
    }


def _reminder_subject(obligation, days_until):
    due = obligation.next_due_date.strftime("%b %-d, %Y")
    if days_until < 0:
        return f"Overdue: {obligation.name} was due {due}"
    if days_until == 0:
        return f"Due today: {obligation.name}"
    plural = "s" if days_until != 1 else ""
    return f"Reminder: {obligation.name} due {due} ({days_until} day{plural})"


def send_obligation_reminders(today, dry_run=False):
    """Send every reminder due today. Returns counts for the job's log."""
    summary = {
        "obligation_count": 0,
        "email_count": 0,
        "notification_count": 0,
        "skipped_no_recipients": 0,
    }
    if not SiteConfiguration.objects.filter(billing_app_enabled=True).exists():
        return summary

    base_context = None
    obligations = ClubObligation.objects.filter(is_active=True).select_related(
        "responsible"
    )
    for obligation in obligations:
        stage = reminder_stage_due(obligation, today)
        if stage is None:
            continue
        recipients = reminder_recipients(obligation)
        summary["obligation_count"] += 1
        if not recipients:
            logger.warning("No reminder recipients for obligation %s", obligation.pk)
            summary["skipped_no_recipients"] += 1
            continue

        if base_context is None:
            base_context = _email_context_base()
        days_until = (obligation.next_due_date - today).days
        subject = _reminder_subject(obligation, days_until)
        path = reverse("billing:obligation_detail", args=[obligation.pk])
        url = build_absolute_url(path, canonical=base_context["base_url"])
        context = {
            **base_context,
            "obligation": obligation,
            "days_until": days_until,
            "days_overdue": -days_until,
            "interval": interval_label(obligation.interval_months),
            "obligation_url": url,
        }

        for recipient in recipients:
            if dry_run:
                logger.info(
                    "[DRY RUN] Would remind %s about obligation %s",
                    recipient.pk,
                    obligation.pk,
                )
                summary["notification_count"] += 1
                if recipient.email:
                    summary["email_count"] += 1
                continue
            Notification.objects.create(user=recipient, message=subject, url=path)
            summary["notification_count"] += 1
            if not recipient.email:
                continue
            recipient_context = {**context, "recipient": recipient}
            try:
                delivered = send_mail(
                    subject=subject,
                    message=render_to_string(
                        "billing/emails/obligation_reminder.txt", recipient_context
                    ),
                    html_message=render_to_string(
                        "billing/emails/obligation_reminder.html", recipient_context
                    ),
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
                    recipient_list=[recipient.email],
                    fail_silently=False,
                )
            except Exception:
                logger.exception(
                    "Obligation reminder failed for obligation %s to member %s",
                    obligation.pk,
                    recipient.pk,
                )
                continue
            if delivered:
                summary["email_count"] += 1

        if not dry_run:
            # The in-app notification always lands, so the stage counts as sent
            # even if an email bounced; this avoids repeating it every day.
            ClubObligation.objects.filter(pk=obligation.pk).update(
                reminder_stage_sent=stage, last_reminded_on=today
            )
    return summary
