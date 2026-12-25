"""Issue #1054: open swap requests must not outlive a removed duty day.

A DutySwapRequest is tied to its duty day only by ``original_date`` (there is
no foreign key to DutyAssignment), so removing the day used to leave open
requests behind: still badged on the calendar, with no day left to act on.
"""

from datetime import date, timedelta

import pytest
from django.db import transaction
from django.urls import reverse

from duty_roster.models import DutyAssignment, DutySwapOffer, DutySwapRequest
from members.models import Member
from notifications.models import Notification
from siteconfig.models import MembershipStatus, SiteConfiguration


@pytest.fixture
def site_config(db):
    MembershipStatus.objects.update_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    return SiteConfiguration.objects.create(
        club_name="Test Soaring Club",
        club_nickname="Test Club",
        domain_name="test.manage2soar.com",
        club_abbreviation="TSC",
        schedule_tow_pilots=True,
        schedule_duty_officers=True,
        schedule_instructors=True,
        schedule_assistant_duty_officers=True,
    )


def _member(username, first_name):
    return Member.objects.create(
        username=username,
        first_name=first_name,
        last_name="Tester",
        email=f"{username}@example.com",
        membership_status="Full Member",
        towpilot=True,
    )


@pytest.fixture
def email_dev_mode_disabled(settings):
    settings.EMAIL_DEV_MODE = False
    settings.EMAIL_DEV_MODE_REDIRECT_TO = ""


@pytest.fixture
def alice(site_config):
    return _member("swap_removal_alice", "Alice")


@pytest.fixture
def bob(site_config):
    return _member("swap_removal_bob", "Bob")


@pytest.fixture
def duty_day():
    return date.today() + timedelta(days=14)


@pytest.fixture
def assignment(alice, duty_day):
    return DutyAssignment.objects.create(date=duty_day, tow_pilot=alice)


@pytest.fixture
def swap_request(alice, assignment):
    return DutySwapRequest.objects.create(
        requester=alice,
        original_date=assignment.date,
        role="TOW",
        request_type="general",
        status="open",
    )


@pytest.fixture
def pending_offer(bob, swap_request):
    return DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=bob,
        offer_type="cover",
        status="pending",
    )


@pytest.mark.django_db
def test_deleting_duty_day_cancels_open_request_and_declines_pending_offers(
    assignment, swap_request, pending_offer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        assignment.delete()

    swap_request.refresh_from_db()
    pending_offer.refresh_from_db()
    assert swap_request.status == "cancelled"
    assert pending_offer.status == "auto_declined"
    assert pending_offer.responded_at is not None


@pytest.mark.django_db
def test_requester_and_pending_offerer_are_notified_in_app(
    alice,
    bob,
    assignment,
    swap_request,
    pending_offer,
    django_capture_on_commit_callbacks,
):
    with django_capture_on_commit_callbacks(execute=True):
        assignment.delete()

    detail_url = reverse(
        "duty_roster:swap_request_detail", kwargs={"request_id": swap_request.pk}
    )
    for member in (alice, bob):
        notification = Notification.objects.get(user=member)
        assert "no longer scheduled" in notification.message
        assert notification.url == detail_url


@pytest.mark.django_db
def test_requests_for_other_dates_and_closed_requests_are_untouched(
    alice, assignment, swap_request, django_capture_on_commit_callbacks
):
    other_day = assignment.date + timedelta(days=7)
    DutyAssignment.objects.create(date=other_day, tow_pilot=alice)
    other_request = DutySwapRequest.objects.create(
        requester=alice,
        original_date=other_day,
        role="TOW",
        request_type="general",
        status="open",
    )
    fulfilled_request = DutySwapRequest.objects.create(
        requester=alice,
        original_date=assignment.date,
        role="TOW",
        request_type="general",
        status="fulfilled",
    )

    with django_capture_on_commit_callbacks(execute=True):
        assignment.delete()

    other_request.refresh_from_db()
    fulfilled_request.refresh_from_db()
    assert other_request.status == "open"
    assert fulfilled_request.status == "fulfilled"


@pytest.mark.django_db
def test_day_recreated_in_same_transaction_keeps_request_open(
    alice, assignment, swap_request, django_capture_on_commit_callbacks
):
    """Roster publishing clears a date range and recreates it in one transaction."""
    duty_date = assignment.date

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            DutyAssignment.objects.filter(date=duty_date).delete()
            DutyAssignment.objects.create(date=duty_date, tow_pilot=alice)

    swap_request.refresh_from_db()
    assert swap_request.status == "open"
    assert not Notification.objects.filter(user=alice).exists()


@pytest.mark.django_db
def test_cancelling_ad_hoc_ops_day_clears_calendar_swap_badge(
    client,
    alice,
    assignment,
    swap_request,
    email_dev_mode_disabled,
    django_capture_on_commit_callbacks,
):
    assignment.is_scheduled = False
    assignment.save(update_fields=["is_scheduled"])
    duty_date = assignment.date
    client.force_login(alice)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse(
                "duty_roster:calendar_cancel_ops_day",
                kwargs={
                    "year": duty_date.year,
                    "month": duty_date.month,
                    "day": duty_date.day,
                },
            ),
            {"reason": "Tow plane is down for maintenance."},
        )

    assert response.status_code == 200
    assert not DutyAssignment.objects.filter(date=duty_date).exists()
    swap_request.refresh_from_db()
    assert swap_request.status == "cancelled"
    assert not DutySwapRequest.objects.filter(
        status="open", original_date=duty_date
    ).exists()
