"""
Signals for duty_roster app.

Handles notifications when:
- A student requests instruction (InstructionSlot created)
- An instructor accepts/rejects a request (instructor_response changes)
- A duty day is removed while swap requests for it are still open
"""

import logging
import sys

from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import build_absolute_url, get_canonical_url

logger = logging.getLogger(__name__)


def is_safe_to_run_signals():
    """
    Check if it's safe to run signal DB code.

    When running management commands that perform schema/data operations
    or test runs, we may want to avoid executing signal side-effects.
    """
    return apps.ready and not any(
        cmd in sys.argv
        for cmd in [
            "makemigrations",
            "migrate",
            "collectstatic",
            "loaddata",
        ]
    )


def _create_notification_if_not_exists(user, message, url=None):
    """
    Create a notification if one with the same message doesn't already exist.

    Simple message-based dedupe: if an undismissed notification exists with the
    same message, don't create another.
    """
    if Notification.objects.filter(
        user=user, dismissed=False, message=message
    ).exists():
        logger.debug(
            "Notification suppressed (duplicate) for user=%s", getattr(user, "pk", None)
        )
        return None
    return Notification.objects.create(user=user, message=message, url=url)


def _get_email_context(slot, config, site_url):
    """Build base context for email templates."""
    from instructors.models import MemberQualification, StudentProgressSnapshot
    from logsheet.models import Flight

    # Check if member is a rated pilot (has qualifications that apply to 'rated' pilots)
    is_rated_pilot = MemberQualification.objects.filter(
        member=slot.student,
        qualification__applies_to__in=["rated", "both"],
        is_qualified=True,
    ).exists()

    # Get student progress if available (for students)
    student_progress = None
    if not is_rated_pilot:
        try:
            progress = StudentProgressSnapshot.objects.get(student=slot.student)
            # Create a simple dict that templates can access like an object
            student_progress = {
                "solo_progress": int((progress.solo_progress or 0) * 100),
                "checkride_progress": int((progress.checkride_progress or 0) * 100),
                "sessions": progress.sessions or 0,
            }
        except StudentProgressSnapshot.DoesNotExist:
            # Student has no progress snapshot yet - this is expected for new students
            pass

    # Get flight currency information for rated pilots
    last_flight_date = None
    last_instructor_flight_date = None
    total_flights = None
    if is_rated_pilot:
        from django.db import models

        # Use aggregate to get count and last date in single query
        flight_stats = Flight.objects.filter(
            pilot=slot.student, logsheet__finalized=True
        ).aggregate(
            count=models.Count("id"), last_date=models.Max("logsheet__log_date")
        )
        total_flights = flight_stats["count"]
        if flight_stats["last_date"]:
            last_flight_date = flight_stats["last_date"]

        # Get last flight with an instructor
        last_instructor_flight = (
            Flight.objects.filter(
                pilot=slot.student, instructor__isnull=False, logsheet__finalized=True
            )
            .select_related("logsheet")
            .order_by("-logsheet__log_date")
            .first()
        )
        if last_instructor_flight:
            last_instructor_flight_date = last_instructor_flight.logsheet.log_date

    # Get logo URL using helper
    logo_url = get_absolute_club_logo_url(config)

    return {
        "student": slot.student,
        "instructor": slot.instructor or slot.assignment.instructor,
        "instruction_date": slot.assignment.date,
        "club_name": config.club_name if config else "Soaring Club",
        "club_logo_url": logo_url,
        "site_url": site_url,
        "student_progress": student_progress,
        "is_rated_pilot": is_rated_pilot,
        "last_flight_date": last_flight_date,
        "last_instructor_flight_date": last_instructor_flight_date,
        "total_flights": total_flights,
        "slot": slot,
        # Instruction request details
        "instruction_types_display": slot.get_instruction_types_text(),
        "student_notes": slot.student_notes,
    }


def _get_from_email(config):
    """Get the noreply@ from email address."""
    default_from = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
    if "@" in default_from:
        domain = default_from.split("@")[-1]
        return f"noreply@{domain}"
    elif config and config.domain_name:
        return f"noreply@{config.domain_name}"
    else:
        return "noreply@manage2soar.com"


