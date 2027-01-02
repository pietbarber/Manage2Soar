"""Removing operating days when a proposed roster is published.

``duty_roster.views.propose_roster`` publishes a draft by reconciling it with
the ``DutyAssignment`` rows already in the draft's date range. A day that is
in the range but not in the draft is removed, and this module handles what
members have booked on such a day:

- ``InstructionSlot`` rows hang off the assignment and are deleted with it.
- ``GliderReservation`` rows are tied to the date only, so nothing deletes
  them; ``remove_day`` marks the confirmed ones cancelled, unless the day is
  already past.

A reservation dated before today is left exactly as it is when its day is
removed. No view, signal or job calls ``GliderReservation.mark_completed``
or ``mark_no_show``, so nothing moves a reservation out of ``confirmed``
because its date has passed; it leaves that status only when it is
cancelled or edited in the admin. So a reservation on a past date normally
stays ``confirmed`` whether or not it was flown; it is the only record of
that booking, and it still counts towards the member's reservation limit
for the year or quarter (whichever the club uses) and for the month it is
dated in. Such a reservation is not a booking for the purposes of this
module: it is not listed for confirmation and not reported as cancelled.
``kept_past_reservations`` counts the ones left behind, so that the view
can tell the publisher about them.

"Today" is ``timezone.localdate()``, the current date in Django's
``TIME_ZONE`` setting. Whether a day is past is decided once, when its
``RemovedDay`` is built, and that answer (``RemovedDay.is_past``) is used
for everything done with the day afterwards.

The view asks the publisher to confirm before it removes a day for which
``collect_removed_days`` reports bookings, and afterwards calls
``send_day_cancelled_notifications`` so that each member who lost a booking
on a day that is not past is told. Nobody is notified about a past day, so
a student whose instruction request went with one is not told. Cancelled
instruction requests and reservations that are not in ``confirmed`` status
do not count as bookings.

A day that stays in the roster keeps its instruction requests, but its
instructors may change. ``release_requests_from_departed_instructors``
detaches the day's requests from any instructor who is not on the day: an
accepted one goes back to pending, so that whoever instructs that day now
decides on it, and ``send_instructor_changed_notifications`` tells its
student. A day that is left with no instructor at all keeps its requests
too, and those students are told that nobody can answer them for now.
"""

import logging
from dataclasses import dataclass, field

from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import build_absolute_url

from .models import GliderReservation, InstructionSlot
from .utils.email import get_email_config

logger = logging.getLogger(__name__)

RESERVATION_CANCELLATION_REASON = (
    "Operations cancelled: the day was removed from the duty roster."
)


@dataclass
class RemovedDay:
    """An operating day leaving the roster, with what members booked on it.

    ``slots`` and ``reservations`` are read by ``collect_removed_days``
    before the day is removed, because the instruction requests no longer
    exist afterwards; ``remove_day`` reads ``reservations`` again.
    ``collect_removed_days`` leaves ``reservations`` empty for a
    day that is already past, and ``remove_day`` empties it for such a day,
    so after either it holds only reservations that removing the day
    cancels.

    ``is_past`` says whether the day was before today, by
    ``timezone.localdate()``, when the object was built. It is stored, not
    worked out again on each use, so the day is treated the same way when it
    is checked against the confirmation, removed and notified about, even if
    midnight passes in between. A later request builds a new object and
    decides again. ``is_past`` decides both whether the day's glider
    reservations are cancelled and whether its members are notified.
    ``collect_removed_days`` passes it in; when it is left as ``None`` it is
    set from the date as the object is constructed.
    """

    assignment: object
    slots: list = field(default_factory=list)
    reservations: list = field(default_factory=list)
    is_past: bool | None = None

    def __post_init__(self):
        if self.is_past is None:
            self.is_past = self.date < timezone.localdate()

    @property
    def date(self):
        return self.assignment.date

    @property
    def has_bookings(self):
        return bool(self.slots or self.reservations)

    @property
    def booking_keys(self):
        """One key per booking, for the confirmation form to post back.

        The publisher confirms these bookings, not the date: a booking made
        after the confirmation page was rendered is not among the keys it
        posts, so the view asks again instead of cancelling it unseen.
        """
        return [f"s{slot.pk}" for slot in self.slots] + [
            f"r{reservation.pk}" for reservation in self.reservations
        ]

    @property
    def members(self):
        """The members with a booking on the day, each once, in booking order."""
        members = {}
        for slot in self.slots:
            members.setdefault(slot.student.pk, slot.student)
        for reservation in self.reservations:
            members.setdefault(reservation.member.pk, reservation.member)
        return list(members.values())


