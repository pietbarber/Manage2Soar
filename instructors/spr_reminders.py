"""Shared delivery rules for the two SPR reminder commands.

``notify_late_sprs`` (overdue reports) and ``notify_pending_sprs`` (reports
pending from recent flying days) both keep an instructor's one in-app notice
current and, when a reminder is due and the instructor has an e-mail
address, send one e-mail. This module holds what they have in common: the
notice, the record of what has been communicated, the decision whether an
e-mail is due, and the step that sends it and records the result.

What is recorded
----------------

``SPRReminderState`` (one row per instructor) links the instructor's notice
and records the last accepted e-mail and the failures since.
``SPRReminderObligation`` (one row per instructor, student and flight date)
records when that report first appeared in the notice, when a reminder
listing it last fell due (``raised_at``), when it was e-mailed as pending,
and at which escalation level it was last e-mailed as overdue and when. The
e-mail fields are written only after the mail backend accepted the message.
"Accepted" means the backend took it, not that it arrived.

The notice
----------

An instructor has at most one current SPR notice, the undismissed
``Notification`` that ``SPRReminderState.notice`` points to.
``refresh_spr_notice`` rewrites it from
``instructors.utils.get_outstanding_sprs``: every report still owed for a
flight in the look-back, pending and overdue alike, with the highest
escalation level among them. Dates in its text are written as "1 Dec 2026"
and not in ISO form, because ``logsheet.signals`` takes any undismissed
notification containing a flight's ISO date for its own notification about
that flight and then writes none.

Each run of either command starts with ``update_spr_notices_for_run``:

- every current notice is refreshed (``refresh_current_spr_notices``), and
- an instructor who owes a report in the look-back and has no notice
  linked gets one, with no e-mail (``write_notices_for_unnoticed_sprs``).
  No notice is linked before the first reminder, after the notice was
  retired because nothing was outstanding (so a report that becomes
  outstanding again, on a logsheet finalized a second time or when a filed
  report is deleted, brings a notice back) and after the row was deleted.
  An instructor whose linked notice was dismissed by the member gets a
  fresh one only for a report that has never been in a notice; a report
  already shown in the dismissed one does not bring it back.

The notice is also refreshed for each instructor a command goes on to
remind, whether or not an e-mail is due or can be sent, and when an
``InstructionReport`` is saved (``instructors.signals``). When nothing is
outstanding the notice is dismissed and the link cleared. The commands use
the run's ``--max-days`` as the look-back and the save of a report uses 30
days, as does the display
(``notifications.services.get_display_notifications``, which leaves the
notice out once nothing is outstanding even before anything has retired
it).

A notice that the member dismissed stays dismissed through refreshes, and
through further attempts at a pending e-mail that failed. It is replaced by
a fresh one, to which the link moves, when a report never shown before
turns up (above) and when a reminder newly falls due:

- pending: the first time ``notify_pending_sprs`` handles a flight date for
  the instructor, that is while none of their reports from that date has
  ``raised_at`` set; one such date among those a run handles is enough;
- overdue: when ``notify_late_sprs`` finds an overdue report whose
  ``raised_at`` is empty or older than ``OVERDUE_RESEND_WINDOW``, which is
  every weekly run unless ``notify_pending_sprs`` raised the same reports
  within that window before it, and also a further attempt at a failed
  overdue e-mail that comes later than that;
- ``--resend``.

On the same occasions a notice that is still current has its ``created_at``
moved to that moment, so it does not fall out of the 30-day display window
while reminders keep falling due. Whether a reminder newly falls due is
decided from ``raised_at`` and not from the existence of the rows, which
the refresh at the start of the run has already written by then.
``raised_at`` is stamped on those occasions even when no notice results,
because nothing of the instructor's is outstanding in the look-back.

When an e-mail is due
---------------------

- Pending (``notify_pending_sprs``): a flight date is due while the
  instructor has not been e-mailed about any report from it, as pending
  or as overdue, and the instructor is due one e-mail, covering every such
  date the run handles, when at least one is. A report added to a date already reminded about
  joins the notice and causes no e-mail; it is e-mailed by
  ``notify_late_sprs`` once overdue.
- Overdue (``notify_late_sprs``): unless every overdue report was e-mailed
  at its current level within ``OVERDUE_RESEND_WINDOW``. A weekly run is
  therefore always due, a retry or rerun inside the window is not, and a
  report completed inside the window changes nothing for the others. A new
  overdue report, or one that reached a higher level, makes it due.
- ``--resend`` makes it due regardless.

An instructor with no address is "due" exactly when the reminder newly
falls due, as defined above, with the notice standing in for the e-mail.

The window is shorter than a day, so one run of a job scheduled daily or
weekly never holds back the next scheduled run. A run in between does: a
run by hand, or with ``--resend``, less than ``OVERDUE_RESEND_WINDOW`` before
a scheduled run holds that run's e-mail back for every instructor whose
overdue reports and levels are unchanged.

Failed e-mails
--------------

The notice is committed before the send, so a failure leaves it in place
and a retry finds it instead of writing another. Only an
``smtplib.SMTPException``, an ``OSError`` (connection, time-out and name
resolution errors are ``OSError``) and a backend that reports nothing sent
count as a failed e-mail. Such a failure is recorded in ``SPRReminderState``
and logged with the instructor's primary key, the error's class name and
its SMTP code when it has one; the address, the error text and a traceback
are never logged. Any other exception is not counted against the address
and propagates.

A failed send raises ``ReminderNotAccepted`` so that the job exits non-zero
and is retried, with one exception: a recipient the mail server refused
(``is_recipient_refusal``) is returned as ``EMAIL_REFUSED`` and settled at
the end of the run, below. A run (``ReminderRun``) attempts at most one
e-mail to an instructor whose send failed, so one run counts one
failure.

Nothing is put on the permanent hold while a run is going: a refusal is
recorded like any other failure and remembered in the ``ReminderRun``.
Only a recipient refusal can lead to that hold, and only at the end of the
run, in ``settle_refusals``: each address refused in the run is held when
the run had at least one e-mail accepted, which shows the mail server
working. In a run that had none accepted, an address is held only when it
is the one address the run had refused and the server had already refused
it at least ``OVERDUE_RESEND_WINDOW`` before; that earlier refusal is
forgotten once ``REFUSAL_MEMORY`` passes without a failure for the
address, so a refusal after such a gap is a first one again. An address
whose record still marks it as held for a refusal no more than
``REFUSAL_MEMORY`` old when the run tried it ("held before": the attempt
after the hold has ended, or ``--resend``) is held again whatever else the
run did: it was confirmed before, and several such addresses with nothing
accepted must not fail the job every day. A failure that is not a
refusal, to an address held before, is logged and fails the run but is
not recorded, so that it does not undo this. The others are
left to be tried again, and the command fails saying how many, because a
mail server that refuses everybody (a relay that denies relaying) gives
the same error: two or more refusals of addresses not held before, with
nothing accepted, never hold anybody, however often they are repeated. A
run that is killed before its end therefore holds nobody, an address held
before included: its record is then an ordinary refusal, which the next
run tries once more and settles as one. The one failure that is permanent
at once is an address that does not validate: it is never sent to the
mail server.

Two holds keep an e-mail from being attempted (``email_hold``); both apply
to the address that failed, so a changed address is tried, and neither
applies under ``--resend``:

- permanent, in both commands: for ``PERMANENT_HOLD`` less
  ``OVERDUE_RESEND_WINDOW``, so that the run scheduled ``PERMANENT_HOLD``
  after the failure is the one that tries again. A refusal in that run
  starts the hold again, whatever else the run did.
- temporary, in ``notify_pending_sprs`` only: after
  ``MAX_TEMPORARY_FAILURES`` failures in a row, each within
  ``OVERDUE_RESEND_WINDOW`` of the one before and the last inside that
  window, until the window has passed. It stops any further run inside
  the window: a rerun by hand, a scheduler that allows more retries. The
  scheduled run and the two retries the root ``k8s-cronjobs.yaml`` allows
  it all attempt, and failed runs a day apart never reach the hold. The
  count is one for both commands: failures of ``notify_late_sprs``
  count towards it (a failure that is not recorded, to an address held
  before, does not), although that command itself always attempts, so that
  failures of the daily job cannot cost an instructor the weekly e-mail. A
  refusal counts like any failure; the hold ends before the next day's
  run, which is the attempt that confirms the refusal.

When ``MAX_CONNECTION_FAILURES`` sends in a row have failed in one run
without an SMTP reply code (no connection, a time-out, a TLS or protocol
error; ``is_connection_failure``), the run attempts no further e-mail. The
remaining instructors still have their notice refreshed. One whose address
does not validate is still put on the permanent hold, since that needs no
mail server; the others get ``EMAIL_NOT_ATTEMPTED`` with nothing recorded
against their address, and the command fails saying how many there were.

Text-based reminders
--------------------

Notifications written before this record existed are recognised by their
text alone
(``OVERDUE_SPR_NOTIFICATION_FRAGMENT`` and
``PENDING_SPR_NOTIFICATION_FRAGMENT``); the notice written here contains
neither. ``legacy_pending_spr_notices`` counts such a row, dismissed or not,
as the pending reminder for its flight date for as long as the row exists,
``instructors.signals`` and ``notifications.services`` retire and hide the
overdue ones, and all of an instructor's are dismissed whenever a refresh
leaves them with a current notice.
"""

