"""Issue #1054: open swap requests must not outlive a removed duty day.

A DutySwapRequest is tied to its duty day only by ``original_date`` (there is
no foreign key to DutyAssignment), so removing the day used to leave open
requests behind: still badged on the calendar, with no day left to act on.
"""

from datetime import date, timedelta

import pytest
from django.db import transaction
from django.urls import reverse

from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutySwapOffer,
    DutySwapRequest,
)
from duty_roster.views_swap import _accept_offer_and_finalize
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


# ---------------------------------------------------------------------------
# Issue #1258: a pending swap offer must not outlive the day it proposes.
#
# A swap offer names the day the requester would take in return
# (``proposed_swap_date``), again by date only. If that day is removed the
# offer used to stay pending, and accepting it re-created the removed day.
# ---------------------------------------------------------------------------


@pytest.fixture
def proposed_day(duty_day):
    return duty_day + timedelta(days=7)


@pytest.fixture
def proposed_assignment(bob, proposed_day):
    return DutyAssignment.objects.create(date=proposed_day, tow_pilot=bob)


@pytest.fixture
def swap_offer(bob, swap_request, proposed_assignment):
    return DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=bob,
        offer_type="swap",
        proposed_swap_date=proposed_assignment.date,
        status="pending",
    )


@pytest.mark.django_db
def test_deleting_proposed_day_declines_pending_swap_offer(
    swap_request, proposed_assignment, swap_offer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    swap_offer.refresh_from_db()
    swap_request.refresh_from_db()
    assert swap_offer.status == "auto_declined"
    assert swap_offer.responded_at is not None
    # The requester's own day still exists, so the request stays open.
    assert swap_request.status == "open"


@pytest.mark.django_db
def test_offerer_and_requester_are_notified_when_proposed_day_is_removed(
    alice,
    bob,
    swap_request,
    proposed_assignment,
    swap_offer,
    django_capture_on_commit_callbacks,
):
    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    detail_url = reverse(
        "duty_roster:swap_request_detail", kwargs={"request_id": swap_request.pk}
    )
    for member in (alice, bob):
        notification = Notification.objects.get(user=member)
        # The offer-level message, not the request-level one from #1054: it
        # names the offerer and the removed day.
        assert "Bob" in notification.message
        assert str(proposed_assignment.date) in notification.message
        assert "no longer scheduled" in notification.message
        assert notification.url == detail_url


@pytest.mark.django_db
def test_swap_offer_for_another_day_is_untouched_when_a_day_is_removed(
    swap_request, proposed_assignment, django_capture_on_commit_callbacks
):
    carol = _member("swap_removal_carol", "Carol")
    later_day = proposed_assignment.date + timedelta(days=7)
    DutyAssignment.objects.create(date=later_day, tow_pilot=carol)
    offer = DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=carol,
        offer_type="swap",
        proposed_swap_date=later_day,
    )

    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    offer.refresh_from_db()
    assert offer.status == "pending"
    assert not Notification.objects.exists()


@pytest.mark.django_db
def test_already_withdrawn_swap_offer_is_untouched_when_its_day_is_removed(
    bob, swap_request, proposed_assignment, django_capture_on_commit_callbacks
):
    offer = DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=bob,
        offer_type="swap",
        proposed_swap_date=proposed_assignment.date,
        status="withdrawn",
    )

    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    offer.refresh_from_db()
    assert offer.status == "withdrawn"
    assert offer.responded_at is None
    assert not Notification.objects.exists()


@pytest.mark.django_db
def test_pending_swap_offer_on_closed_request_is_untouched_when_its_day_is_removed(
    alice, bob, swap_request, proposed_assignment, django_capture_on_commit_callbacks
):
    swap_request.status = "expired"
    swap_request.save(update_fields=["status"])
    offer = DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=bob,
        offer_type="swap",
        proposed_swap_date=proposed_assignment.date,
    )

    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    offer.refresh_from_db()
    assert offer.status == "pending"
    assert not Notification.objects.exists()


@pytest.mark.django_db
def test_removed_day_with_its_own_request_and_proposed_by_another_offer(
    alice, bob, swap_request, proposed_assignment, django_capture_on_commit_callbacks
):
    """The removed day is Bob's own request day and the day he offered Alice."""
    offer_on_alices_request = DutySwapOffer.objects.create(
        swap_request=swap_request,
        offered_by=bob,
        offer_type="swap",
        proposed_swap_date=proposed_assignment.date,
    )
    bobs_request = DutySwapRequest.objects.create(
        requester=bob,
        original_date=proposed_assignment.date,
        role="TOW",
        request_type="general",
        status="open",
    )

    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()

    bobs_request.refresh_from_db()
    swap_request.refresh_from_db()
    offer_on_alices_request.refresh_from_db()
    assert bobs_request.status == "cancelled"
    assert swap_request.status == "open"
    assert offer_on_alices_request.status == "auto_declined"
    # Bob hears about both his request and his offer; Alice only about the offer.
    assert Notification.objects.filter(user=bob).count() == 2
    assert Notification.objects.filter(user=alice).count() == 1