def send_student_signup_notification(slot):
    """
    Send email notification to instructor when a student signs up for instruction.

    Args:
        slot: InstructionSlot instance that was just created
    """
    from .models import InstructionSlot

    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url()

    # Determine which instructor(s) to notify
    # Primary instructor on the assignment, and surge instructor if present (and different)
    instructors_to_notify = []
    if slot.assignment.instructor:
        instructors_to_notify.append(slot.assignment.instructor)
    if (
        slot.assignment.surge_instructor
        and slot.assignment.surge_instructor != slot.assignment.instructor
    ):
        instructors_to_notify.append(slot.assignment.surge_instructor)

    if not instructors_to_notify:
        logger.warning(
            "No instructors assigned for date %s, cannot send notification",
            slot.assignment.date,
        )
        return

    context = _get_email_context(slot, config, site_url)
    context["review_url"] = build_absolute_url(
        reverse("duty_roster:instructor_requests"), canonical=site_url
    )

    from_email = _get_from_email(config)

    for instructor in instructors_to_notify:
        if not instructor.email:
            logger.warning(
                "Instructor %s has no email, skipping notification",
                instructor.full_display_name,
            )
            continue

        context["instructor"] = instructor

        html_message = render_to_string(
            "instructors/emails/student_signup_notification.html", context
        )
        text_message = render_to_string(
            "instructors/emails/student_signup_notification.txt", context
        )

        subject = f"New instruction request from {slot.student.first_name} for {slot.assignment.date}"

        try:
            send_mail(
                subject=subject,
                message=text_message,
                from_email=from_email,
                recipient_list=[instructor.email],
                html_message=html_message,
            )
            logger.info(
                "Sent student signup notification to %s for student %s",
                instructor.email,
                slot.student.full_display_name,
            )
        except Exception as e:
            logger.exception(
                "Failed to send student signup notification to %s: %s",
                instructor.email,
                e,
            )

        # Also create in-system notification
        try:
            message = f"{slot.student.first_name} has requested instruction on {slot.assignment.date}."
            url = reverse("duty_roster:instructor_requests")
            _create_notification_if_not_exists(instructor, message, url=url)
        except Exception:
            logger.exception("Failed to create in-system notification for instructor")


def send_request_response_email(slot):
    """
    Send email notification to student when instructor accepts/rejects their request.

    Args:
        slot: InstructionSlot instance with updated instructor_response
    """
    if not slot.student or not slot.student.email:
        logger.warning(
            "Student %s has no email, skipping response notification",
            getattr(slot.student, "full_display_name", "unknown"),
        )
        return

    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url()

    context = _get_email_context(slot, config, site_url)
    context["is_accepted"] = slot.instructor_response == "accepted"
    context["response_status"] = (
        "Accepted" if slot.instructor_response == "accepted" else "Not Available"
    )
    context["instructor_note"] = slot.instructor_note or ""
    context["my_requests_url"] = build_absolute_url(
        reverse("duty_roster:my_instruction_requests"), canonical=site_url
    )
    context["calendar_url"] = build_absolute_url(
        reverse("duty_roster:duty_calendar"), canonical=site_url
    )

    from_email = _get_from_email(config)

    html_message = render_to_string("instructors/emails/request_response.html", context)
    text_message = render_to_string("instructors/emails/request_response.txt", context)

    if slot.instructor_response == "accepted":
        subject = (
            f"Your instruction request for {slot.assignment.date} has been confirmed!"
        )
    else:
        subject = f"Update on your instruction request for {slot.assignment.date}"

    try:
        send_mail(
            subject=subject,
            message=text_message,
            from_email=from_email,
            recipient_list=[slot.student.email],
            html_message=html_message,
        )
        logger.info(
            "Sent request response email to %s (response=%s)",
            slot.student.email,
            slot.instructor_response,
        )
    except Exception as e:
        logger.exception(
            "Failed to send request response email to %s: %s",
            slot.student.email,
            e,
        )

    # Also create in-system notification
    try:
        instructor = slot.instructor or slot.assignment.instructor
        instructor_name = instructor.first_name if instructor else "An instructor"
        if slot.instructor_response == "accepted":
            message = f"{instructor_name} has confirmed your instruction for {slot.assignment.date}!"
        else:
            message = f"{instructor_name} was unable to confirm your instruction request for {slot.assignment.date}."

        url = reverse("duty_roster:my_instruction_requests")
        _create_notification_if_not_exists(slot.student, message, url=url)
    except Exception:
        # Log the error but don't break the notification flow
        logger.exception("Failed to create in-system notification for student")


