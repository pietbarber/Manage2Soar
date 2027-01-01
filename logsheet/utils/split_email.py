"""Queue and deliver split request notifications outside the web request."""

import logging
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.core.mail import (  # noqa: TID251 -- preserve outbox SMTP timeout.
    get_connection,
)
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from logsheet.models import FlightSplitEmailOutbox, FlightSplitRequest
from siteconfig.models import SiteConfiguration
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import get_canonical_url

logger = logging.getLogger(__name__)
SMTP_TIMEOUT_SECONDS = 15


def queue_split_email(split_request):
    """Call inside the transaction that saves the split request change."""
    recipients = [
        (
            split_request.requested_member
            if split_request.status == FlightSplitRequest.Status.PENDING
            else split_request.requester
        )
    ]
    if (
        split_request.status == FlightSplitRequest.Status.ACCEPTED
        and split_request.resolution_reason.startswith("Treasurer override by ")
    ):
        recipients.append(split_request.requested_member)
    FlightSplitEmailOutbox.objects.bulk_create(
        [
            FlightSplitEmailOutbox(
                split_request=split_request,
                request_status=split_request.status,
                recipient=recipient,
            )
            for recipient in dict.fromkeys(recipients)
        ]
    )


def due_split_email_jobs():
    return FlightSplitEmailOutbox.objects.filter(processed_at__isnull=True).filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=timezone.now())
    )


def process_split_email_outbox(limit, *, deadline):
    jobs = due_split_email_jobs()
    job_ids = list(
        jobs.order_by("attempt_count", "queued_at", "pk").values_list("pk", flat=True)[
            :limit
        ]
    )
    for job_id in job_ids:
        if monotonic() >= deadline:
            break
        with transaction.atomic():
            job = (
                jobs.select_for_update(skip_locked=True, of=("self",))
                .select_related(
                    "split_request__requester",
                    "split_request__requested_member",
                    "recipient",
                )
                .filter(pk=job_id)
                .first()
            )
            if job is None:
                continue

            split_request = job.split_request
            job.attempt_count += 1
            try:
                # An approval invitation is obsolete if the request has since
                # been decided, replaced, or expired while waiting in the queue.
                if job.request_status == FlightSplitRequest.Status.PENDING:
                    if (
                        split_request.status == FlightSplitRequest.Status.PENDING
                        and split_request.expires_at > timezone.now()
                    ):
                        sent = _send_split_request_email(
                            split_request, recipient=job.recipient
                        )
                    else:
                        logger.info("Skipping obsolete split invitation job %s", job.pk)
                        sent = None
                else:
                    sent = _send_split_request_resolution_email(
                        split_request, recipient=job.recipient
                    )
                if sent == 0:
                    raise RuntimeError("Email backend reported no delivery")
            except Exception:
                delay_minutes = 10 * 2 ** min(job.attempt_count - 1, 4)
                job.next_attempt_at = timezone.now() + timedelta(minutes=delay_minutes)
                logger.exception(
                    "Split email job %s failed (attempt %s); next attempt after %s",
                    job.pk,
                    job.attempt_count,
                    job.next_attempt_at,
                )
            else:
                job.processed_at = timezone.now()
                job.next_attempt_at = None
            job.save(update_fields=["attempt_count", "processed_at", "next_attempt_at"])


def _send_split_request_email(split_request, *, recipient=None):
    """Notify the proposed payer of a new split request."""
    recipient = recipient or split_request.requested_member
    if not recipient.email:
        raise RuntimeError("Split request recipient has no email address.")
    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url(config)
    request_url = f"{site_url.rstrip('/')}{reverse('logsheet:flight_split_request_detail', args=[split_request.token])}"
    flight_url = f"{site_url.rstrip('/')}{reverse('logsheet:flight_view', args=[split_request.flight_id])}"
    context = _split_request_email_context(
        split_request,
        config=config,
        site_url=site_url,
        request_url=request_url,
        flight_url=flight_url,
        title="Flight split approval requested",
        intro=(
            f"{split_request.requester.get_full_name() or split_request.requester.username} "
            f"asked you to approve a {split_request.get_split_type_display().lower()} split."
        ),
        action_label="Review split request",
    )
    return send_mail(
        subject="Flight cost split approval requested",
        message=render_to_string("logsheet/emails/flight_split_request.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[recipient.email],
        fail_silently=False,
        connection=get_connection(timeout=SMTP_TIMEOUT_SECONDS),
        html_message=render_to_string(
            "logsheet/emails/flight_split_request.html", context
        ),
    )


def _send_split_request_resolution_email(split_request, *, recipient=None):
    recipient = recipient or split_request.requester
    status = split_request.get_status_display()
    treasurer_approval = (
        split_request.status == FlightSplitRequest.Status.ACCEPTED
        and split_request.resolution_reason.startswith("Treasurer override by ")
    )
    if not recipient.email:
        raise RuntimeError("Split request requester has no email address.")
    config = SiteConfiguration.objects.first()
    site_url = get_canonical_url(config)
    request_url = f"{site_url.rstrip('/')}{reverse('logsheet:flight_split_request_detail', args=[split_request.token])}"
    flight_url = f"{site_url.rstrip('/')}{reverse('logsheet:flight_view', args=[split_request.flight_id])}"
    context = _split_request_email_context(
        split_request,
        config=config,
        site_url=site_url,
        request_url=request_url,
        flight_url=flight_url,
        title=f"Flight split request {status.lower()}",
        intro=(
            "A treasurer approved this flight split request and updated the flight charges."
            if treasurer_approval
            else f"Your flight split request was {status.lower()}."
        ),
        action_label="View split request",
        resolution_reason=split_request.resolution_reason,
    )
    return send_mail(
        subject=f"Flight cost split request {status.lower()}",
        message=render_to_string(
            "logsheet/emails/flight_split_resolution.txt", context
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[recipient.email],
        fail_silently=False,
        connection=get_connection(timeout=SMTP_TIMEOUT_SECONDS),
        html_message=render_to_string(
            "logsheet/emails/flight_split_resolution.html", context
        ),
    )


def _split_request_email_context(
    split_request,
    *,
    config,
    site_url,
    request_url,
    flight_url,
    title,
    intro,
    action_label,
    resolution_reason="",
):
    return {
        "split_request": split_request,
        "club_name": config.club_name if config else "Soaring Club",
        "club_logo_url": get_absolute_club_logo_url(config),
        "site_url": site_url,
        "request_url": request_url,
        "flight_url": flight_url,
        "title": title,
        "intro": intro,
        "action_label": action_label,
        "resolution_reason": resolution_reason,
    }