@pytest.mark.django_db
def test_failure_declining_offers_does_not_undo_closing_requests(
    assignment, swap_request, monkeypatch, django_capture_on_commit_callbacks
):
    """The #1258 pass must not be able to roll back the #1054 pass."""

    def _boom(removed_date):
        raise RuntimeError("offer pass failed")

    monkeypatch.setattr(
        "duty_roster.signals._decline_swap_offers_proposing_removed_day", _boom
    )

    with django_capture_on_commit_callbacks(execute=True):
        assignment.delete()

    swap_request.refresh_from_db()
    assert swap_request.status == "cancelled"


@pytest.mark.django_db
def test_proposed_day_recreated_in_same_transaction_keeps_offer_pending(
    bob, proposed_assignment, swap_offer, django_capture_on_commit_callbacks
):
    """Roster publishing clears a date range and recreates it in one transaction."""
    proposed_date = proposed_assignment.date

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            DutyAssignment.objects.filter(date=proposed_date).delete()
            DutyAssignment.objects.create(date=proposed_date, tow_pilot=bob)

    swap_offer.refresh_from_db()
    assert swap_offer.status == "pending"
    assert not Notification.objects.filter(user=bob).exists()


@pytest.mark.django_db
def test_accepting_swap_offer_for_removed_day_does_not_recreate_the_day(
    alice, assignment, swap_request, proposed_assignment, swap_offer
):
    """The accept path must hold on its own, e.g. when the removal handler was
    skipped (a data load) or failed (its errors are logged, not raised)."""
    proposed_date = proposed_assignment.date
    # Deleted inside the test transaction, which never commits: the on-commit
    # removal handler does not run, so the offer is still pending.
    DutyAssignment.objects.filter(date=proposed_date).delete()

    accepted = _accept_offer_and_finalize(swap_request, swap_offer)

    assert accepted is False
    assert not DutyAssignment.objects.filter(date=proposed_date).exists()
    swap_offer.refresh_from_db()
    swap_request.refresh_from_db()
    assignment.refresh_from_db()
    assert swap_offer.status == "auto_declined"
    assert swap_request.status == "open"
    assert swap_request.accepted_offer is None
    assert assignment.tow_pilot == alice


@pytest.mark.django_db
def test_offerer_is_notified_when_accepting_finds_the_proposed_day_removed(
    bob,
    swap_request,
    proposed_assignment,
    swap_offer,
    django_capture_on_commit_callbacks,
):
    proposed_date = proposed_assignment.date
    DutyAssignment.objects.filter(date=proposed_date).delete()

    with django_capture_on_commit_callbacks(execute=True):
        _accept_offer_and_finalize(swap_request, swap_offer)

    notification = Notification.objects.get(user=bob)
    assert str(proposed_date) in notification.message
    assert "no longer scheduled" in notification.message


@pytest.mark.django_db
def test_accepting_swap_offer_when_offerer_no_longer_holds_the_proposed_day(
    alice, bob, assignment, swap_request, proposed_assignment, swap_offer
):
    """Second #1258 variant: the day exists but was reassigned to someone else.

    Accepting used to overwrite whoever now holds the role on that day.
    """
    carol = _member("swap_removal_carol", "Carol")
    proposed_assignment.tow_pilot = carol
    proposed_assignment.save(update_fields=["tow_pilot"])

    accepted = _accept_offer_and_finalize(swap_request, swap_offer)

    assert accepted is False
    proposed_assignment.refresh_from_db()
    assignment.refresh_from_db()
    swap_offer.refresh_from_db()
    swap_request.refresh_from_db()
    assert proposed_assignment.tow_pilot == carol
    assert assignment.tow_pilot == alice
    assert swap_offer.status == "auto_declined"
    assert swap_request.status == "open"


@pytest.mark.django_db
def test_both_members_are_notified_when_accepting_finds_the_day_reassigned(
    alice,
    bob,
    swap_request,
    proposed_assignment,
    swap_offer,
    django_capture_on_commit_callbacks,
):
    carol = _member("swap_removal_carol", "Carol")
    proposed_assignment.tow_pilot = carol
    proposed_assignment.save(update_fields=["tow_pilot"])

    with django_capture_on_commit_callbacks(execute=True):
        _accept_offer_and_finalize(swap_request, swap_offer)

    for member in (alice, bob):
        notification = Notification.objects.get(user=member)
        assert "no longer has that duty" in notification.message
        assert str(proposed_assignment.date) in notification.message