def send_instructor_acceptance_confirmation_email(slot):
    """Notify assignment instructors when any instructor accepts a student request."""
    if slot.instructor_response != "accepted":
        return

    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url(config=config)

    recipients = []
    for instructor in [slot.assignment.instructor, slot.assignment.surge_instructor]:
        if instructor and instructor.email:
            recipients.append(instructor.email)

    recipients = list(dict.fromkeys(recipients))
    if not recipients:
        return

    context = _get_email_context(slot, config, site_url)
    context["accepted_by"] = slot.instructor
    context["instructor_requests_url"] = build_absolute_url(
        reverse("duty_roster:instructor_requests"), canonical=site_url
    )

    from_email = _get_from_email(config)
    subject = (
        f"Instruction Accepted: {slot.student.first_name} on {slot.assignment.date}"
    )

    html_message = render_to_string(
        "instructors/emails/instructor_acceptance_confirmation.html", context
    )
    text_message = render_to_string(
        "instructors/emails/instructor_acceptance_confirmation.txt", context
    )

    try:
        send_mail(
            subject=subject,
            message=text_message,
            from_email=from_email,
            recipient_list=recipients,
            html_message=html_message,
        )
    except Exception:
        logger.exception(
            "Failed to send instructor acceptance confirmation for slot %s",
            slot.pk,
        )


def send_request_reverted_to_pending_notification(
    slot, acting_instructor=None, prior_instructor_note=""
):
    """Notify student when an accepted request is moved back to pending."""
    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url()

    instructor = (
        acting_instructor
        or slot.instructor
        or slot.assignment.instructor
        or slot.assignment.surge_instructor
    )
    instructor_name = instructor.full_display_name if instructor else "an instructor"

    # Always create an in-system notification, even if student has no email.
    try:
        message = (
            f"{instructor_name} moved your instruction request for "
            f"{slot.assignment.date} back to pending review."
        )
        url = reverse("duty_roster:my_instruction_requests")
        _create_notification_if_not_exists(slot.student, message, url=url)
    except Exception:
        logger.exception("Failed to create in-system pending-review notification")

    if not slot.student or not slot.student.email:
        logger.warning(
            "Student %s has no email, skipping pending-review email notification",
            getattr(slot.student, "full_display_name", "unknown"),
        )
        return

    context = _get_email_context(slot, config, site_url)
    context["acting_instructor"] = instructor
    context["instructor_name"] = instructor_name
    context["prior_instructor_note"] = prior_instructor_note or ""
    context["my_requests_url"] = build_absolute_url(
        reverse("duty_roster:my_instruction_requests"), canonical=site_url
    )
    context["calendar_url"] = build_absolute_url(
        reverse("duty_roster:duty_calendar"), canonical=site_url
    )

    from_email = _get_from_email(config)
    subject = f"Update on your instruction request for {slot.assignment.date}"

    html_message = render_to_string(
        "instructors/emails/request_reverted_pending.html", context
    )
    text_message = render_to_string(
        "instructors/emails/request_reverted_pending.txt", context
    )

    try:
        send_mail(
            subject=subject,
            message=text_message,
            from_email=from_email,
            recipient_list=[slot.student.email],
            html_message=html_message,
        )
        logger.info(
            "Sent pending-review email to %s for instruction date %s",
            slot.student.email,
            slot.assignment.date,
        )
    except Exception:
        logger.exception("Failed to send pending-review email notification")


@receiver(pre_save, sender="duty_roster.InstructionSlot")
def store_original_instructor_response(sender, instance, **kwargs):
    """
    Store the original instructor_response before save so we can detect changes.

    Uses instance attribute instead of module-level dict to avoid concurrency
    issues and potential memory leaks with long-running processes.
    """
    if not is_safe_to_run_signals():
        return

    if instance.pk:
        try:
            from .models import InstructionSlot

            original = InstructionSlot.objects.get(pk=instance.pk)
            # Store on instance to avoid module-level state
            instance._original_instructor_response = original.instructor_response
        except sender.DoesNotExist:
            # Instance doesn't exist yet - this can happen during migrations
            pass