import logging
import traceback
from contextlib import contextmanager
from datetime import timedelta
from smtplib import SMTPException, SMTPRecipientsRefused, SMTPResponseException
from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from notifications.models import Notification
from siteconfig.timezone_utils import get_club_today

from .models import VALIDATION_ERROR_CLASS, SPRReminderObligation, SPRReminderState
from .utils import (
    OVERDUE_SPR_NOTIFICATION_FRAGMENT,
    PENDING_SPR_NOTIFICATION_FRAGMENT,
    get_outstanding_sprs,
)

logger = logging.getLogger(__name__)

SPR_REMINDER_URL = "/instructors/"

# What separates "the same run again" (a scheduler's retry, a rerun by hand)
# from "the next scheduled run". Long enough for the first, shorter than the
# interval of a daily schedule so that one scheduled run does not hold back
# the next. It is used for:
# - how long an accepted overdue e-mail holds back another for the same
#   reports at the same levels (``_reminder_status``);
# - how long an overdue reminder counts as just raised (``_reminder_status``);
# - how close to the one before a failure must be to count on from it, and
#   how long the temporary hold lasts (``_record_failure``, ``email_hold``);
# - how much earlier than ``PERMANENT_HOLD`` the permanent hold ends
#   (``email_hold``);
# - how long before a refusal the first one must have been for the refusal
#   to count as repeated (``settle_refusals``; ``REFUSAL_MEMORY`` is the
#   bound on the other side).
OVERDUE_RESEND_WINDOW = timedelta(hours=12)

# Failed attempts to one address, each within ``OVERDUE_RESEND_WINDOW`` of
# the one before, after which ``notify_pending_sprs`` makes no attempt for
# the rest of the window. Failures of either command are counted; a run
# counts once however many dates its e-mail lists. Three is one scheduled
# run and the two retries the root ``k8s-cronjobs.yaml`` allows it
# (``backoffLimit: 2``), all of which attempt: the hold stops any further
# run inside the window, such as a rerun by hand or the retries of a
# scheduler that allows more. Three failed runs a day apart never reach it.
MAX_TEMPORARY_FAILURES = 3

# Sends in a row that may fail in one run without an SMTP reply code
# (``is_connection_failure``) before the run stops attempting e-mails. Each
# such send can take a connection time-out, and the job has a deadline.
MAX_CONNECTION_FAILURES = 3

# The interval after which the scheduled run tries an address on the
# permanent hold once more. The hold itself is applied
# ``OVERDUE_RESEND_WINDOW`` short of it (``email_hold``).
PERMANENT_HOLD = timedelta(days=7)

# How long a refusal is remembered (``SPRReminderState.first_refused_at``)
# without a further failure for the address: a failure that comes later
# than this after the one before starts afresh, and a refusal then is a
# first one. Twice ``PERMANENT_HOLD``, so that the run that tries a held
# address again, ``PERMANENT_HOLD`` after it was held, finds the earlier
# refusal with a week to spare.
REFUSAL_MEMORY = 2 * PERMANENT_HOLD

OVERDUE_URGENCY_EMOJI = {
    "FINAL": "🚨",
    "URGENT": "⚠️",
    "WARNING": "⚠️",
    "REMINDER": "📝",
    "NOTICE": "📌",
}
# Most urgent first.
ESCALATION_ORDER = ("FINAL", "URGENT", "WARNING", "REMINDER", "NOTICE")
PENDING_ONLY_EMOJI = "📋"

# Reports named in the notice before the rest are summarised as a count.
NOTICE_LIST_LIMIT = 10

PENDING = "pending"
OVERDUE = "overdue"

# Outcomes of deliver_spr_reminder.
EMAILED = "emailed"
IN_APP_ONLY = "in_app_only"
ALREADY_REMINDED = "already_reminded"
EMAIL_UNDELIVERABLE = "email_undeliverable"  # the address does not validate
EMAIL_REFUSED = "email_refused"  # by the mail server; see settle_refusals
EMAIL_NOT_ATTEMPTED = "email_not_attempted"  # the run stopped sending
EMAIL_HELD_PERMANENT = "email_held_permanent"
EMAIL_HELD_TEMPORARY = "email_held_temporary"
EMAIL_FAILED_EARLIER = "email_failed_earlier_in_run"

# Kinds of hold, as returned by email_hold.
HOLD_PERMANENT = "permanent"
HOLD_TEMPORARY = "temporary"

NOTHING_SENT = "NothingSent"
# ``failure_error_class`` of a refused recipient (``is_recipient_refusal``).
RECIPIENT_REFUSAL_CLASS = SMTPRecipientsRefused.__name__
# ... and of an ``SMTPRecipientsRefused`` that is not such a refusal (a 4xx
# code). It has its own name so that ``settle_refusals``, which goes by the
# name, never holds an address for it.
RECIPIENT_NOT_ACCEPTED_CLASS = "SMTPRecipientsNotAccepted"
# What the operator is told a send without an SMTP reply code may be.
NO_REPLY_CODE_TEXT = (
    "without an SMTP reply code (no connection, a time-out, a TLS or " "protocol error)"
)

