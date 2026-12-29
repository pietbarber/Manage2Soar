"""Removing operating days when a proposed roster is published.

``duty_roster.views.propose_roster`` publishes a draft by reconciling it with
the ``DutyAssignment`` rows already in the draft's date range. A day that is
in the range but not in the draft is removed, and this module handles what
members have booked on such a day:

- ``InstructionSlot`` rows hang off the assignment and are deleted with it.
- ``GliderReservation`` rows are tied to the date only, so nothing deletes
  them; ``remove_day`` marks the confirmed ones cancelled.

The view asks the publisher to confirm before it removes a day for which
``collect_removed_days`` reports bookings, and afterwards calls
``send_day_cancelled_notifications`` so that each member who lost a booking
is told. Cancelled instruction requests and reservations that are not in
``confirmed`` status do not count as bookings.
"""

import logging
from dataclasses import dataclass, field

from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url

from .models import GliderReservation, InstructionSlot
from .utils.email import get_email_config

logger = logging.getLogger(__name__)

RESERVATION_CANCELLATION_REASON = (
    "Operations cancelled: the day was removed from the duty roster."
)


@dataclass
class RemovedDay:
    """An operating day leaving the roster, with what members booked on it.

    ``slots`` and ``reservations`` are read when the object is built, before
    the day is removed, because the instruction requests no longer exist
    afterwards.
    """

    assignment: object
    slots: list = field(default_factory=list)
    reservations: list = field(default_factory=list)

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

    @property
    def is_past(self):
        return self.date < timezone.localdate()


def collect_removed_days(assignments):
    """Return a ``RemovedDay`` for each assignment, oldest first.

    Reads the active instruction requests on each assignment and the
    confirmed glider reservations for its date.
    """
    assignments = sorted(assignments, key=lambda assignment: assignment.date)
    if not assignments:
        return []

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
            date__in=[assignment.date for assignment in assignments],
            status="confirmed",
        )
        .select_related("member", "glider")
        .order_by("start_time", "pk")
    ):
        reservations_by_date.setdefault(reservation.date, []).append(reservation)

    return [
        RemovedDay(
            assignment=assignment,
            slots=slots_by_assignment.get(assignment.pk, []),
            reservations=reservations_by_date.get(assignment.date, []),
        )
        for assignment in assignments
    ]


def remove_day(day):
    """Cancel the day's glider reservations and delete its assignment.

    Deleting the assignment deletes its instruction requests and role rows
    with it. The reservations are updated with a queryset ``update``, which
    skips ``GliderReservation.save`` and its validation: a reservation that
    could no longer be saved as it stands still has to be cancelled.

    The confirmed reservations for the date are read again here, under a row
    lock, and ``day.reservations`` is replaced with what was cancelled. A
    reservation is tied to the date, not to the assignment, so locking the
    assignment does not stop one being made after ``collect_removed_days``
    ran; this way it is cancelled and its holder notified with the rest.

    Call this inside the publish transaction.
    """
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
    already gone by was taken off the roster.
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


def send_day_cancelled_notifications(days, cancelled_by):
    """Tell each member who lost a booking that the day was cancelled.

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