def collect_removed_days(assignments):
    """Return a ``RemovedDay`` for each assignment, oldest first.

    Reads the active instruction requests on each assignment and the
    confirmed glider reservations for its date. Reservations on a day that
    is already past are not read, because ``remove_day`` does not cancel
    them; the instruction requests on such a day are still listed, since
    they are deleted with the assignment.

    Today's date is read once here, and each day's ``is_past`` is set from
    it.
    """
    assignments = sorted(assignments, key=lambda assignment: assignment.date)
    if not assignments:
        return []
    today = timezone.localdate()

    slots_by_assignment = {}
    for slot in (
        InstructionSlot.objects.filter(assignment__in=assignments)
        .exclude(status="cancelled")
        .select_related("student")
        .order_by("created_at", "pk")
    ):
        slots_by_assignment.setdefault(slot.assignment_id, []).append(slot)

    reservations_by_date = {}
    for reservation in (
        GliderReservation.objects.filter(
            date__in=[
                assignment.date
                for assignment in assignments
                if assignment.date >= today
            ],
            status="confirmed",
        )
        .select_related("member", "glider")
        .order_by("start_time", "pk")
    ):
        reservations_by_date.setdefault(reservation.date, []).append(reservation)

    days = []
    for assignment in assignments:
        days.append(
            RemovedDay(
                assignment=assignment,
                slots=slots_by_assignment.get(assignment.pk, []),
                reservations=reservations_by_date.get(assignment.date, []),
                is_past=assignment.date < today,
            )
        )
    return days


def remove_day(day):
    """Cancel the day's glider reservations and delete its assignment.

    A day that is already past (``day.is_past``) keeps its reservations
    untouched, whatever ``day.reservations`` held on the way in: only the
    assignment is deleted and ``day.reservations`` is set to an empty list.
    ``day.is_past`` is used as it stands, not compared with today's date
    again: a day that was today when ``collect_removed_days`` built it
    still has its reservations cancelled if midnight passes before this
    runs.

    Deleting the assignment deletes its instruction requests and role rows
    with it. The reservations are updated with a queryset ``update``, which
    skips ``GliderReservation.save`` and its validation: a reservation that
    could no longer be saved as it stands still has to be cancelled.

    For a day that is not past, the confirmed reservations for the date are
    read again here, under a row lock, and ``day.reservations`` is replaced
    with what was cancelled. A reservation is tied to the date, not to the
    assignment, so locking the assignment does not stop one being made
    after ``collect_removed_days`` ran; this way it is cancelled and its
    holder notified with the rest.

    Call this inside the publish transaction.
    """
    reservations = []
    # Checked here as well as in collect_removed_days: this is where the
    # rows are written, and the caller may have built the day itself, with
    # reservations on it.
    if not day.is_past:
        reservations = list(
            GliderReservation.objects.select_for_update(of=("self",))
            .filter(date=day.date, status="confirmed")
            .select_related("member", "glider")
            .order_by("start_time", "pk")
        )
    if reservations:
        GliderReservation.objects.filter(
            pk__in=[reservation.pk for reservation in reservations]
        ).update(
            status="cancelled",
            cancelled_at=timezone.now(),
            cancellation_reason=RESERVATION_CANCELLATION_REASON,
        )
    day.reservations = reservations
    day.assignment.delete()


def _bookings_by_member(days):
    """Group what was cancelled by member: ``{member: [(day, items), ...]}``.

    Past days are left out: nobody needs to be told that a day that has
    already gone by was taken off the roster. Only instruction requests can
    have been deleted on such a day; its reservations are kept.
    """
    by_member = {}
    for day in days:
        if day.is_past:
            continue
        items_by_member = {}
        for slot in day.slots:
            items_by_member.setdefault(slot.student, []).append(
                "Your instruction request"
            )
        for reservation in day.reservations:
            items_by_member.setdefault(reservation.member, []).append(
                f"Your glider reservation for {reservation.glider}"
            )
        for member, items in items_by_member.items():
            by_member.setdefault(member, []).append(
                {"date": day.date, "bookings": items}
            )
    return by_member