def _invalidate_instructor_cache_for_slot(instance):
    """
    Invalidate the instructor pending count cache for a slot's instructors.

    Args:
        instance: InstructionSlot instance
    """
    try:
        from duty_roster.context_processors import invalidate_instructor_pending_cache

        if instance.assignment.instructor:
            invalidate_instructor_pending_cache(instance.assignment.instructor.id)
        if instance.assignment.surge_instructor:
            invalidate_instructor_pending_cache(instance.assignment.surge_instructor.id)
    except (AttributeError, ImportError) as e:
        logger.exception("Failed to invalidate instructor pending cache: %s", e)


@receiver(post_save, sender="duty_roster.InstructionSlot")
def handle_instruction_slot_save(sender, instance, created, **kwargs):
    """
    Handle InstructionSlot saves:
    - If created with status=pending, notify instructor(s)
    - If instructor_response changed to accepted/rejected, notify student
    - Invalidate instructor pending count cache
    """
    if not is_safe_to_run_signals():
        return

    # Invalidate cache for affected instructors
    _invalidate_instructor_cache_for_slot(instance)

    try:
        if created and instance.status == "pending":
            # New request - notify instructor(s)
            send_student_signup_notification(instance)
        elif not created:
            # Check if instructor_response changed (stored in pre_save)
            original_response = getattr(instance, "_original_instructor_response", None)
            if (
                original_response
                and original_response != instance.instructor_response
                and instance.instructor_response in ("accepted", "rejected")
            ):
                # Response changed - notify student
                send_request_response_email(instance)
                if instance.instructor_response == "accepted":
                    send_instructor_acceptance_confirmation_email(instance)
    except Exception:
        # Log error but don't re-raise to avoid breaking the save operation
        logger.exception("handle_instruction_slot_save failed")


@receiver(post_delete, sender="duty_roster.InstructionSlot")
def handle_instruction_slot_delete(sender, instance, **kwargs):
    """
    Handle InstructionSlot deletes:
    - Invalidate instructor pending count cache
    """
    if not is_safe_to_run_signals():
        return

    # Invalidate cache for affected instructors
    _invalidate_instructor_cache_for_slot(instance)


@receiver(post_save, sender="duty_roster.DutyAssignment")
def sync_assignment_role_rows_from_legacy(sender, instance, **kwargs):
    """Keep normalized legacy role rows aligned after any assignment save."""
    if not is_safe_to_run_signals():
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None:
        tracked_fields = set(instance.LEGACY_ROLE_TO_FIELD.values())
        tracked_fields_with_fk_ids = tracked_fields | {
            f"{field_name}_id" for field_name in tracked_fields
        }
        if tracked_fields_with_fk_ids.isdisjoint(set(update_fields)):
            return

    try:
        instance.sync_role_rows_from_legacy_fields()
    except Exception:
        logger.exception(
            "Failed syncing normalized role rows for assignment %s", instance.pk
        )


def _close_open_swap_requests_if_day_removed(removed_date):
    """Cancel open swap requests for a date that no longer has a duty day.

    Runs after commit so that a day deleted and recreated in one transaction
    (roster publishing clears and rebuilds its date range) keeps its requests.
    """
    DutyAssignment = apps.get_model("duty_roster", "DutyAssignment")
    DutySwapRequest = apps.get_model("duty_roster", "DutySwapRequest")

    if DutyAssignment.objects.filter(date=removed_date).exists():
        return

    with transaction.atomic():
        open_requests = list(
            DutySwapRequest.objects.select_for_update().filter(
                status="open", original_date=removed_date
            )
        )
        for swap_request in open_requests:
            swap_request.status = "cancelled"
            swap_request.save(update_fields=["status", "updated_at"])

            pending_offers = list(
                swap_request.offers.select_for_update()
                .filter(status="pending")
                .select_related("offered_by")
            )
            responded_at = timezone.now()
            for offer in pending_offers:
                offer.status = "auto_declined"
                offer.responded_at = responded_at
                offer.save(update_fields=["status", "responded_at"])

            message = (
                f"The {swap_request.get_role_title()} swap request for "
                f"{swap_request.original_date} was closed because that day is "
                "no longer scheduled."
            )
            url = reverse(
                "duty_roster:swap_request_detail",
                kwargs={"request_id": swap_request.pk},
            )
            recipients = [swap_request.requester]
            recipients.extend(offer.offered_by for offer in pending_offers)
            for recipient in recipients:
                _create_notification_if_not_exists(recipient, message, url=url)


