"""Focused tests for the split-request email outbox delivery path.

These cover the behaviors ``process_split_email_outbox`` is responsible for:
delivering queued invitations, backing off and retrying on SMTP failures,
skipping obsolete invitations, and notifying each treasurer-override
recipient with a separate single-recipient email.
"""

from datetime import timedelta
from time import monotonic
from unittest.mock import patch

import pytest
from django.utils import timezone

from logsheet.models import Flight, FlightSplitEmailOutbox, FlightSplitRequest
from logsheet.utils.split_email import process_split_email_outbox, queue_split_email


def run_outbox(limit=10):
    """Process due jobs with a generous deadline (tests assert on backoff)."""
    return process_split_email_outbox(limit=limit, deadline=monotonic() + 60)


def make_split_request(flight, requester, requested_member, **overrides):
    defaults = {
        "split_type": "even",
        "allocation_version": 1,
        "expires_at": timezone.now() + timedelta(days=7),
    }
    defaults.update(overrides)
    return FlightSplitRequest.objects.create(
        flight=flight,
        requester=requester,
        requested_member=requested_member,
        **defaults,
    )


@pytest.fixture
def members_with_email(active_member, another_member):
    active_member.email = "active.member@example.com"
    active_member.save(update_fields=["email"])
    another_member.email = "another.member@example.com"
    another_member.save(update_fields=["email"])
    return active_member, another_member


@pytest.fixture
def split_flight(logsheet_with_flights):
    return Flight.objects.filter(logsheet=logsheet_with_flights).get()


@pytest.mark.django_db
def test_pending_request_queues_single_job_for_requested_member(
    members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)

    queue_split_email(split_request)

    jobs = FlightSplitEmailOutbox.objects.filter(split_request=split_request)
    assert jobs.count() == 1
    job = jobs.get()
    # The requester is NOT notified about their own pending request.
    assert job.recipient == payer
    assert job.request_status == FlightSplitRequest.Status.PENDING
    assert job.processed_at is None