def kept_past_reservations(days, confirmed_keys=()):
    """Count the confirmed reservations still dated on the past days in ``days``.

    These are the reservations that removing a past day leaves behind: they
    stay ``confirmed`` on a date that has no operating day any more. Call
    this after ``remove_day``, inside the publish transaction.

    ``confirmed_keys`` are the booking keys the confirmation form posted. A
    kept reservation whose key is among them is taken to have been listed
    for the publisher as one that would be cancelled, while its day was not
    yet past. The keys are only compared with the reservations found on the
    past days in ``days``, so a key for anything else counts for nothing.

    One query, whatever the number of days, fetching one row per kept
    reservation.

    Returns:
        list: one dict for each past day that has such reservations, oldest
        first: ``date``, ``kept`` (how many reservations were kept) and
        ``confirmed`` (how many of those the publisher had confirmed
        cancelling).
    """
    past_dates = [day.date for day in days if day.is_past]
    if not past_dates:
        return []
    confirmed_keys = set(confirmed_keys)
    by_date = {}
    for reserved_date, pk in GliderReservation.objects.filter(
        date__in=past_dates, status="confirmed"
    ).values_list("date", "pk"):
        counts = by_date.setdefault(
            reserved_date, {"date": reserved_date, "kept": 0, "confirmed": 0}
        )
        counts["kept"] += 1
        if f"r{pk}" in confirmed_keys:
            counts["confirmed"] += 1
    return [by_date[reserved_date] for reserved_date in sorted(by_date)]


def send_day_cancelled_notifications(days, cancelled_by):
    """Tell each member who lost a booking that the day was cancelled.

    Days whose ``is_past`` is true are skipped.

    Creates one in-app notification and sends one e-mail per member, listing
    every removed day on which that member had a booking. Call this after
    the publish transaction has committed.

    The two channels are attempted separately, so a failure in one does not
    stop the other, and a failure for one member does not stop the rest.
    Failures are logged and reported in the result, not raised. A member
    with no e-mail address gets the in-app notification only.

    Returns:
        dict: ``member_count`` (members with a cancelled booking),
        ``notified_count`` (members for whom every channel that applies
        succeeded), ``no_email`` (names of members who have no e-mail
        address and were told in the app only) and ``errors`` (one message
        for each failed channel).
    """
    by_member = _bookings_by_member(days)
    result = {
        "member_count": len(by_member),
        "notified_count": 0,
        "no_email": [],
        "errors": [],
    }
    if not by_member:
        return result

    email_context = None
    for member, cancelled_days in by_member.items():
        dates_text = ", ".join(
            entry["date"].strftime("%A, %B %-d, %Y") for entry in cancelled_days
        )
        failed = False
        has_email = bool((member.email or "").strip())
        try:
            Notification.objects.create(
                user=member,
                message=(
                    f"Operations on {dates_text} have been cancelled and removed "
                    "from the duty roster. Your bookings for "
                    f"{'that day' if len(cancelled_days) == 1 else 'those days'} "
                    "are cancelled."
                ),
                url=reverse("duty_roster:duty_calendar"),
            )
        except Exception:
            failed = True
            logger.exception(
                "Could not create the day-cancelled notification for member %s",
                member.pk,
            )
            result["errors"].append(
                f"The in-app notice to {member.full_display_name} about "
                f"{dates_text} could not be created."
                + (
                    ""
                    if has_email
                    else " They have no e-mail address, so they have not "
                    "been told. Please contact them."
                )
            )

        if not has_email:
            if not failed:
                result["no_email"].append(member.full_display_name)
        else:
            try:
                if email_context is None:
                    email_context = _email_context(cancelled_by)
                accepted = _send_day_cancelled_email(
                    member, cancelled_days, email_context
                )
            except Exception:
                accepted = 0
                logger.exception(
                    "Could not e-mail member %s that their bookings were cancelled",
                    member.pk,
                )
            if not accepted:
                failed = True
                result["errors"].append(
                    f"The e-mail to {member.full_display_name} about their "
                    f"cancelled bookings on {dates_text} could not be sent. "
                    "Please contact them."
                )
        if not failed:
            result["notified_count"] += 1
    return result