_WINDOW_HOURS = int(OVERDUE_RESEND_WINDOW.total_seconds() // 3600)
# What an operator is told about each kind of hold. Neither text names the
# address or the error.
HOLD_TEXT = {
    HOLD_PERMANENT: (
        "permanent hold: their address was refused by the mail server or is "
        "not a valid address; it is tried again by the run scheduled "
        f"{PERMANENT_HOLD.days} days after that, or with --resend"
    ),
    HOLD_TEMPORARY: (
        f"temporary hold: {MAX_TEMPORARY_FAILURES} attempts in a row failed, "
        f"the last within {_WINDOW_HOURS} hours; they are tried again after "
        "that, or with --resend"
    ),
}


class ReminderNotAccepted(Exception):
    """The reminder e-mail failed in a way that a later attempt may not.

    ``error_class`` is the class name of the mail error, ``NOTHING_SENT``,
    or ``RECIPIENT_NOT_ACCEPTED_CLASS`` for a recipient error whose code is
    not a refusal.
    ``has_notice`` says whether the instructor has a current in-app notice.
    The message never contains the text of the mail error.
    """

    def __init__(self, message, *, error_class, has_notice):
        super().__init__(message)
        self.error_class = error_class
        self.has_notice = has_notice


class ReminderResult(NamedTuple):
    """What ``deliver_spr_reminder`` did for one instructor.

    ``outcome`` is one of the outcome constants of this module and
    ``has_notice`` whether the instructor has a current in-app notice now:
    false when nothing of theirs is outstanding in the look-back, and when
    they dismissed the notice and this was not a new occasion to write one.
    """

    outcome: str
    has_notice: bool


class ReminderRun:
    """What one run of a reminder command has done so far.

    One instance is passed to every ``deliver_spr_reminder`` call of the
    run. It keeps a second e-mail from being attempted to an instructor
    whose send already failed in this run, stops the sending when sends
    keep failing without an SMTP reply code, and remembers the recipients
    the server refused until ``settle_refusals`` decides about them at the
    end of the run. The commands add ``errored`` and ``unrefreshed``
    themselves.
    """

    def __init__(self):
        self.accepted = 0  # e-mails the backend accepted
        self.failed = set()  # pks of instructors whose send failed
        self.refused = {}  # pk -> address the mail server refused
        # pks of ``refused`` whose address was held before, as
        # ``_record_failure`` found it when this run tried it.
        self.held_before = set()
        self.connection_failures = 0  # in a row, up to now
        self.not_attempted = set()  # pks left out once the run stopped sending
        self.errored = 0  # instructors stopped by an error that is not mail
        self.unrefreshed = 0  # instructors whose notice refresh failed
        # Filled by settle_refusals: pks of ``refused`` put on the permanent
        # hold, and of those left to be tried again.
        self.held = set()
        self.unconfirmed = set()
        self.settled = False

    @property
    def stopped_sending(self):
        """True once ``MAX_CONNECTION_FAILURES`` sends in a row got no reply code."""
        return self.connection_failures >= MAX_CONNECTION_FAILURES

    def closing_problems(self):
        """Return the sentences a command ends its failure message with.

        Empty when the run had none of these problems: refusals that
        ``settle_refusals`` left unconfirmed, e-mails not attempted because
        the run stopped sending, an instructor stopped by an error, a
        notice that could not be refreshed. It reads what the run holds and
        changes nothing; call ``settle_refusals`` first.
        """
        problems = []
        if self.unconfirmed:
            problems.append(
                f"{len(self.unconfirmed)} recipient(s) were refused by the "
                "mail server and nothing was accepted in this run, so the "
                "mail server may be at fault: check the mail relay. Nobody "
                "was put on hold for these refusals and they are tried again "
                "by the next run. An address refused again by a run more "
                f"than {_WINDOW_HOURS} hours later goes on the permanent hold "
                "if that run has an e-mail accepted or refuses nobody else."
            )
        if self.not_attempted:
            problems.append(
                f"{MAX_CONNECTION_FAILURES} sends in a row failed "
                f"{NO_REPLY_CODE_TEXT}, so the run stopped sending: "
                f"the e-mail to {len(self.not_attempted)} instructor(s) was "
                "not attempted and nothing is recorded against their "
                "addresses. The next run tries them."
            )
        if self.errored:
            problems.append(
                f"{self.errored} instructor(s) could not be reminded because "
                "of an error that is not a mail failure; see the log."
            )
        if self.unrefreshed:
            problems.append(
                f"The in-app notice of {self.unrefreshed} instructor(s) could "
                "not be brought up to date; see the log."
            )
        return problems

    def common_failure(self, error_classes):
        """Return a sentence naming the one class all failed sends share.

        ``error_classes`` are those of the run's ``ReminderNotAccepted``
        errors. Empty unless there are two or more and all are the same.
        """
        classes = list(error_classes)
        if len(classes) < 2 or len(set(classes)) != 1:
            return ""
        if self.accepted:
            return (
                f"The {len(classes)} sends that failed all did so with "
                f"{classes[0]}: check the mail backend."
            )
        return (
            f"In this run all {len(classes)} sends failed with {classes[0]}: "
            "check the mail backend."
        )


def notice_phrase(has_notice):
    """Return what a command may say about an instructor's in-app notice."""
    if has_notice:
        return "Their in-app notice is current"
    return (
        "They have no current in-app notice (nothing of theirs is "
        "outstanding in the look-back, or they dismissed it)"
    )


def log_instructor_error(kind, instructor, error):
    """Log an error that stopped one instructor's reminder, with its frames.

    The primary key, the class name and where it was raised. Not the text of
    the error and not its chained causes: an error from the send can quote
    the address.
    """
    logger.error(
        "SPR %s reminder for instructor pk=%s stopped by %s; the run goes on "
        "with the others. Raised at:\n%s",
        kind,
        instructor.pk,
        type(error).__name__,
        "".join(traceback.format_tb(error.__traceback__)),
    )


def usable_email(member):
    """Return the member's e-mail address without surrounding spaces, or ``""``."""
    return (getattr(member, "email", "") or "").strip()


def is_recipient_refusal(error):
    """Return True when the mail server refused the recipient for good.

    Deliberately narrow, because it is the only send error that can put an
    address on the permanent hold: ``smtplib.SMTPRecipientsRefused`` in
    which every recipient was refused with a 5xx code. Everything else is
    an ordinary failure that the next run tries again: connection errors
    and timeouts, 4xx codes, and also 5xx codes that are not about the
    recipient (a refused sender, failed authentication, rejected message
    data), which a change on the server can cure.

    A mail server that refuses every recipient, such as a relay that denies
    relaying, produces the same error, which is why a refusal is not held
    against the address until ``settle_refusals`` has looked at the whole
    run. A backend that does not raise ``SMTPRecipientsRefused``, such as an
    HTTP mail API, never reports a refusal here.
    """
    if not isinstance(error, SMTPRecipientsRefused):
        return False
    codes = [code for code, _text in error.recipients.values()]
    return bool(codes) and all(500 <= code < 600 for code in codes)


def is_connection_failure(error):
    """Return True when a send failed without an SMTP reply code.

    An ``OSError`` that carries no reply code from the server: a refused or
    reset connection, a time-out, a name that does not resolve, a TLS
    error (``ssl.SSLError``), a server that hung up
    (``SMTPServerDisconnected``). ``smtplib``'s errors are ``OSError`` too,
    so its protocol errors without a code are counted as well: a bare
    ``SMTPException`` and ``SMTPNotSupportedError``, which the server may
    well have answered. Those that carry a code (``SMTPResponseException``,
    ``SMTPRecipientsRefused``) are not counted.
    """
    return isinstance(error, OSError) and not isinstance(
        error, (SMTPResponseException, SMTPRecipientsRefused)
    )


def _smtp_codes(error):
    """Return the SMTP code or codes of a mail error as text, or ``""``."""
    if isinstance(error, SMTPRecipientsRefused):
        codes = sorted({code for code, _text in error.recipients.values()})
    else:
        code = getattr(error, "smtp_code", None)
        codes = [code] if isinstance(code, int) else []
    return ", ".join(str(code) for code in codes)


def highest_escalation_level(levels):
    """Return the most urgent of ``levels``, or ``None`` when there is none."""
    present = set(levels)
    return next((level for level in ESCALATION_ORDER if level in present), None)


def _notice_date(day):
    """Return ``day`` as "1 Dec 2026": never the ISO form (module docstring)."""
    return f"{day.day} {day:%b %Y}"


def spr_notice_message(outstanding):
    """Return the text of the notice for one instructor's outstanding reports.

    ``outstanding`` is that instructor's list from ``get_outstanding_sprs``
    and is not empty. The text names up to ``NOTICE_LIST_LIMIT`` reports,
    oldest first, and contains neither ``*_NOTIFICATION_FRAGMENT``, so it is
    never taken for a text-based reminder, and no ISO date.
    """
    overdue = [spr for spr in outstanding if spr["escalation_level"]]
    level = highest_escalation_level(spr["escalation_level"] for spr in overdue)
    emoji = OVERDUE_URGENCY_EMOJI[level] if level else PENDING_ONLY_EMOJI
    text = f"{emoji} You have {len(outstanding)} outstanding Student Progress Report(s)"
    if overdue:
        text += f", {len(overdue)} of them outstanding for 7 or more days ({level})"
    named = ", ".join(
        f"{spr['student'].full_display_name} ({_notice_date(spr['flight_date'])})"
        for spr in outstanding[:NOTICE_LIST_LIMIT]
    )
    more = len(outstanding) - NOTICE_LIST_LIMIT
    return f"{text}: {named}" + (f" and {more} more" if more > 0 else "")


def legacy_pending_spr_notices(flight_date):
    """Return the text-based pending reminders for ``flight_date``.

    Every member's, dismissed ones included: any notification whose message
    has both ``PENDING_SPR_NOTIFICATION_FRAGMENT`` and the ISO date. Such a
    row was written only after its e-mail was accepted, or for an instructor
    without an address, so it counts as that date's reminder.
    """
    return Notification.objects.filter(
        message__contains=PENDING_SPR_NOTIFICATION_FRAGMENT
    ).filter(message__contains=flight_date.isoformat())


def _dismiss_legacy_notices(instructor):
    """Dismiss the instructor's text-based SPR reminders."""
    Notification.objects.filter(user=instructor, dismissed=False).filter(
        Q(message__contains=OVERDUE_SPR_NOTIFICATION_FRAGMENT)
        | Q(message__contains=PENDING_SPR_NOTIFICATION_FRAGMENT)
    ).update(dismissed=True)


def _never_noticed(instructor, keys):
    """Return True when a report in ``keys`` has never been in a notice.

    ``keys`` are ``(student id, flight date)`` pairs: true when one has no
    ``SPRReminderObligation`` or an empty ``first_noticed_at``.
    """
    noticed = set(
        SPRReminderObligation.objects.filter(
            instructor=instructor,
            flight_date__in={day for _student, day in keys},
            first_noticed_at__isnull=False,
        ).values_list("student_id", "flight_date")
    )
    return bool(keys - noticed)


def refresh_spr_notice(
    instructor,
    *,
    max_days=30,
    as_of_date=None,
    create=False,
    reissue=False,
    for_unnoticed=False,
    also_track=(),
):
    """Bring one instructor's notice in line with what they still owe.

    Rewrites the linked notice from ``get_outstanding_sprs`` for
    ``max_days`` and ``as_of_date``, or dismisses it and clears the link
    when nothing is outstanding. What happens when the instructor has no
    current notice, none linked or one they dismissed, depends on the flags:

    - none: nothing is written;
    - ``create``: a notice is written when none is linked, and one the
      member dismissed is left alone;
    - ``for_unnoticed``: as ``create``, and a notice the member dismissed
      is replaced by a fresh one when an outstanding report has never been
      in a notice (``_never_noticed``);
    - ``reissue``: a fresh notice is written in either case.

    ``reissue`` also moves the ``created_at`` of a current notice to now and
    stamps ``raised_at`` on the reports in ``also_track``: it is how a
    reminder that newly falls due is marked. The stamp is made whether or
    not a notice is current afterwards.

    Records an ``SPRReminderObligation`` for each report in a notice that is
    current afterwards (``first_noticed_at`` is set only then), and for each
    ``(student id, flight date)`` in ``also_track`` whether the notice lists
    it or not. Dismisses the instructor's text-based reminders whenever the
    notice is current afterwards. Empties the failure fields of the state
    row when they are about an address the instructor no longer has.

    Runs in one transaction holding the lock on the instructor's
    ``SPRReminderState`` row, which every writer of these records takes, so
    concurrent refreshes take turns. Returns whether the instructor has a
    current notice afterwards.
    """
    now = timezone.now()
    with transaction.atomic():
        states = SPRReminderState.objects.select_for_update()
        if create or reissue or for_unnoticed:
            state, _ = states.get_or_create(instructor=instructor)
        else:
            state = states.filter(instructor=instructor).first()
            if state is None:
                return False
        if state.consecutive_failures and state.failed_address != usable_email(
            instructor
        ):
            state.clear_failure()
            state.save(update_fields=SPRReminderState.FAILURE_FIELDS)
        if state.notice_id is None and not (create or reissue or for_unnoticed):
            return False

        notice = (
            Notification.objects.filter(pk=state.notice_id).first()
            if state.notice_id
            else None
        )
        outstanding = get_outstanding_sprs(
            max_days=max_days, as_of_date=as_of_date, instructor=instructor
        ).get(instructor, [])
        keys = {(spr["student"].pk, spr["flight_date"]) for spr in outstanding}

        current = False
        if not outstanding:
            if notice is not None:
                if not notice.dismissed:
                    notice.dismissed = True
                    notice.save(update_fields=["dismissed"])
                state.notice = None
                state.save(update_fields=["notice"])
        elif notice is not None and not notice.dismissed:
            notice.message = spr_notice_message(outstanding)
            fields = ["message"]
            if reissue:
                notice.created_at = now
                fields.append("created_at")
            notice.save(update_fields=fields)
            current = True
        elif (
            reissue
            or ((create or for_unnoticed) and notice is None)
            # Here the linked notice was dismissed by the member.
            or (for_unnoticed and _never_noticed(instructor, keys))
        ):
            state.notice = Notification.objects.create(
                user=instructor,
                message=spr_notice_message(outstanding),
                url=SPR_REMINDER_URL,
                created_at=now,
            )
            state.save(update_fields=["notice"])
            current = True
        if current:
            _dismiss_legacy_notices(instructor)

        tracked = set(also_track)
        _track_obligations(
            instructor,
            noticed=keys if current else set(),
            also_track=tracked,
            raised=tracked if reissue else set(),
            now=now,
        )
    return current


def _track_obligations(instructor, *, noticed, also_track, raised, now):
    """Record the reports in ``noticed`` as shown, and those in ``also_track``.

    All three are sets of ``(student id, flight date)``; ``raised`` is the
    part of ``also_track`` whose reminder newly fell due now. Called with
    the instructor's state row locked, so no other transaction is inserting
    the same rows.
    """
    keys = noticed | also_track
    if not keys:
        return
    existing = {
        (row.student_id, row.flight_date): row
        for row in SPRReminderObligation.objects.filter(
            instructor=instructor, flight_date__in={day for _student, day in keys}
        )
    }
    SPRReminderObligation.objects.bulk_create(
        SPRReminderObligation(
            instructor=instructor,
            student_id=student_id,
            flight_date=flight_date,
            first_noticed_at=now if (student_id, flight_date) in noticed else None,
            raised_at=now if (student_id, flight_date) in raised else None,
        )
        for student_id, flight_date in sorted(keys - existing.keys())
    )
    first_shown = [
        row.pk
        for key, row in existing.items()
        if key in noticed and row.first_noticed_at is None
    ]
    if first_shown:
        SPRReminderObligation.objects.filter(pk__in=first_shown).update(
            first_noticed_at=now
        )
    raised_again = [row.pk for key, row in existing.items() if key in raised]
    if raised_again:
        SPRReminderObligation.objects.filter(pk__in=raised_again).update(raised_at=now)


def _refresh_each(instructors, **refresh_options):
    """Refresh each instructor's notice and return how many refreshes failed.

    A failure for one instructor is logged with their primary key and the
    traceback (no address is involved in a refresh) and the others are still
    refreshed.
    """
    failed = 0
    for instructor in instructors:
        try:
            refresh_spr_notice(instructor, **refresh_options)
        except Exception:
            failed += 1
            logger.exception(
                "SPR notice could not be brought up to date for instructor "
                "pk=%s; the run goes on with the others",
                instructor.pk,
            )
    return failed


def refresh_current_spr_notices(*, max_days=30, as_of_date=None):
    """Refresh the notice of every instructor who has a current one.

    Updates and retires; it writes no new notice. Returns how many
    instructors' refresh failed (``_refresh_each``).
    """
    states = SPRReminderState.objects.filter(
        notice__isnull=False, notice__dismissed=False
    ).select_related("instructor")
    return _refresh_each(
        [state.instructor for state in states],
        max_days=max_days,
        as_of_date=as_of_date,
    )


def write_notices_for_unnoticed_sprs(*, max_days=30, as_of_date=None):
    """Write a notice for instructors who owe a report and should have one.

    For each instructor with a report outstanding in the look-back who has
    no notice linked (no ``SPRReminderState``, or an empty ``notice``), and
    for each whose linked notice the member dismissed and who has an
    outstanding report with no ``SPRReminderObligation`` or an empty
    ``first_noticed_at``. No e-mail is sent and no reminder counts as
    raised. An instructor whose notice is dismissed and whose outstanding
    reports have all been in a notice is left alone, so a notice the member
    dismissed is not brought back by this.

    Who needs one is worked out for all instructors together, in a number
    of queries that does not grow with the number of instructors; only
    those who do are then handled one by one. Returns how many of those
    failed (``_refresh_each``).
    """
    as_of = as_of_date or get_club_today()
    outstanding = get_outstanding_sprs(max_days=max_days, as_of_date=as_of)
    if not outstanding:
        return 0
    # instructor pk -> whether the linked notice is dismissed, for those
    # who have one linked.
    linked = dict(
        SPRReminderState.objects.filter(
            instructor__in=outstanding, notice__isnull=False
        ).values_list("instructor_id", "notice__dismissed")
    )
    unlinked = [who for who in outstanding if who.pk not in linked]
    dismissed = [who for who in outstanding if linked.get(who.pk)]
    unnoticed = []
    if dismissed:
        noticed = set(
            SPRReminderObligation.objects.filter(
                instructor__in=dismissed,
                flight_date__gte=as_of - timedelta(days=max_days),
                first_noticed_at__isnull=False,
            ).values_list("instructor_id", "student_id", "flight_date")
        )
        unnoticed = [
            who
            for who in dismissed
            if any(
                (who.pk, spr["student"].pk, spr["flight_date"]) not in noticed
                for spr in outstanding[who]
            )
        ]
    return _refresh_each(
        [*unlinked, *unnoticed], max_days=max_days, as_of_date=as_of, for_unnoticed=True
    )


def update_spr_notices_for_run(*, max_days=30, as_of_date=None):
    """Bring the notices up to date at the start of a run of either command.

    ``refresh_current_spr_notices`` and then
    ``write_notices_for_unnoticed_sprs``. Returns how many instructors'
    notices could not be handled; the caller fails the run for them at its
    end.
    """
    return refresh_current_spr_notices(
        max_days=max_days, as_of_date=as_of_date
    ) + write_notices_for_unnoticed_sprs(max_days=max_days, as_of_date=as_of_date)


def _reminder_status(kind, instructor, reports):
    """Return ``(due, newly_due)`` for one instructor's reminder.

    ``due`` is whether a reminder is owed (``spr_reminder_due``).
    ``newly_due`` is whether this is a new occasion to draw the instructor's
    attention to the notice, as opposed to another attempt at an e-mail that
    failed before; the module docstring says when that is. It is read from
    ``SPRReminderObligation.raised_at``. For an instructor with no address
    the two are the same thing.
    """
    recorded = {
        (row.student_id, row.flight_date): row
        for row in SPRReminderObligation.objects.filter(
            instructor=instructor,
            flight_date__in={day for _student, day in reports},
        )
    }
    cutoff = timezone.now() - OVERDUE_RESEND_WINDOW
    has_address = bool(usable_email(instructor))
    if kind == PENDING:
        # Judged one flight date at a time: the instructor is due when any
        # of the dates is, and it is a new occasion when one of those dates
        # has not been raised before.
        due = new_occasion = False
        for flight_date in {day for _student, day in reports}:
            if legacy_pending_spr_notices(flight_date).filter(user=instructor).exists():
                continue
            rows = [row for (_s, day), row in recorded.items() if day == flight_date]
            new_date = not any(row.raised_at for row in rows)
            if has_address:
                # An overdue e-mail listing the date counts as well: the
                # instructor has been e-mailed about it.
                date_due = not any(
                    row.pending_emailed_at or row.overdue_emailed_at for row in rows
                )
            else:
                date_due = new_date
            due = due or date_due
            new_occasion = new_occasion or (date_due and new_date)
        return due, new_occasion
    else:
        new_occasion = not all(
            key in recorded
            and recorded[key].raised_at is not None
            and recorded[key].raised_at >= cutoff
            for key in reports
        )
        if has_address:
            due = not all(
                key in recorded
                and recorded[key].overdue_level_emailed == level
                and recorded[key].overdue_emailed_at is not None
                and recorded[key].overdue_emailed_at >= cutoff
                for key, level in reports.items()
            )
        else:
            due = new_occasion
    return due, due and new_occasion


def spr_reminder_due(kind, instructor, reports):
    """Return True when ``instructor`` is due a reminder for ``reports``.

    ``reports`` maps ``(student id, flight date)`` to the report's current
    escalation level for ``OVERDUE``, and to anything for ``PENDING``, which
    is judged one flight date at a time and is due when any of the dates
    is. The rules are in the module docstring. Reads only; ``--resend`` is
    the caller's business.
    """
    return _reminder_status(kind, instructor, reports)[0]


def email_hold(kind, instructor):
    """Return which hold keeps an e-mail of ``kind`` from being attempted.

    ``HOLD_PERMANENT``, ``HOLD_TEMPORARY`` or ``""``; ``HOLD_TEXT`` has the
    wording for an operator. A hold needs the recorded failures to be for
    the address the instructor has now. Permanent: the address was put on
    the permanent hold (``SPRReminderState.failure_permanent``) less than
    ``PERMANENT_HOLD`` minus ``OVERDUE_RESEND_WINDOW`` ago. Temporary, for
    ``PENDING`` only: ``MAX_TEMPORARY_FAILURES`` attempts in a row have
    failed, by either command, with the last inside
    ``OVERDUE_RESEND_WINDOW``.

    The permanent hold is that much shorter than ``PERMANENT_HOLD`` so that
    the run scheduled ``PERMANENT_HOLD`` after the failure is the one that
    tries again even when it reaches the instructor a little earlier in the
    run than the failing one did.
    """
    state = SPRReminderState.objects.filter(instructor=instructor).first()
    if (
        state is None
        or not state.consecutive_failures
        or state.last_failure_at is None
        or state.failed_address != usable_email(instructor)
    ):
        return ""
    now = timezone.now()
    if state.failure_permanent:
        held_until = state.last_failure_at + PERMANENT_HOLD - OVERDUE_RESEND_WINDOW
        return HOLD_PERMANENT if now < held_until else ""
    if (
        kind == PENDING
        and state.consecutive_failures >= MAX_TEMPORARY_FAILURES
        and state.last_failure_at >= now - OVERDUE_RESEND_WINDOW
    ):
        return HOLD_TEMPORARY
    return ""


def _record_failure(
    instructor, address, error_class, *, permanent=False, refused=False
):
    """Record a failed attempt to ``address`` in the instructor's state row.

    The count goes on from the one before when that was to the same address
    and less than ``OVERDUE_RESEND_WINDOW`` ago, whichever command recorded
    it. ``refused`` says the mail server refused the recipient: the first
    such failure for the address is remembered in ``first_refused_at``,
    until the address changes or a failure comes more than
    ``REFUSAL_MEMORY`` after the one before, when it is forgotten and a
    refusal counts as the first again. ``permanent`` puts the address on
    the permanent hold at once and is for an address that does not
    validate; a refusal is held only by ``settle_refusals``, so recording
    one takes the address off the hold until then.

    Returns whether the record, as it was found, had this address held for
    a recipient refusal ("held before"): ``failure_permanent`` is set for
    ``RECIPIENT_REFUSAL_CLASS`` and this address, and the failure it
    records is no more than ``REFUSAL_MEMORY`` old. The flag outlives the
    hold itself, which ends after ``PERMANENT_HOLD``, so this is true of
    the scheduled attempt after the hold as well as of ``--resend`` during
    it. An older record says nothing about the address now.

    A failure that is not a refusal, to an address held before, is not
    recorded at all: a time-out or a 4xx answer says nothing about the
    recipient, and writing it would take away the one thing that lets
    ``settle_refusals`` hold the address again on its next refusal. The
    caller still logs it and fails the run.
    """
    now = timezone.now()
    with transaction.atomic():
        state = SPRReminderState.objects.select_for_update().get(instructor=instructor)
        same_address = state.failed_address == address
        held_before = (
            same_address
            and state.failure_permanent
            and state.failure_error_class == RECIPIENT_REFUSAL_CLASS
            and state.last_failure_at is not None
            and state.last_failure_at >= now - REFUSAL_MEMORY
        )
        if held_before and not refused and not permanent:
            return True
        continues = (
            same_address
            and state.last_failure_at is not None
            and state.last_failure_at >= now - OVERDUE_RESEND_WINDOW
        )
        state.consecutive_failures = state.consecutive_failures + 1 if continues else 1
        stale = (
            state.last_failure_at is not None
            and state.last_failure_at < now - REFUSAL_MEMORY
        )
        if not same_address or stale:
            state.first_refused_at = None
        if refused and state.first_refused_at is None:
            state.first_refused_at = now
        state.failed_address = address
        state.last_failure_at = now
        state.failure_permanent = permanent
        state.failure_error_class = error_class[:100]
        state.save()
    return held_before


def settle_refusals(run):
    """Decide, at the end of a run, which refused addresses go on hold.

    For each recipient the mail server refused in ``run``, the address is
    put on the permanent hold (``SPRReminderState.failure_permanent``) when
    there is a reason to blame the address and not the server:

    - the run had at least one e-mail accepted, or
    - the address was held before when this run tried it
      (``run.held_before``, as ``_record_failure`` defines it: the attempt
      after the hold has ended, or ``--resend``, with the refusal that put
      it there no more than ``REFUSAL_MEMORY`` old), whatever else the run
      did, or
    - it is the only address the run had refused, and the server had
      refused it before, at least ``OVERDUE_RESEND_WINDOW`` earlier
      (``first_refused_at``, which ``_record_failure`` forgets when a
      failure comes more than ``REFUSAL_MEMORY`` after the one before).

    So a run with nothing accepted and two or more refusals holds none of
    the addresses that were not held before, however long they have been
    refused: that is what a mail server at fault looks like, on the second
    day as on the first.

    The others stay as ordinary failures, to be tried by the next run. The
    primary keys of the two groups are left in ``run.held`` and
    ``run.unconfirmed``; ``ReminderRun.closing_problems`` makes the command
    fail for the second. A refusal is left as it is, and is in neither
    group, when the record no longer describes it: the row is gone, its
    failure fields were emptied, it is about another address, or another
    run has since recorded a failure of another kind for the address (its
    ``failure_error_class`` is not ``RECIPIENT_REFUSAL_CLASS``). A later
    refusal of the same address by another run is not told apart and is
    settled here.

    Call it once, when the run has handled its last instructor; a second
    call does nothing. A run that never gets here holds nobody: an address
    that was held before is left as an ordinary refusal too, since what the
    run remembered is lost with it, and the next run tries it once more and
    settles it as any refusal. An error in here, from the database, is
    logged with the number and primary keys of the refusals not yet
    settled, the primary keys already put on hold and where it was raised,
    and propagates; those already settled stay settled.
    """
    if run.settled:
        return
    run.settled = True
    # With nothing accepted, several refusals say nothing about any one
    # address, repeated or not.
    promote_repeated = len(run.refused) == 1
    unsettled = sorted(run.refused)
    try:
        for pk, address in sorted(run.refused.items()):
            hold = None  # stays None for a refusal the record no longer describes
            with transaction.atomic():
                state = (
                    SPRReminderState.objects.select_for_update()
                    .filter(instructor_id=pk)
                    .first()
                )
                if (
                    state is not None
                    and state.failed_address == address
                    and state.failure_error_class == RECIPIENT_REFUSAL_CLASS
                    and state.first_refused_at is not None
                    and state.last_failure_at is not None
                ):
                    repeated = (
                        state.last_failure_at - state.first_refused_at
                        >= OVERDUE_RESEND_WINDOW
                    )
                    hold = bool(
                        run.accepted
                        or pk in run.held_before
                        or (promote_repeated and repeated)
                    )
                    if hold:
                        state.failure_permanent = True
                        state.save(update_fields=["failure_permanent"])
            # Only once the row is committed: an error at the commit must
            # not leave the address listed as held.
            if hold is not None:
                (run.held if hold else run.unconfirmed).add(pk)
            unsettled.remove(pk)
    except Exception as error:
        # The class and the frames only, as in ``log_instructor_error``.
        logger.error(
            "Settling the refused SPR reminder recipients was stopped by %s "
            "with %d of %d not settled (instructor pk(s): %s): they are "
            "not put on hold. Already put on hold in this settlement "
            "(instructor pk(s): %s). Raised at:\n%s",
            type(error).__name__,
            len(unsettled),
            len(run.refused),
            ", ".join(str(pk) for pk in unsettled),
            ", ".join(str(pk) for pk in sorted(run.held)) or "none",
            "".join(traceback.format_tb(error.__traceback__)),
        )
        raise


def _record_delivery(kind, instructor, reports):
    """Record that the mail backend accepted an e-mail listing ``reports``."""
    now = timezone.now()
    with transaction.atomic():
        state = SPRReminderState.objects.select_for_update().get(instructor=instructor)
        rows = SPRReminderObligation.objects.filter(instructor=instructor)
        if kind == PENDING:
            # One query per flight date, so that a student listed for one
            # date is not marked for another on which they are not listed.
            for flight_date in {day for _student, day in reports}:
                rows.filter(
                    flight_date=flight_date,
                    student_id__in={
                        student for student, day in reports if day == flight_date
                    },
                ).update(pending_emailed_at=now)
        else:
            for (student_id, flight_date), level in reports.items():
                rows.filter(student_id=student_id, flight_date=flight_date).update(
                    overdue_level_emailed=level, overdue_emailed_at=now
                )
        state.last_emailed_at = now
        state.clear_failure()
        state.save()


def _refuse_open_transaction():
    """Raise ``RuntimeError`` when the caller has a transaction open.

    A delivery commits the notice before the send and the result after it;
    inside a caller's transaction neither would be committed, a rollback
    would undo the record of an e-mail that has gone, and the lock would be
    released before any of it was visible to another run. A durable
    ``atomic`` block is how Django tells a caller's transaction from the one
    a test case wraps each test in, which is allowed. Only an enclosing
    ``transaction.atomic()`` block is detected: a transaction opened some
    other way, such as with autocommit switched off, is not.
    """
    try:
        with transaction.atomic(durable=True):
            pass
    except RuntimeError:
        raise RuntimeError(
            "deliver_spr_reminder was called inside a transaction. It "
            "commits the in-app notice before sending and the result after, "
            "so it must run outside any transaction.atomic() block."
        ) from None


@contextmanager
def _serialise_runs(instructor):
    """Make overlapping runs take turns on one instructor's reminder.

    A session-level advisory lock, held from before the decision whether an
    e-mail is due until its result is recorded: a second run waits here,
    then sees what the first recorded and holds back. It is not a
    transaction-level lock because the notice is committed before the send
    and the result after it. One lock serves both commands, which write the
    same notice. The job lock in ``BaseCronJobCommand`` normally prevents
    overlap; this covers ``--force``, a lock that expired under a slow run,
    and the two commands running at once.

    A warning is logged when the lock turns out not to be held at the end,
    which means the runs were not kept apart.

    PostgreSQL only. On any other database this does nothing and nothing is
    locked, so there only the job lock keeps runs apart. It needs the
    connection to stay the same session throughout, which a pooler in
    transaction mode would not give.
    """
    if connection.vendor != "postgresql":
        yield
        return
    key = f"spr-reminder:{instructor.pk}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", [key])
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", [key])
                released = cursor.fetchone()[0]
        except Exception as error:
            # Raised when the connection is gone or its transaction is
            # broken. The lock ends with the session; what matters is that
            # this does not replace the error that got us here. The class
            # and the frames only: ``exc_info`` would print the error being
            # handled as well, and that of a send can quote the address.
            logger.warning(
                "Could not release the SPR reminder lock for instructor "
                "pk=%s: %s. Raised at:\n%s",
                instructor.pk,
                type(error).__name__,
                "".join(traceback.format_tb(error.__traceback__)),
            )
        else:
            if not released:
                logger.warning(
                    "The SPR reminder lock for instructor pk=%s was not held "
                    "when it came to be released; another run may have "
                    "handled them at the same time",
                    instructor.pk,
                )