@pytest.mark.django_db
@pytest.mark.parametrize(
    "holder_is_offerer, accepted_expected",
    [(True, True), (False, False)],
)
def test_dynamic_role_swap_offer_is_accepted_only_if_offerer_holds_the_role(
    alice, bob, assignment, proposed_assignment, holder_is_offerer, accepted_expected
):
    """Dynamic roles are held through DutyAssignmentRole rows, not the legacy
    columns, so the accept-time check has to look there."""
    carol = _member("swap_removal_carol", "Carol")
    DutyAssignmentRole.objects.create(
        assignment=assignment, role_key="launch_coord", member=alice
    )
    DutyAssignmentRole.objects.create(
        assignment=proposed_assignment,
        role_key="launch_coord",
        member=bob if holder_is_offerer else carol,
    )
    dynamic_request = DutySwapRequest.objects.create(
        requester=alice,
        original_date=assignment.date,
        role="DYNAMIC",
        dynamic_role_key="launch_coord",
        dynamic_role_label="Launch Coordinator",
        request_type="general",
        status="open",
    )
    offer = DutySwapOffer.objects.create(
        swap_request=dynamic_request,
        offered_by=bob,
        offer_type="swap",
        proposed_swap_date=proposed_assignment.date,
    )

    accepted = _accept_offer_and_finalize(dynamic_request, offer)

    assert accepted is accepted_expected
    proposed_row = DutyAssignmentRole.objects.get(
        assignment=proposed_assignment, role_key="launch_coord"
    )
    # Accepted: the requester takes the offerer's day. Refused: the current
    # holder keeps it.
    assert proposed_row.member == (alice if accepted_expected else carol)
    offer.refresh_from_db()
    assert offer.status == ("accepted" if accepted_expected else "auto_declined")


@pytest.mark.django_db
def test_swap_offer_is_still_accepted_when_offerer_holds_the_proposed_day(
    alice, bob, assignment, swap_request, proposed_assignment, swap_offer
):
    accepted = _accept_offer_and_finalize(swap_request, swap_offer)

    assert accepted is True
    assignment.refresh_from_db()
    proposed_assignment.refresh_from_db()
    assert assignment.tow_pilot == bob
    assert proposed_assignment.tow_pilot == alice


@pytest.mark.django_db
def test_accept_view_refuses_swap_offer_for_removed_day(
    client,
    alice,
    swap_request,
    proposed_assignment,
    swap_offer,
    email_dev_mode_disabled,
):
    proposed_date = proposed_assignment.date
    DutyAssignment.objects.filter(date=proposed_date).delete()
    client.force_login(alice)

    response = client.post(
        reverse("duty_roster:accept_swap_offer", kwargs={"offer_id": swap_offer.pk}),
        follow=True,
    )

    assert response.redirect_chain[-1][0] == reverse(
        "duty_roster:swap_request_detail", kwargs={"request_id": swap_request.pk}
    )
    assert "no longer available" in response.content.decode()
    assert not DutyAssignment.objects.filter(date=proposed_date).exists()


@pytest.mark.django_db
def test_member_can_offer_again_after_their_offer_was_auto_declined(
    client,
    alice,
    bob,
    swap_request,
    proposed_assignment,
    swap_offer,
    email_dev_mode_disabled,
    django_capture_on_commit_callbacks,
):
    """The request stays open, so the member whose day was removed through no
    action of their own must not be locked out of offering again."""
    with django_capture_on_commit_callbacks(execute=True):
        proposed_assignment.delete()
    client.force_login(bob)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse(
                "duty_roster:make_swap_offer", kwargs={"request_id": swap_request.pk}
            ),
            {"offer_type": "cover", "proposed_swap_date": "", "notes": ""},
        )

    assert response.status_code == 302
    swap_request.refresh_from_db()
    assert swap_request.status == "fulfilled"
    assert swap_request.accepted_offer.offered_by == bob
    assert swap_request.accepted_offer.offer_type == "cover"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "offer_status, listed",
    [
        ("auto_declined", True),
        ("pending", False),
        ("declined", False),
        ("withdrawn", False),
    ],
)
def test_open_requests_list_shows_request_again_only_after_auto_decline(
    client, bob, swap_request, proposed_assignment, swap_offer, offer_status, listed
):
    """The "help others" list hides requests a member has already answered;
    an auto-declined offer must not keep the request hidden from them."""
    swap_offer.status = offer_status
    swap_offer.save(update_fields=["status"])
    client.force_login(bob)

    response = client.get(reverse("duty_roster:open_swap_requests"))

    assert response.status_code == 200
    assert (swap_request in response.context["open_requests"]) is listed