@dataclass
class ReleasedRequest:
    """An instruction request on a kept day that a student is to be told about.

    ``former_instructor`` is the instructor the request named who is not on
    the day; it is ``None`` for a pending request that named nobody.
    ``was_accepted`` says that the request had been accepted, so the student
    has lost a confirmation. ``other_instructors`` are the day's primary and
    surge instructors after the publish, leaving out the student themselves,
    and ``day_has_instructor`` says whether the day has any instructor at
    all.
    """

    slot: object
    former_instructor: object = None
    was_accepted: bool = False
    other_instructors: list = field(default_factory=list)
    day_has_instructor: bool = False

    @property
    def date(self):
        return self.slot.assignment.date

    @property
    def explanation(self):
        """What happened to this request, in words for the student."""
        if not self.was_accepted:
            return (
                "No instructor is scheduled for that day at present. Your "
                "instruction request is kept; an instructor who takes the day "
                "can accept it."
            )
        gone = (
            f"{self.former_instructor.full_display_name} is no longer "
            "instructing that day"
        )
        if self.other_instructors:
            names = " and ".join(
                instructor.full_display_name for instructor in self.other_instructors
            )
            return (
                f"{gone}. Your instruction request is no longer confirmed: it "
                f"is pending again, for {names} to accept or decline."
            )
        return (
            f"{gone}, and no {'other ' if self.day_has_instructor else ''}"
            "instructor is scheduled for it at present. Your instruction "
            "request is kept but is no longer confirmed; an instructor who "
            "takes the day can accept it."
        )


def release_requests_from_departed_instructors(assignment, previous_instructor_ids):
    """Detach a kept day's requests from instructors who are not on the day.

    Call it inside the publish transaction, after ``assignment`` has been
    saved with its new crew. ``previous_instructor_ids`` are the ids of the
    day's primary and surge instructors before the publish.

    A request can name an instructor: the one who accepted it, or, for a
    pending request made while the day had a single instructor, that
    instructor. Every request of the day that is not cancelled and names
    someone who is not the day's primary or surge instructor now is detached
    from them, whether this publish took them off the day or they left it
    earlier (a retracted surge offer, a swap, an edit in the admin):

    - An accepted request goes back to pending, with its instructor, note
      and response time cleared, so the instructors now on the day see it
      and decide, and it counts towards their per-instructor student limit
      once one of them accepts it. Its student is reported.
    - A pending request only has its instructor cleared; its student is not
      told, unless the day has no instructor (below).

    An instructor who only moved between the primary and the surge position
    keeps their students. Rejected and cancelled requests, and an accepted
    request that names nobody, are left alone.

    When the day has no instructor now, all its pending requests are
    reported too, once: when this publish takes its last instructor away, or
    while one of its requests still names an instructor. Nobody can answer
    them until an instructor takes the day.

    A day before today (``timezone.localdate()``) is left exactly as it is.

    Returns:
        list[ReleasedRequest]: the requests to tell students about, for
        ``send_instructor_changed_notifications``.
    """
    if assignment.date < timezone.localdate():
        return []
    current_instructors = [
        instructor
        for instructor in (assignment.instructor, assignment.surge_instructor)
        if instructor
    ]
    current_ids = {instructor.pk for instructor in current_instructors}
    had_instructor = any(previous_instructor_ids)
    released = []
    slots = (
        InstructionSlot.objects.select_for_update(of=("self",))
        .filter(assignment=assignment)
        .exclude(status="cancelled")
        .select_related("student", "instructor", "assignment")
        .order_by("created_at", "pk")
    )
    slots = list(slots)
    # With nobody instructing, every pending request is reported once: when
    # the day loses its instructors, or while a request still names one.
    report_pending = not current_ids and (
        had_instructor or any(slot.instructor_id for slot in slots)
    )
    for slot in slots:
        former = slot.instructor
        names_someone_gone = bool(former) and former.pk not in current_ids
        details = {
            "slot": slot,
            "former_instructor": former if names_someone_gone else None,
            "other_instructors": [
                instructor
                for instructor in current_instructors
                if instructor.pk != slot.student_id
            ],
            "day_has_instructor": bool(current_ids),
        }
        if slot.instructor_response == "accepted" and names_someone_gone:
            slot.instructor = None
            slot.instructor_response = "pending"
            slot.status = "pending"
            slot.instructor_note = ""
            slot.instructor_response_at = None
            slot.save(
                update_fields=[
                    "instructor",
                    "instructor_response",
                    "status",
                    "instructor_note",
                    "instructor_response_at",
                    "updated_at",
                ]
            )
            _log_detached(slot, former, "was accepted and is pending again")
            released.append(ReleasedRequest(was_accepted=True, **details))
        elif slot.instructor_response == "pending":
            if names_someone_gone:
                slot.instructor = None
                slot.save(update_fields=["instructor", "updated_at"])
                _log_detached(slot, former, "was pending and stays so")
            if report_pending:
                released.append(ReleasedRequest(**details))
    return released