@patch("logsheet.utils.split_email.send_mail", return_value=1)
@pytest.mark.django_db
def test_successful_delivery_marks_job_processed(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    queue_split_email(split_request)

    run_outbox()

    assert mock_send_mail.call_count == 1
    kwargs = mock_send_mail.call_args.kwargs
    assert kwargs["subject"] == "Flight cost split approval requested"
    # One email per job, addressed only to that job's recipient.
    assert kwargs["recipient_list"] == [payer.email]

    job = FlightSplitEmailOutbox.objects.get()
    assert job.processed_at is not None
    assert job.attempt_count == 1
    assert job.next_attempt_at is None


@patch("logsheet.utils.split_email.send_mail")
@pytest.mark.django_db
def test_smtp_failure_backs_off_then_retries(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    queue_split_email(split_request)
    mock_send_mail.side_effect = [OSError("SMTP down"), OSError("SMTP still down"), 1]

    # First failure: the job stays unprocessed and backs off ~10 minutes.
    run_outbox()
    job = FlightSplitEmailOutbox.objects.get()
    assert job.processed_at is None
    assert job.attempt_count == 1
    first_delay = job.next_attempt_at - timezone.now()
    assert timedelta(minutes=9) < first_delay <= timedelta(minutes=11)

    # The job is not due again until the backoff has elapsed.
    run_outbox()
    assert mock_send_mail.call_count == 1

    # Second failure: the backoff doubles.
    FlightSplitEmailOutbox.objects.filter(pk=job.pk).update(
        next_attempt_at=timezone.now() - timedelta(seconds=1)
    )
    run_outbox()
    job.refresh_from_db()
    assert job.processed_at is None
    assert job.attempt_count == 2
    second_delay = job.next_attempt_at - timezone.now()
    assert timedelta(minutes=19) < second_delay <= timedelta(minutes=21)

    # Once the backend recovers, the queued invitation goes out.
    FlightSplitEmailOutbox.objects.filter(pk=job.pk).update(
        next_attempt_at=timezone.now() - timedelta(seconds=1)
    )
    run_outbox()
    job.refresh_from_db()
    assert job.processed_at is not None
    assert job.attempt_count == 3
    assert job.next_attempt_at is None
    assert mock_send_mail.call_count == 3


@patch("logsheet.utils.split_email.send_mail", return_value=0)
@pytest.mark.django_db
def test_backend_reporting_no_delivery_backs_off(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    queue_split_email(split_request)

    run_outbox()

    job = FlightSplitEmailOutbox.objects.get()
    assert job.processed_at is None
    assert job.attempt_count == 1
    assert job.next_attempt_at is not None


@patch("logsheet.utils.split_email.send_mail", return_value=1)
@pytest.mark.django_db
def test_cancelled_request_skips_queued_invitation(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    queue_split_email(split_request)

    split_request.status = FlightSplitRequest.Status.CANCELLED
    split_request.save(update_fields=["status"])
    run_outbox()

    assert not mock_send_mail.called
    job = FlightSplitEmailOutbox.objects.get()
    # The obsolete job is consumed without sending, and not retried.
    assert job.processed_at is not None
    assert job.next_attempt_at is None


@patch("logsheet.utils.split_email.send_mail", return_value=1)
@pytest.mark.django_db
def test_expired_request_skips_queued_invitation(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    queue_split_email(split_request)

    split_request.expires_at = timezone.now() - timedelta(seconds=1)
    split_request.save(update_fields=["expires_at"])
    run_outbox()

    assert not mock_send_mail.called
    job = FlightSplitEmailOutbox.objects.get()
    assert job.processed_at is not None
    assert job.next_attempt_at is None


@patch("logsheet.utils.split_email.send_mail", return_value=1)
@pytest.mark.django_db
def test_resolution_goes_to_requester_only(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    split_request.status = FlightSplitRequest.Status.ACCEPTED
    split_request.resolution_reason = "Payer accepted the split."
    split_request.save(update_fields=["status", "resolution_reason"])

    queue_split_email(split_request)

    jobs = FlightSplitEmailOutbox.objects.filter(split_request=split_request)
    assert jobs.count() == 1
    assert jobs.get().recipient == requester

    run_outbox()

    assert mock_send_mail.call_count == 1
    kwargs = mock_send_mail.call_args.kwargs
    assert kwargs["subject"] == "Flight cost split request accepted"
    assert kwargs["recipient_list"] == [requester.email]


@patch("logsheet.utils.split_email.send_mail", return_value=1)
@pytest.mark.django_db
def test_treasurer_override_notifies_both_parties_separately(
    mock_send_mail, members_with_email, split_flight
):
    requester, payer = members_with_email
    split_request = make_split_request(split_flight, requester, payer)
    split_request.status = FlightSplitRequest.Status.ACCEPTED
    split_request.resolution_reason = "Treasurer override by treasurer_user"
    split_request.save(update_fields=["status", "resolution_reason"])

    queue_split_email(split_request)

    jobs = FlightSplitEmailOutbox.objects.filter(split_request=split_request)
    assert jobs.count() == 2
    assert set(jobs.values_list("recipient", flat=True)) == {
        requester.pk,
        payer.pk,
    }

    run_outbox()

    # Two separate emails, each with a single-entry recipient list, so
    # neither party sees the other's address.
    assert mock_send_mail.call_count == 2
    recipient_lists = {
        tuple(call.kwargs["recipient_list"]) for call in mock_send_mail.call_args_list
    }
    assert recipient_lists == {(requester.email,), (payer.email,)}
    for call in mock_send_mail.call_args_list:
        assert call.kwargs["subject"] == "Flight cost split request accepted"
    bodies = " ".join(
        call.kwargs["message"] + call.kwargs["html_message"]
        for call in mock_send_mail.call_args_list
    )
    assert "treasurer approved" in bodies

    for job in FlightSplitEmailOutbox.objects.filter(split_request=split_request):
        assert job.processed_at is not None
