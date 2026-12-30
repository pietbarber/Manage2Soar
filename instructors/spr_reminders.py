"""Shared delivery rules for the two SPR reminder commands.

``notify_late_sprs`` (overdue reports) and ``notify_pending_sprs`` (reports
pending from one flying day) both send an instructor one in-app
``Notification`` and, when the instructor has an e-mail address, one e-mail.
This module holds what the two have in common: the text and link of the
notification, how a later run recognises a reminder that has already gone
out, and the step that writes the notification and sends the e-mail.

How a reminder is recognised
----------------------------

``Notification`` has no field for a reminder's kind or subject, so the
identity is carried by the fields it has:

- A pending reminder is one per instructor and flight date. It is found by
  its message, which contains ``PENDING_SPR_NOTIFICATION_FRAGMENT`` and the
  ISO date. Dismissed notifications count, and the command applies no time
  limit of its own: the reminder holds for as long as the notification row
  exists. Rows are deleted only when the ``cleanup_old_notifications``
  command is run, and then those older than its ``--days`` (default 60);
  after that a run for that flight date would remind again. The default
  look-back of 30 days stays inside that.
- An overdue reminder is one per instructor and *set of overdue reports at
  their current escalation levels*. ``overdue_spr_signature`` reduces that
  set to a short digest, stored as the fragment of the notification's link
  (``/instructors/#spr-overdue-<digest>``). A reminder with the same digest
  written within ``OVERDUE_RESEND_WINDOW`` is not sent again. A new overdue
  report, or a report reaching a higher level, changes the digest, so that
  reminder is sent. So does a report being completed while others stay
  overdue: the digest cannot tell a smaller set from a different one.

The window is what keeps a retry or a rerun by hand from repeating a
reminder. It is shorter than a day, so one run of a job scheduled daily or
weekly never holds back the next scheduled run. A run in between does: a
run by hand, or with ``--resend``, less than ``OVERDUE_RESEND_WINDOW`` before
a scheduled run holds that run's reminder back for every instructor whose
set is unchanged.

A reminder whose link has no digest (the plain ``/instructors/`` link) never
holds a new one back. It is recognised by
``OVERDUE_SPR_NOTIFICATION_FRAGMENT`` in its message, as one with a digest
is, by ``instructors.signals`` and ``notifications.services``.

What a notification row means
-----------------------------

``deliver_spr_reminder`` writes the notification and sends the e-mail in one
transaction, with the send last. A notification therefore exists only when
the e-mail was accepted by the mail backend, or when the instructor has no
e-mail address and the notification is the whole reminder. The row does not
record which of the two it was. "Accepted" means the backend took the
message, not that it arrived. If the backend accepts the message and the
transaction then fails to commit, the notification is lost while the e-mail
has gone, and the next run sends it again.
"""

import hashlib
import logging
from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone

from notifications.models import Notification

from .utils import OVERDUE_SPR_NOTIFICATION_FRAGMENT, PENDING_SPR_NOTIFICATION_FRAGMENT

logger = logging.getLogger(__name__)

SPR_REMINDER_URL = "/instructors/"
OVERDUE_URL_MARKER = "#spr-overdue-"

# How long an overdue reminder holds back an identical one. Long enough for
# the scheduler's retries and a rerun by hand within the window, shorter than
# the interval of a daily schedule so that one scheduled run does not hold
# back the next.
OVERDUE_RESEND_WINDOW = timedelta(hours=12)

OVERDUE_URGENCY_EMOJI = {
    "FINAL": "🚨",
    "URGENT": "⚠️",
    "WARNING": "⚠️",
    "REMINDER": "📝",
    "NOTICE": "📌",
}

# Outcomes of deliver_spr_reminder.
EMAILED = "emailed"
IN_APP_ONLY = "in_app_only"
ALREADY_REMINDED = "already_reminded"


class ReminderNotAccepted(Exception):
    """The reminder e-mail could not be handed to the mail server."""


def usable_email(member):
    """Return the member's e-mail address without surrounding spaces, or ``""``."""
    return (getattr(member, "email", "") or "").strip()


def overdue_spr_message(highest_level, count):
    """Return the text of an overdue reminder.

    Built from ``OVERDUE_SPR_NOTIFICATION_FRAGMENT`` so that it cannot drift
    from the constant by which these reminders are recognised.
    """
    emoji = OVERDUE_URGENCY_EMOJI.get(highest_level, "📝")
    return f"{emoji} You have {count} {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)"