def _log_detached(slot, former, outcome):
    """Record, once the publish is committed, whom a request was taken from.

    The request itself keeps no trace of it. It is a warning because the
    default logging configuration drops anything lower from this module.
    """
    slot_pk, student_pk, day, former_pk = (
        slot.pk,
        slot.student_id,
        slot.assignment.date,
        former.pk,
    )
    transaction.on_commit(
        lambda: logger.warning(
            "Roster publish: request %s of member %s for %s named member %s, "
            "who is not instructing that day; it %s",
            slot_pk,
            student_pk,
            day,
            former_pk,
            outcome,
        )
    )


def _dates_text(requests):
    return ", ".join(request.date.strftime("%A, %B %-d, %Y") for request in requests)


def _notice_text(requests):
    """The in-app notice for one student: a sentence for each kind of day."""
    sentences = []
    pending_again = [request for request in requests if request.day_has_instructor]
    if pending_again:
        one = len(pending_again) == 1
        sentences.append(
            f"Your instruction {'request' if one else 'requests'} for "
            f"{_dates_text(pending_again)} {'is' if one else 'are'} no longer "
            "confirmed: "
            + (
                "the instructor who accepted it is no longer instructing that "
                "day, and it is pending again."
                if one
                else "whoever accepted them is no longer instructing on "
                "those days, and they are pending again."
            )
        )
    unanswerable = [request for request in requests if not request.day_has_instructor]
    if unanswerable:
        one = len(unanswerable) == 1
        sentences.append(
            f"No instructor is scheduled for {_dates_text(unanswerable)} at "
            f"present; your instruction {'request' if one else 'requests'} for "
            f"{'that day is' if one else 'those days are'} kept, but cannot "
            "be accepted until one is."
        )
        lost = [request for request in unanswerable if request.was_accepted]
        if lost:
            sentences.append(
                f"The earlier acceptance for {_dates_text(lost)} no longer stands."
                if len(lost) == 1
                else f"The earlier acceptances for {_dates_text(lost)} no "
                "longer stand."
            )
    return " ".join(sentences)


def _email_wording(requests):
    """Return the e-mail's (subject start, headline, summary clause).

    They cover all the student's requests at once, so they say that
    confirmations were lost only when every request had one.
    """
    one = len(requests) == 1
    lost = sum(1 for request in requests if request.was_accepted)
    noun = "request" if one else "requests"
    if lost == len(requests):
        return (
            "Instruction request no longer confirmed",
            f"Your instruction {noun} {'is' if one else 'are'} no longer confirmed",
            f"{'it is' if one else 'they are'} no longer confirmed",
        )
    if not lost:
        return (
            "No instructor scheduled",
            f"No instructor is scheduled for your instruction {noun}",
            f"no instructor is scheduled to answer {'it' if one else 'them'} "
            "at present",
        )
    return (
        "Instruction requests changed",
        "Your instruction requests have changed",
        "they do not all stand as they did; each day is explained below",
    )