def stale_swap_offer_message(offer, *, day_removed):
    """Message telling both parties why a pending swap offer was closed.

    ``day_removed`` selects between the proposed day being gone and the
    offerer no longer holding the duty on it.
    """
    swap_request = offer.swap_request
    proposed = offer.proposed_swap_date
    reason = (
        f"{proposed} is no longer scheduled"
        if day_removed
        else f"{offer.offered_by.full_display_name} no longer has that duty "
        f"on {proposed}"
    )
    return (
        f"{offer.offered_by.full_display_name}'s offer to swap {proposed} for "
        f"the {swap_request.get_role_title()} duty on "
        f"{swap_request.original_date} was closed because {reason}."
    )


def notify_stale_swap_offer(offer, *, day_removed):
    """Notify the requester and the offerer that a stale swap offer was closed."""
    swap_request = offer.swap_request
    message = stale_swap_offer_message(offer, day_removed=day_removed)
    url = reverse(
        "duty_roster:swap_request_detail",
        kwargs={"request_id": swap_request.pk},
    )
    for recipient in (swap_request.requester, offer.offered_by):
        _create_notification_if_not_exists(recipient, message, url=url)


def _decline_swap_offers_proposing_removed_day(removed_date):
    """Issue #1258: decline pending swap offers that propose a removed day.

    A swap offer names the day the requester would take in return by date
    only. Once that day is gone the offer cannot be honoured, and accepting
    it used to re-create the day. The offer's request stays open: its own
    day still exists and other offers remain valid.

    Runs after commit, like the request pass above, so a day deleted and
    recreated in one transaction keeps its offers.
    """
    DutyAssignment = apps.get_model("duty_roster", "DutyAssignment")
    DutySwapOffer = apps.get_model("duty_roster", "DutySwapOffer")

    if DutyAssignment.objects.filter(date=removed_date).exists():
        return

    with transaction.atomic():
        stale_offers = list(
            DutySwapOffer.objects.select_for_update(of=("self",))
            .filter(
                status="pending",
                offer_type="swap",
                proposed_swap_date=removed_date,
                swap_request__status="open",
            )
            .select_related("offered_by", "swap_request__requester")
            .order_by("pk")
        )
        responded_at = timezone.now()
        for offer in stale_offers:
            offer.status = "auto_declined"
            offer.responded_at = responded_at
            offer.save(update_fields=["status", "responded_at"])
            notify_stale_swap_offer(offer, day_removed=True)


@receiver(post_delete, sender="duty_roster.DutyAssignment")
def close_open_swap_requests_for_removed_day(sender, instance, **kwargs):
    """Issue #1054: swap requests must not outlive their duty day.

    DutySwapRequest references its duty day by date only, so no database
    cascade applies. This covers every removal path: the ad-hoc cancel view,
    the ad-hoc expiry job, roster publishing and Django admin.

    Issue #1258: pending swap offers that propose the removed day are then
    declined in a second pass, for the same reason.
    """
    if not is_safe_to_run_signals():
        return

    removed_date = instance.date

    def _close():
        try:
            _close_open_swap_requests_if_day_removed(removed_date)
        except Exception:
            logger.exception(
                "Failed closing open swap requests for removed duty day %s",
                removed_date,
            )
        # A separate pass with its own transaction: a failure here must not
        # roll back the request closing above.
        try:
            _decline_swap_offers_proposing_removed_day(removed_date)
        except Exception:
            logger.exception(
                "Failed declining swap offers that propose removed duty day %s",
                removed_date,
            )

    transaction.on_commit(_close)