def deliver_spr_reminder(
    *,
    kind,
    instructor,
    reports,
    send_email,
    max_days=30,
    as_of_date=None,
    resend=False,
    log_detail="",
    run=None,
):
    """Refresh one instructor's notice and send their e-mail if one is due.

    ``kind`` is ``PENDING`` or ``OVERDUE`` (anything else raises
    ``ValueError``) and ``reports`` what the e-mail lists, as for
    ``spr_reminder_due``. ``send_email`` is called with the instructor's
    address and returns the number of messages the backend accepted.
    ``max_days`` and ``as_of_date`` are the look-back of the notice. ``run``
    is the command's ``ReminderRun``; without one each call is a run of its
    own, and nothing settles its refusals.

    Must be called outside any transaction (``_refuse_open_transaction``).
    The notice is refreshed, and written if there is none, in a transaction
    that commits before anything else happens, so it does not depend on the
    e-mail. When the reminder newly falls due or ``resend`` is true it is
    re-issued (``refresh_spr_notice``); when a failed e-mail is tried again
    without the reminder falling due anew it is not, so a notice the member
    dismissed in between stays dismissed. Then, in order, returning a
    ``ReminderResult`` with one of these outcomes:

    - no reminder is due and ``resend`` is false: ``ALREADY_REMINDED``;
    - the instructor has no address: ``IN_APP_ONLY``;
    - a send to them already failed in this run: ``EMAIL_FAILED_EARLIER``;
    - ``email_hold`` names a hold and ``resend`` is false: a warning is
      logged and ``EMAIL_HELD_PERMANENT`` or ``EMAIL_HELD_TEMPORARY``
      returned;
    - the address does not validate: the failure is recorded as permanent
      and logged and ``EMAIL_UNDELIVERABLE`` returned;
    - the run has stopped sending (``ReminderRun.stopped_sending``):
      ``EMAIL_NOT_ATTEMPTED``, with nothing recorded against the address
      (the check for a valid address comes first, so an address that does
      not validate is held even then);
    - the mail server refuses the recipient (``is_recipient_refusal``): the
      failure is recorded under ``RECIPIENT_REFUSAL_CLASS``, whatever
      subclass was raised, not as permanent, and logged, and
      ``EMAIL_REFUSED`` returned; ``settle_refusals`` decides at the end of
      the run whether the address is held;
    - the send raises another ``SMTPException`` or an ``OSError``, or
      reports nothing sent: the failure is logged, recorded unless the
      address was held before (see ``_record_failure``), and
      ``ReminderNotAccepted`` raised, which callers catch to go on to the
      next instructor;
    - otherwise the e-mail is recorded against each report and ``EMAILED``
      returned.

    Log lines carry the instructor's primary key, ``log_detail`` (the
    pending command passes the flight date or dates), the error's class name and its
    SMTP code when it has one. The ``ReminderNotAccepted`` message is the
    error's class name, or a fixed phrase when the backend reported nothing
    sent; it never contains the error's text, because callers print it
    beside the instructor's name and the text of a mail error usually quotes
    the address. No traceback is logged for a failed send, for the same
    reason, and the failure is recorded after the ``except`` block has been
    left, so an error from recording it does not carry the mail error along.

    Any other exception from the send is not a mail failure: a line with
    the primary key is logged, nothing is recorded against the address and
    the exception propagates. So does an error from anything else here, such
    as the database. If it comes from recording an accepted e-mail, a line
    saying so is logged first; the e-mail has gone and is not recorded, and
    the next run sends it again.
    """
    if kind not in (PENDING, OVERDUE):
        raise ValueError(f"kind must be {PENDING!r} or {OVERDUE!r}, not {kind!r}")
    run = run if run is not None else ReminderRun()
    detail = f" ({log_detail})" if log_detail else ""
    _refuse_open_transaction()
    with _serialise_runs(instructor):
        due, newly_due = _reminder_status(kind, instructor, reports)
        due = due or resend
        has_notice = refresh_spr_notice(
            instructor,
            max_days=max_days,
            as_of_date=as_of_date,
            create=True,
            # Not on another attempt at the same reminder: the notice was
            # raised when the reminder fell due, and a member who has
            # dismissed it since is not shown it again for that reminder.
            reissue=newly_due or resend,
            also_track=reports,
        )
        if not due:
            return ReminderResult(ALREADY_REMINDED, has_notice)
        email = usable_email(instructor)
        if not email:
            return ReminderResult(IN_APP_ONLY, has_notice)
        if instructor.pk in run.failed:
            return ReminderResult(EMAIL_FAILED_EARLIER, has_notice)

        hold = "" if resend else email_hold(kind, instructor)
        if hold:
            logger.warning(
                "SPR %s reminder e-mail not attempted for instructor pk=%s%s: %s",
                kind,
                instructor.pk,
                detail,
                HOLD_TEXT[hold],
            )
            return ReminderResult(
                (
                    EMAIL_HELD_PERMANENT
                    if hold == HOLD_PERMANENT
                    else EMAIL_HELD_TEMPORARY
                ),
                has_notice,
            )

        try:
            validate_email(email)
        except ValidationError:
            valid = False
        else:
            valid = True
        if not valid:
            logger.error(
                "SPR %s reminder e-mail not sent to instructor pk=%s%s: "
                "their address is not a valid e-mail address",
                kind,
                instructor.pk,
                detail,
            )
            _record_failure(instructor, email, VALIDATION_ERROR_CLASS, permanent=True)
            return ReminderResult(EMAIL_UNDELIVERABLE, has_notice)

        if run.stopped_sending:
            run.not_attempted.add(instructor.pk)
            return ReminderResult(EMAIL_NOT_ATTEMPTED, has_notice)

        # (class name, refused, SMTP codes, no reply code) of a failed send. It
        # is recorded below, outside the handler: an error raised in there
        # would be chained to the mail error, whose text quotes the address.
        # A refusal is recorded under one name, so that a subclass of
        # SMTPRecipientsRefused is settled like any refusal; the same error
        # with a code that is not a refusal goes under another.
        failure = None
        try:
            sent = send_email(email)
        # SMTPException is a subclass of OSError; it is named for the reader.
        except (SMTPException, OSError) as error:
            refused = is_recipient_refusal(error)
            if refused:
                error_class = RECIPIENT_REFUSAL_CLASS
            elif isinstance(error, SMTPRecipientsRefused):
                error_class = RECIPIENT_NOT_ACCEPTED_CLASS
            else:
                error_class = type(error).__name__
            failure = (
                error_class,
                refused,
                _smtp_codes(error),
                is_connection_failure(error),
            )
        except Exception:
            logger.error(
                "SPR %s reminder for instructor pk=%s%s was stopped by an "
                "error that is not a mail failure; nothing is recorded "
                "against their address",
                kind,
                instructor.pk,
                detail,
            )
            raise
        else:
            if not sent:
                failure = (NOTHING_SENT, False, "", False)

        if failure is not None:
            error_class, refused, codes, no_answer = failure
            run.failed.add(instructor.pk)
            run.connection_failures = run.connection_failures + 1 if no_answer else 0
            if error_class == NOTHING_SENT:
                logger.error(
                    "SPR %s reminder e-mail for instructor pk=%s%s was not "
                    "sent: the mail backend reported nothing sent",
                    kind,
                    instructor.pk,
                    detail,
                )
            else:
                logger.error(
                    "SPR %s reminder e-mail %s for instructor pk=%s%s: %s%s",
                    kind,
                    "was refused by the mail server" if refused else "failed",
                    instructor.pk,
                    detail,
                    error_class,
                    f" (SMTP code {codes})" if codes else "",
                )
            if no_answer and run.stopped_sending:
                logger.error(
                    "%s SPR reminder sends in a row failed %s; no further "
                    "e-mail is attempted in this run",
                    MAX_CONNECTION_FAILURES,
                    NO_REPLY_CODE_TEXT,
                )
            held_before = _record_failure(
                instructor, email, error_class, refused=refused
            )
            if refused:
                run.refused[instructor.pk] = email
                if held_before:
                    run.held_before.add(instructor.pk)
                return ReminderResult(EMAIL_REFUSED, has_notice)
            raise ReminderNotAccepted(
                (
                    "the e-mail backend sent nothing"
                    if error_class == NOTHING_SENT
                    else error_class
                ),
                error_class=error_class,
                has_notice=has_notice,
            )

        run.accepted += 1
        run.connection_failures = 0
        try:
            _record_delivery(kind, instructor, reports)
        except Exception:
            # No traceback here; the caller logs where it was raised.
            logger.error(
                "SPR %s reminder e-mail%s was accepted for instructor pk=%s "
                "but not recorded; the next run will repeat it",
                kind,
                detail,
                instructor.pk,
            )
            raise
    return ReminderResult(EMAILED, has_notice)