def send_instructor_changed_notifications(released, changed_by):
    """Tell each student whose request lost its acceptance or cannot be answered.

    Creates one in-app notification and sends one e-mail per student,
    listing every day concerned. Call this after the publish transaction has
    committed. Channels and members fail separately, as in
    ``send_day_cancelled_notifications``, and the result has the same keys:
    ``member_count``, ``notified_count``, ``no_email`` and ``errors``. A
    student with no e-mail address gets the in-app notification only.
    """
    by_member = {}
    for request in released:
        by_member.setdefault(request.slot.student, []).append(request)
    result = {
        "member_count": len(by_member),
        "notified_count": 0,
        "no_email": [],
        "errors": [],
    }
    email_context = None
    for member, requests in by_member.items():
        requests.sort(key=lambda request: request.date)
        dates_text = _dates_text(requests)
        failed = False
        has_email = bool((member.email or "").strip())
        try:
            Notification.objects.create(
                user=member,
                message=_notice_text(requests),
                url=reverse("duty_roster:my_instruction_requests"),
            )
        except Exception:
            failed = True
            logger.exception(
                "Could not create the released-request notification for member %s",
                member.pk,
            )
            result["errors"].append(
                f"The in-app notice to {member.full_display_name} about the "
                f"instruction request(s) on {dates_text} could not be created."
                + (
                    ""
                    if has_email
                    else " They have no e-mail address, so they have not "
                    "been told. Please contact them."
                )
            )

        if not has_email:
            if not failed:
                result["no_email"].append(member.full_display_name)
        else:
            try:
                if email_context is None:
                    email_context = _email_context(changed_by)
                accepted = _send_instructor_changed_email(
                    member, requests, email_context
                )
            except Exception:
                accepted = 0
                logger.exception(
                    "Could not e-mail member %s about their released requests",
                    member.pk,
                )
            else:
                if not accepted:
                    logger.error(
                        "The e-mail to member %s about their released requests "
                        "was not accepted for sending",
                        member.pk,
                    )
            if not accepted:
                failed = True
                result["errors"].append(
                    f"The e-mail to {member.full_display_name} about the "
                    f"instruction request(s) on {dates_text} could not be sent. "
                    "Please contact them."
                )
        if not failed:
            result["notified_count"] += 1
    return result


def _email_context(cancelled_by):
    email_config = get_email_config()
    return {
        "canceller_name": getattr(cancelled_by, "full_display_name", "")
        or str(cancelled_by),
        "club_name": email_config["club_name"],
        "club_logo_url": get_absolute_club_logo_url(email_config["config"]),
        "roster_url": email_config["roster_url"],
        "from_email": email_config["from_email"],
    }


def _send_day_cancelled_email(member, cancelled_days, email_context):
    """Send one member's e-mail; return the number of messages accepted."""
    context = {**email_context, "member": member, "cancelled_days": cancelled_days}
    if len(cancelled_days) == 1:
        subject_dates = cancelled_days[0]["date"].strftime("%B %-d")
    else:
        subject_dates = f"{len(cancelled_days)} days"
    return send_mail(
        subject=f"[{context['club_name']}] Operations cancelled - {subject_dates}",
        message=render_to_string(
            "duty_roster/emails/roster_day_cancelled.txt", context
        ),
        from_email=context["from_email"],
        recipient_list=[member.email.strip()],
        html_message=render_to_string(
            "duty_roster/emails/roster_day_cancelled.html", context
        ),
    )


def _send_instructor_changed_email(member, requests, email_context):
    """Send one student's e-mail; return the number of messages accepted."""
    subject_start, headline, summary = _email_wording(requests)
    context = {
        **email_context,
        "member": member,
        "requests": requests,
        "headline": headline,
        "summary": summary,
        "my_requests_url": build_absolute_url(
            reverse("duty_roster:my_instruction_requests")
        ),
    }
    if len(requests) == 1:
        subject_dates = requests[0].date.strftime("%B %-d")
    else:
        subject_dates = f"{len(requests)} days"
    return send_mail(
        subject=f"[{context['club_name']}] {subject_start} - {subject_dates}",
        message=render_to_string(
            "duty_roster/emails/roster_instructor_changed.txt", context
        ),
        from_email=context["from_email"],
        recipient_list=[member.email.strip()],
        html_message=render_to_string(
            "duty_roster/emails/roster_instructor_changed.html", context
        ),
    )