def overdue_spr_signature(spr_data):
    """Return a digest of an instructor's overdue reports and their levels.

    ``spr_data`` is one instructor's list from
    ``instructors.utils.get_overdue_sprs``. A report is a student and a flight
    date; several flights with one student on one day are one report. The
    digest changes when a report is added, removed or changes level, and not
    otherwise. The levels are the ones in ``spr_data``, which
    ``get_overdue_sprs`` set for its ``max_days``, so a run with another
    ``--max-days`` can give the same reports another digest.
    """
    reports = sorted(
        {
            f"{spr['student'].pk}:{spr['flight_date'].isoformat()}:"
            f"{spr['escalation_level']}"
            for spr in spr_data
        }
    )
    return hashlib.sha256("|".join(reports).encode()).hexdigest()[:16]


def overdue_spr_url(signature):
    """Return the link of an overdue reminder, which carries its digest."""
    return f"{SPR_REMINDER_URL}{OVERDUE_URL_MARKER}{signature}"


def recent_overdue_spr_reminders(instructor, signature):
    """Return the instructor's reminders for this digest still in the window."""
    return Notification.objects.filter(
        user=instructor,
        url=overdue_spr_url(signature),
        created_at__gte=timezone.now() - OVERDUE_RESEND_WINDOW,
    )


def pending_spr_message(count, flight_date):
    """Return the text of a pending reminder for one flight date.

    ``pending_spr_reminders`` finds the reminder again by this text, so the
    two have to change together.
    """
    return (
        f"You have {count} {PENDING_SPR_NOTIFICATION_FRAGMENT}(s) "
        f"from {flight_date.isoformat()}."
    )


def pending_spr_reminders(flight_date):
    """Return every member's pending reminders for ``flight_date``.

    Includes dismissed ones. Any notification whose message has both the
    fragment and the ISO date matches, whatever wrote it.
    """
    return Notification.objects.filter(
        message__contains=PENDING_SPR_NOTIFICATION_FRAGMENT
    ).filter(message__contains=flight_date.isoformat())


def _serialise_runs(kind, instructor):
    """Make overlapping runs take turns on one instructor's reminder.

    A transaction-level advisory lock: a second run waits here until the
    first has committed its notification, then sees it and holds back. The
    job lock in ``BaseCronJobCommand`` normally prevents overlap; this covers
    ``--force`` and a lock that expired under a slow run.

    PostgreSQL only. On any other database this does nothing and nothing is
    locked, so there only the job lock keeps runs apart.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [f"spr-reminder:{kind}:{instructor.pk}"],
        )


def deliver_spr_reminder(
    *,
    kind,
    instructor,
    message,
    url,
    already_reminded,
    send_email,
    resend=False,
    log_detail="",
):
    """Write one instructor's notification and send their e-mail.

    ``already_reminded`` is a callable returning the queryset of earlier
    notifications that stand for this same reminder; when it is not empty
    nothing is written or sent, unless ``resend`` is true. ``send_email`` is
    called with the instructor's address and returns the number of messages
    the backend accepted. It is not called for an instructor whose address is
    blank; they get the notification alone.

    Returns ``EMAILED``, ``IN_APP_ONLY`` or ``ALREADY_REMINDED``. Raises
    ``ReminderNotAccepted`` when ``send_email`` raises anything, or reports
    nothing sent. Either way the notification is rolled back, so a later run
    tries both again. Callers catch ``ReminderNotAccepted`` to go on to the
    next instructor.

    When ``send_email`` raises, the error is logged here with its traceback,
    the instructor's primary key and ``log_detail`` (the pending command
    passes the flight date), and the ``ReminderNotAccepted`` message
    is the error's class name alone: callers print it beside the instructor's
    name, and the text of a mail error usually quotes the address. A send
    that reports nothing sent is not logged here; the caller reports it.

    An error from anything else here, such as the database, propagates, and
    also leaves no notification.
    """
    with transaction.atomic():
        _serialise_runs(kind, instructor)
        if not resend and already_reminded().exists():
            return ALREADY_REMINDED
        Notification.objects.create(user=instructor, message=message, url=url)
        email = usable_email(instructor)
        if not email:
            return IN_APP_ONLY
        # Sent last: a failure here undoes the notification, and a failure
        # above means nothing has left yet.
        try:
            sent = send_email(email)
        except Exception as error:
            # Any error, not only the mail library's own: a malformed address
            # can fail in address parsing with an unrelated exception type.
            logger.exception(
                "SPR %s reminder e-mail failed for instructor pk=%s%s",
                kind,
                instructor.pk,
                f" ({log_detail})" if log_detail else "",
            )
            raise ReminderNotAccepted(type(error).__name__) from error
        if not sent:
            raise ReminderNotAccepted("the e-mail backend sent nothing")
    return EMAILED
