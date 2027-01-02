"""Publishing a roster keeps what members have booked on its days (#1308).

A day that stays in the roster is updated in place, so the instruction
requests that hang off its ``DutyAssignment`` survive. A day that is dropped
from the roster while members have instruction requests or glider
reservations on it is only removed after the publisher confirms, and those
members are then told that the day and their bookings are cancelled. Glider
reservations dated before today are the exception: removing their day leaves
them as they are, and the publisher is told that they were kept.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from duty_roster import roster_publish
from duty_roster.forms import InstructionRequestForm
from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyRoleDefinition,
    GliderReservation,
    InstructionSlot,
)
from duty_roster.views import _removed_dates_session_key
from logsheet.models import Airfield, Glider
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration

# Two operating days a month ahead, a week apart, and the range around them.
DAY_ONE = timezone.localdate() + timedelta(days=30)
DAY_TWO = DAY_ONE + timedelta(days=7)
RANGE_START = DAY_ONE - timedelta(days=2)
RANGE_END = DAY_TWO + timedelta(days=2)
OUTSIDE_RANGE = RANGE_END + timedelta(days=10)
# An operating day that has already gone by.
PAST_DAY = timezone.localdate() - timedelta(days=3)

pytestmark = pytest.mark.django_db


def make_member(username, **extra):
    return Member.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="testpass123",
        first_name=username.capitalize(),
        last_name="Member",
        is_active=True,
        membership_status="Full Member",
        joined_club=timezone.localdate(),
        **extra,
    )


def booking_keys(*days):
    """What the confirmation form posts back: every booking on ``days``."""
    assignments = DutyAssignment.objects.filter(date__in=days)
    removed = roster_publish.collect_removed_days(assignments)
    return ",".join(key for day in removed for key in day.booking_keys)


def shown_messages(response, level=None):
    """The messages the response carries; with ``level``, only those at it."""
    return [
        str(message)
        for message in get_messages(response.wsgi_request)
        if level is None or message.level_tag == level
    ]


def kept_notices(response):
    """The info messages saying that reservations on a past day were kept."""
    return [
        message for message in shown_messages(response, "info") if "kept" in message
    ]


def notification_pks():
    """Every notification there is, to compare before and after a publish."""
    return set(Notification.objects.values_list("pk", flat=True))


def long_date(day):
    """The date as the notices and the publisher's messages write it."""
    return day.strftime("%A, %B %-d, %Y")


@pytest.fixture
def clock(monkeypatch):
    """Return ``set_today(day)``: ``timezone.localdate()`` then returns ``day``.

    Calling it again moves the date, which is how a test lets midnight pass
    between two steps.
    """
    real_localdate = timezone.localdate

    def set_today(day):
        monkeypatch.setattr(
            timezone,
            "localdate",
            lambda value=None, tz=None: (
                day if value is None else real_localdate(value, tz)
            ),
        )

    return set_today


@pytest.fixture(autouse=True)
def email_dev_mode_disabled(settings):
    settings.EMAIL_DEV_MODE = False
    settings.EMAIL_DEV_MODE_REDIRECT_TO = ""


@pytest.fixture
def site_config():
    # With no role scheduled the view has nothing to propose and returns early.
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        schedule_instructors=True,
        schedule_duty_officers=True,
    )


@pytest.fixture
def airfield():
    return Airfield.objects.create(name="Test Field", identifier="TEST")


@pytest.fixture
def rostermeister(site_config):
    user = make_member("rm1308")
    user.rostermeister = True
    user.save()
    user._sync_groups()
    return user


@pytest.fixture
def instructor(site_config):
    return make_member("teacher", instructor=True)


@pytest.fixture
def other_instructor(site_config):
    return make_member("mentor", instructor=True)


@pytest.fixture
def student(site_config):
    return make_member("student")


@pytest.fixture
def second_student(site_config):
    return make_member("pupil")


@pytest.fixture
def glider():
    return Glider.objects.create(
        make="Schleicher",
        model="ASK-21",
        n_number="N1308",
        competition_number="38",
        seats=2,
        is_active=True,
        club_owned=True,
    )


@pytest.fixture
def publisher(client, rostermeister, airfield):
    """Return ``publish(entries, **post)``: store a draft, then POST publish.

    ``range_start`` and ``range_end`` replace the default draft range.
    """
    client.login(username="rm1308", password="testpass123")
    url = reverse("duty_roster:propose_roster")

    def publish(entries, range_start=RANGE_START, range_end=RANGE_END, **post):
        session = client.session
        session["proposed_roster"] = [
            {"date": day.isoformat(), "slots": slots, "diagnostics": {}}
            for day, slots in entries
        ]
        session["proposed_roster_range"] = {
            "start_date": range_start.isoformat(),
            "end_date": range_end.isoformat(),
        }
        session.save()
        with patch(
            "duty_roster.utils.email.send_roster_published_notifications",
            return_value={"sent_count": 0, "errors": []},
        ):
            return client.post(url, {"action": "publish", **post})

    return publish


def request_instruction(assignment, member, instructor, **extra):
    return InstructionSlot.objects.create(
        assignment=assignment,
        student=member,
        instructor=instructor,
        instruction_types=["general"],
        **extra,
    )


def reserve(glider, member, day):
    return GliderReservation.objects.create(
        member=member,
        glider=glider,
        date=day,
        reservation_type="solo",
        time_preference="morning",
    )


# ---------------------------------------------------------------------------
# Days that stay in the roster
# ---------------------------------------------------------------------------


def test_republishing_a_day_keeps_its_instruction_requests(
    publisher, airfield, instructor, student, second_student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    first = request_instruction(assignment, student, instructor)
    second = request_instruction(
        assignment,
        second_student,
        instructor,
        status="confirmed",
        instructor_response="accepted",
        student_notes="Pattern work",
    )
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    assert response.status_code == 302
    assert DutyAssignment.objects.get(date=DAY_ONE).pk == assignment.pk
    kept = {
        slot.pk: slot for slot in InstructionSlot.objects.filter(assignment=assignment)
    }
    assert set(kept) == {first.pk, second.pk}
    assert kept[first.pk].student == student
    assert kept[second.pk].status == "confirmed"
    assert kept[second.pk].instructor_response == "accepted"
    assert kept[second.pk].student_notes == "Pattern work"
    assert mail.outbox == []


def test_changing_the_crew_keeps_the_requests_and_replaces_the_crew(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        duty_officer=instructor,
    )
    slot = request_instruction(assignment, student, instructor)

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assignment.refresh_from_db()
    assert assignment.instructor == other_instructor
    # A role the new draft leaves empty is cleared, not left over.
    assert assignment.duty_officer is None
    assert InstructionSlot.objects.filter(pk=slot.pk, assignment=assignment).exists()
    assert list(
        DutyAssignmentRole.objects.filter(assignment=assignment).values_list(
            "role_key", "member_id"
        )
    ) == [("instructor", other_instructor.pk)]


def test_republishing_keeps_the_details_the_draft_does_not_carry(
    publisher, airfield, instructor, other_instructor
):
    other_field = Airfield.objects.create(name="Away Field", identifier="AWAY")
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=other_field,
        instructor=instructor,
        surge_instructor=other_instructor,
        notes="Briefing at nine",
    )

    publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    assignment.refresh_from_db()
    assert assignment.notes == "Briefing at nine"
    assert assignment.location == other_field
    assert assignment.surge_instructor == other_instructor


def test_publishing_over_an_ad_hoc_day_makes_it_a_scheduled_day(
    publisher, airfield, instructor, student
):
    """Otherwise the ad-hoc expiry job deletes the day and its requests."""
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, is_scheduled=False, is_confirmed=False
    )
    slot = request_instruction(assignment, student, instructor)

    publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    assignment.refresh_from_db()
    assert assignment.is_scheduled is True
    assert assignment.is_confirmed is True
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()


def test_a_surge_role_the_draft_leaves_empty_is_cleared(
    publisher, airfield, instructor, other_instructor
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
    )

    publisher([(DAY_ONE, {"instructor": str(instructor.pk), "surge_instructor": ""})])

    assignment.refresh_from_db()
    assert assignment.instructor == instructor
    assert assignment.surge_instructor is None


def test_surge_crew_who_become_the_primary_crew_are_not_listed_twice(
    publisher, airfield, instructor, other_instructor
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
    )

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assignment.refresh_from_db()
    assert assignment.instructor == other_instructor
    assert assignment.surge_instructor is None


def test_publishing_the_same_draft_twice_changes_nothing(
    publisher, instructor, student
):
    entries = [(DAY_ONE, {"instructor": str(instructor.pk)}), (DAY_TWO, {})]
    publisher(entries)
    first_ids = dict(DutyAssignment.objects.values_list("date", "pk"))
    slot = request_instruction(
        DutyAssignment.objects.get(date=DAY_ONE), student, instructor
    )

    response = publisher(entries)

    assert response.status_code == 302
    assert dict(DutyAssignment.objects.values_list("date", "pk")) == first_ids
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()


def test_new_days_are_created_and_days_outside_the_range_are_untouched(
    publisher, airfield, instructor, student
):
    outside = DutyAssignment.objects.create(
        date=OUTSIDE_RANGE, location=airfield, instructor=instructor
    )
    slot = request_instruction(outside, student, instructor)

    publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    created = DutyAssignment.objects.get(date=DAY_ONE)
    assert created.instructor == instructor
    assert created.location == airfield
    assert DutyAssignment.objects.filter(pk=outside.pk).exists()
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()


def test_republishing_replaces_dynamic_role_rows_without_duplicating_them(
    publisher, site_config, instructor, other_instructor
):
    site_config.enable_dynamic_duty_roles = True
    site_config.save()
    DutyRoleDefinition.objects.create(
        site_configuration=site_config,
        key="am_tow",
        display_name="AM Tow",
        is_active=True,
        sort_order=10,
    )
    publisher([(DAY_ONE, {"am_tow": str(instructor.pk)})])
    assignment = DutyAssignment.objects.get(date=DAY_ONE)

    response = publisher([(DAY_ONE, {"am_tow": str(other_instructor.pk)})])

    assert response.status_code == 302
    assert DutyAssignment.objects.get(date=DAY_ONE).pk == assignment.pk
    assert list(
        DutyAssignmentRole.objects.filter(assignment=assignment).values_list(
            "role_key", "member_id"
        )
    ) == [("am_tow", other_instructor.pk)]


# ---------------------------------------------------------------------------
# Days dropped from the roster
# ---------------------------------------------------------------------------


def test_a_dropped_day_with_nothing_booked_is_removed_at_once(publisher, airfield):
    DutyAssignment.objects.create(date=DAY_ONE, location=airfield)
    DutyAssignment.objects.create(date=DAY_TWO, location=airfield)

    response = publisher([(DAY_ONE, {})])

    assert response.status_code == 302
    assert DutyAssignment.objects.filter(date=DAY_ONE).exists()
    assert not DutyAssignment.objects.filter(date=DAY_TWO).exists()


def test_a_cancelled_request_does_not_hold_up_removing_the_day(
    publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    request_instruction(dropped, student, instructor, status="cancelled")
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {})])

    assert response.status_code == 302
    assert not DutyAssignment.objects.filter(date=DAY_TWO).exists()
    assert mail.outbox == []


def test_dropping_a_day_with_a_request_asks_for_confirmation_first(
    client, publisher, airfield, instructor, other_instructor, student
):
    kept = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    slot = request_instruction(dropped, student, instructor)
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    # Nothing is published and nothing is lost.
    assert response.status_code == 200
    assert DutyAssignment.objects.filter(pk=dropped.pk).exists()
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()
    kept.refresh_from_db()
    assert kept.instructor == instructor
    assert mail.outbox == []
    assert not Notification.objects.filter(user=student).exists()
    # The draft is still there to confirm or change.
    assert client.session["proposed_roster"][0]["date"] == DAY_ONE.isoformat()
    assert "proposed_roster_range" in client.session
    # The page says what would be cancelled and offers the confirmation.
    pending = response.context["cancel_confirmation"]
    assert [day.date for day in pending] == [DAY_TWO]
    content = response.content.decode()
    assert "Student Member" in content
    assert f'name="confirm_cancel_bookings" value="{booking_keys(DAY_TWO)}"' in content


def test_confirming_cancels_the_day_and_tells_the_student(
    publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    request_instruction(dropped, student, instructor)
    mail.outbox.clear()

    response = publisher(
        [(DAY_ONE, {"instructor": str(instructor.pk)})],
        confirm_cancel_bookings=booking_keys(DAY_TWO),
    )

    assert response.status_code == 302
    assert not DutyAssignment.objects.filter(date=DAY_TWO).exists()
    assert DutyAssignment.objects.filter(date=DAY_ONE).exists()
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == [student.email]
    assert "cancelled" in message.subject.lower()
    assert DAY_TWO.strftime("%B") in message.body
    assert str(DAY_TWO.day) in message.body
    assert "instruction request" in message.body.lower()
    notice = Notification.objects.get(user=student)
    assert "cancelled" in notice.message.lower()


def test_confirming_also_cancels_glider_reservations_and_tells_their_holders(
    publisher, airfield, glider, student
):
    DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    reservation = reserve(glider, student, DAY_TWO)
    elsewhere = reserve(glider, student, OUTSIDE_RANGE)
    mail.outbox.clear()

    first = publisher([(DAY_ONE, {})])

    assert first.status_code == 200
    assert "N1308" in first.content.decode()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"

    second = publisher([(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO))

    assert second.status_code == 302
    reservation.refresh_from_db()
    assert reservation.status == "cancelled"
    assert reservation.cancelled_at is not None
    assert "duty roster" in reservation.cancellation_reason.lower()
    elsewhere.refresh_from_db()
    assert elsewhere.status == "confirmed"
    assert [m.to for m in mail.outbox] == [[student.email]]
    assert "glider reservation" in mail.outbox[0].body.lower()


def test_a_member_with_two_bookings_on_the_day_gets_one_message(
    publisher, airfield, glider, instructor, student
):
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    request_instruction(dropped, student, instructor)
    reserve(glider, student, DAY_TWO)
    mail.outbox.clear()

    publisher([(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO))

    assert [m.to for m in mail.outbox] == [[student.email]]
    body = mail.outbox[0].body.lower()
    assert "instruction request" in body
    assert "glider reservation" in body
    assert Notification.objects.filter(user=student).count() == 1


def test_confirming_a_different_day_does_not_cancel_this_one(
    publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    slot = request_instruction(dropped, student, instructor)

    response = publisher([(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_ONE))

    assert response.status_code == 200
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()
    assert not DutyAssignment.objects.filter(date=DAY_ONE).exists()


def test_a_dropped_day_in_the_past_needs_confirmation_but_sends_no_notice(
    client, rostermeister, airfield, instructor, student
):
    past = timezone.localdate() - timedelta(days=3)
    dropped = DutyAssignment.objects.create(
        date=past, location=airfield, instructor=instructor
    )
    request_instruction(dropped, student, instructor)
    mail.outbox.clear()
    notices = notification_pks()
    client.login(username="rm1308", password="testpass123")
    url = reverse("duty_roster:propose_roster")

    def publish(**post):
        session = client.session
        session["proposed_roster"] = []
        session["proposed_roster_range"] = {
            "start_date": (past - timedelta(days=1)).isoformat(),
            "end_date": (past + timedelta(days=1)).isoformat(),
        }
        session.save()
        return client.post(url, {"action": "publish", **post})

    assert publish().status_code == 200
    assert DutyAssignment.objects.filter(pk=dropped.pk).exists()

    assert publish(confirm_cancel_bookings=booking_keys(past)).status_code == 302
    assert not DutyAssignment.objects.filter(pk=dropped.pk).exists()
    assert mail.outbox == []
    assert notification_pks() == notices


def test_a_failure_part_way_through_publishing_undoes_everything(
    publisher, airfield, glider, instructor, other_instructor, student
):
    kept = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    dropped = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    slot = request_instruction(dropped, student, instructor)
    reservation = reserve(glider, student, DAY_TWO)
    mail.outbox.clear()
    new_day = DAY_ONE + timedelta(days=1)

    # The dropped day is cancelled and the kept day updated before the new
    # day's insert fails.
    with patch.object(
        DutyAssignment.objects, "create", side_effect=RuntimeError("insert failed")
    ):
        response = publisher(
            [(DAY_ONE, {"instructor": str(other_instructor.pk)}), (new_day, {})],
            confirm_cancel_bookings=booking_keys(DAY_TWO),
        )

    # The confirmation page is a 200 as well; this is the failure page.
    assert response.status_code == 200
    assert any("Could not publish roster" in m for m in shown_messages(response))
    kept.refresh_from_db()
    assert kept.instructor == instructor
    assert DutyAssignment.objects.filter(pk=dropped.pk).exists()
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert not DutyAssignment.objects.filter(date=new_day).exists()
    assert mail.outbox == []
    assert not Notification.objects.filter(user=student).exists()


def test_a_publish_that_is_undone_says_nothing_about_kept_reservations(
    publisher, airfield, glider, student
):
    past = DutyAssignment.objects.create(date=PAST_DAY, location=airfield)
    reservation = reserve(glider, student, PAST_DAY)

    # The past day is removed, and its reservation counted as kept, before
    # the new day's insert fails.
    with patch.object(
        DutyAssignment.objects, "create", side_effect=RuntimeError("insert failed")
    ):
        response = publisher([(DAY_ONE, {})], range_start=PAST_DAY - timedelta(days=1))

    assert response.status_code == 200
    assert DutyAssignment.objects.filter(pk=past.pk).exists()
    assert not DutyAssignment.objects.filter(date=DAY_ONE).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    # The day was not removed after all, so nothing was kept.
    (shown,) = shown_messages(response)
    assert "Could not publish roster" in shown
    assert "kept" not in shown


def test_a_failed_publish_shows_the_same_draft_again_and_it_can_be_retried(
    publisher, client, airfield, instructor, other_instructor
):
    """A redirect to the page's GET would replace the draft with a new one (#1397)."""
    new_day = DAY_ONE + timedelta(days=1)
    entries = [
        (DAY_ONE, {"instructor": str(other_instructor.pk)}),
        (new_day, {"instructor": str(instructor.pk)}),
    ]
    stored = [
        {"date": day.isoformat(), "slots": slots, "diagnostics": {}}
        for day, slots in entries
    ]

    removed_day = DAY_ONE + timedelta(days=2)
    session = client.session
    session[_removed_dates_session_key(RANGE_START, RANGE_END)] = [
        removed_day.isoformat()
    ]
    session.save()

    with patch.object(
        DutyAssignment.objects, "create", side_effect=RuntimeError("insert failed")
    ):
        response = publisher(entries)

    assert response.status_code == 200
    # The whole page, not only the draft rows.
    assert "instructor" in response.context["enabled_roles"]
    assert "Mentor Member" in response.content.decode()
    assert response.context["removed_dates"] == [removed_day]
    assert [(entry["date"], entry["slots"]) for entry in response.context["draft"]] == (
        entries
    )
    assert (response.context["start_date"], response.context["end_date"]) == (
        RANGE_START,
        RANGE_END,
    )
    assert "cancel_confirmation" not in response.context
    assert client.session["proposed_roster"] == stored
    (shown,) = shown_messages(response)
    assert "Could not publish roster" in shown
    assert "your draft is still below" in shown
    assert not DutyAssignment.objects.exists()

    # Publishing again, with nothing re-entered, publishes that draft.
    with patch(
        "duty_roster.utils.email.send_roster_published_notifications",
        return_value={"sent_count": 0, "errors": []},
    ):
        retried = client.post(
            reverse("duty_roster:propose_roster"), {"action": "publish"}
        )

    assert retried.status_code == 302
    assert {
        assignment.date: assignment.instructor
        for assignment in DutyAssignment.objects.all()
    } == {DAY_ONE: other_instructor, new_day: instructor}


# ---------------------------------------------------------------------------
# The confirmation covers exactly the bookings the publisher was shown
# ---------------------------------------------------------------------------


def test_confirming_one_of_two_days_asks_again_for_both(
    publisher, airfield, instructor, student, second_student
):
    first = DutyAssignment.objects.create(date=DAY_ONE, location=airfield)
    second = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(first, student, instructor)
    request_instruction(second, second_student, instructor)
    mail.outbox.clear()

    response = publisher([], confirm_cancel_bookings=booking_keys(DAY_ONE))

    assert response.status_code == 200
    assert DutyAssignment.objects.count() == 2
    assert [day.date for day in response.context["cancel_confirmation"]] == [
        DAY_ONE,
        DAY_TWO,
    ]
    offered = response.context["cancel_confirmation_bookings"]
    assert offered == booking_keys(DAY_ONE, DAY_TWO)

    # Posting back what the panel offers publishes; it does not ask again.
    response = publisher([], confirm_cancel_bookings=offered)

    assert response.status_code == 302
    assert DutyAssignment.objects.count() == 0
    assert sorted(m.to[0] for m in mail.outbox) == sorted(
        [student.email, second_student.email]
    )


def test_a_booking_made_after_the_prompt_is_shown_before_it_is_cancelled(
    publisher, airfield, glider, instructor, student, second_student
):
    dropped = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(dropped, student, instructor)
    shown = booking_keys(DAY_TWO)
    late = reserve(glider, second_student, DAY_TWO)
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {})], confirm_cancel_bookings=shown)

    assert response.status_code == 200
    assert "Pupil Member" in response.content.decode()
    assert DutyAssignment.objects.filter(pk=dropped.pk).exists()
    late.refresh_from_db()
    assert late.status == "confirmed"
    assert mail.outbox == []


def test_remove_day_cancels_a_reservation_made_after_the_day_was_read(
    airfield, glider, student
):
    assignment = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    (day,) = roster_publish.collect_removed_days([assignment])
    late = reserve(glider, student, DAY_TWO)

    roster_publish.remove_day(day)

    late.refresh_from_db()
    assert late.status == "cancelled"
    assert [reservation.pk for reservation in day.reservations] == [late.pk]


@pytest.mark.parametrize("status", ["cancelled", "completed", "no_show"])
def test_a_reservation_that_is_not_confirmed_is_left_alone(
    publisher, airfield, glider, student, status
):
    DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    reservation = reserve(glider, student, DAY_TWO)
    GliderReservation.objects.filter(pk=reservation.pk).update(
        status=status, cancellation_reason="Earlier reason"
    )
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {})])

    assert response.status_code == 302
    reservation.refresh_from_db()
    assert reservation.status == status
    assert reservation.cancellation_reason == "Earlier reason"
    assert mail.outbox == []


# ---------------------------------------------------------------------------
# Glider reservations on a day that has already gone by are kept
# ---------------------------------------------------------------------------


def reservation_counts(member, day):
    """The member's yearly, quarterly and monthly counts for ``day``'s period."""
    return (
        GliderReservation.get_member_yearly_count(member, year=day.year),
        GliderReservation.get_member_quarterly_count(
            member, year=day.year, month=day.month
        ),
        GliderReservation.get_member_monthly_count(
            member, year=day.year, month=day.month
        ),
    )


def test_remove_day_leaves_a_past_reservation_as_it_is(airfield, glider, student):
    assignment = DutyAssignment.objects.create(date=PAST_DAY, location=airfield)
    reservation = reserve(glider, student, PAST_DAY)
    # Built by hand, so that only remove_day stands between the reservation
    # and its cancellation.
    day = roster_publish.RemovedDay(assignment=assignment, reservations=[reservation])
    assert day.is_past is True
    assert reservation_counts(student, PAST_DAY) == (1, 1, 1)

    roster_publish.remove_day(day)

    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert reservation.cancelled_at is None
    assert reservation.cancellation_reason == ""
    assert reservation_counts(student, PAST_DAY) == (1, 1, 1)
    assert day.reservations == []
    assert not day.has_bookings
    # The day itself still goes.
    assert not DutyAssignment.objects.filter(pk=assignment.pk).exists()


def test_collect_removed_days_does_not_list_past_reservations(
    airfield, glider, instructor, student, second_student
):
    past = DutyAssignment.objects.create(date=PAST_DAY, location=airfield)
    slot = request_instruction(past, student, instructor)
    reserve(glider, second_student, PAST_DAY)
    ahead = DutyAssignment.objects.create(date=DAY_ONE, location=airfield)
    upcoming = reserve(glider, second_student, DAY_ONE)

    past_day, future_day = roster_publish.collect_removed_days([ahead, past])

    assert past_day.date == PAST_DAY
    assert past_day.is_past is True
    assert past_day.reservations == []
    # Its instruction requests are still listed.
    assert past_day.slots == [slot]
    assert past_day.booking_keys == [f"s{slot.pk}"]
    assert past_day.members == [student]
    assert future_day.is_past is False
    assert future_day.reservations == [upcoming]
    assert future_day.booking_keys == [f"r{upcoming.pk}"]


def test_a_past_day_with_only_a_reservation_has_no_bookings(airfield, glider, student):
    assignment = DutyAssignment.objects.create(date=PAST_DAY, location=airfield)
    reserve(glider, student, PAST_DAY)

    (day,) = roster_publish.collect_removed_days([assignment])

    assert day.booking_keys == []
    assert not day.has_bookings


@pytest.mark.parametrize(
    "days_from_today, expected_status",
    [(-1, "confirmed"), (0, "cancelled"), (1, "cancelled")],
)
def test_only_reservations_dated_before_today_are_kept(
    clock, airfield, glider, student, days_from_today, expected_status
):
    """The date ``timezone.localdate()`` returns, here ``DAY_TWO``, is today."""
    reserved_day = DAY_TWO + timedelta(days=days_from_today)
    assignment = DutyAssignment.objects.create(date=reserved_day, location=airfield)
    reservation = reserve(glider, student, reserved_day)
    clock(DAY_TWO)

    (day,) = roster_publish.collect_removed_days([assignment])
    listed = [r.pk for r in day.reservations]
    roster_publish.remove_day(day)

    reservation.refresh_from_db()
    assert reservation.status == expected_status
    kept = expected_status == "confirmed"
    assert listed == ([] if kept else [reservation.pk])
    assert [r.pk for r in day.reservations] == listed
    assert day.is_past is kept


@pytest.mark.parametrize("days_ago", [1, 3])
def test_publishing_a_draft_that_drops_a_past_day_keeps_its_reservation_and_asks_nothing(
    publisher, clock, site_config, airfield, glider, student, days_ago
):
    today = timezone.localdate()
    clock(today)
    past = today - timedelta(days=days_ago)
    site_config.allow_glider_reservations = True
    site_config.max_reservations_per_year = 1
    site_config.save()
    dropped = DutyAssignment.objects.create(date=past, location=airfield)
    reservation = reserve(glider, student, past)
    assert reservation_counts(student, past) == (1, 1, 1)
    mail.outbox.clear()
    notices = notification_pks()

    # No confirmation is posted: the reservation is the day's only booking.
    response = publisher(
        [],
        range_start=past - timedelta(days=1),
        range_end=past + timedelta(days=1),
    )

    assert response.status_code == 302
    assert not DutyAssignment.objects.filter(pk=dropped.pk).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert reservation.cancelled_at is None
    assert reservation.cancellation_reason == ""
    # It still counts, and still uses up the member's one reservation.
    assert reservation_counts(student, past) == (1, 1, 1)
    can_reserve, _reason = GliderReservation.can_member_reserve(
        student, year=past.year, month=past.month
    )
    assert can_reserve is False
    assert mail.outbox == []
    assert notification_pks() == notices
    # The publisher is told the reservation was kept, and nothing else
    # about bookings.
    (kept_notice,) = kept_notices(response)
    assert long_date(past) in kept_notice
    assert "removed from the roster" in kept_notice
    assert "1 glider reservation(s) on it were kept" in kept_notice
    assert "still count towards" in kept_notice
    assert shown_messages(response, "warning") == []
    shown = " ".join(shown_messages(response)).lower()
    assert "booking" not in shown
    assert "cancel" not in shown


def test_a_past_day_is_confirmed_for_its_requests_but_not_its_reservation(
    publisher, airfield, glider, instructor, student, second_student
):
    dropped = DutyAssignment.objects.create(
        date=PAST_DAY, location=airfield, instructor=instructor
    )
    slot = request_instruction(dropped, student, instructor)
    reservation = reserve(glider, second_student, PAST_DAY)
    mail.outbox.clear()
    notices = notification_pks()
    past_range = {
        "range_start": PAST_DAY - timedelta(days=1),
        "range_end": PAST_DAY + timedelta(days=1),
    }

    first = publisher([], **past_range)

    assert first.status_code == 200
    (pending,) = first.context["cancel_confirmation"]
    assert pending.date == PAST_DAY
    assert pending.reservations == []
    assert first.context["cancel_confirmation_bookings"] == f"s{slot.pk}"
    content = first.content.decode()
    assert "Instruction request: Student Member" in content
    assert "Glider reservation:" not in content
    assert "Pupil Member" not in content
    # Nothing is said about kept reservations until the day is removed.
    assert not any("kept" in message for message in shown_messages(first))

    second = publisher([], confirm_cancel_bookings=f"s{slot.pk}", **past_range)

    assert second.status_code == 302
    assert not DutyAssignment.objects.filter(pk=dropped.pk).exists()
    assert not InstructionSlot.objects.filter(pk=slot.pk).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert reservation_counts(second_student, PAST_DAY) == (1, 1, 1)
    assert mail.outbox == []
    assert notification_pks() == notices
    assert any(
        "1 glider reservation(s) on it were kept" in message
        for message in shown_messages(second, "info")
    )


def test_removing_a_past_and_a_future_day_cancels_only_the_future_reservation(
    publisher, airfield, glider, student
):
    """One member holds a reservation on each day, so one notice could name both."""
    DutyAssignment.objects.create(date=PAST_DAY, location=airfield)
    DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    past_reservation = reserve(glider, student, PAST_DAY)
    upcoming = reserve(glider, student, DAY_TWO)
    mail.outbox.clear()
    notices = notification_pks()
    whole_range = {"range_start": PAST_DAY - timedelta(days=1)}

    first = publisher([(DAY_ONE, {})], **whole_range)

    # Only the future day is put to the publisher.
    assert first.status_code == 200
    (pending,) = first.context["cancel_confirmation"]
    assert pending.date == DAY_TWO
    assert [reservation.pk for reservation in pending.reservations] == [upcoming.pk]
    offered = first.context["cancel_confirmation_bookings"]
    assert offered == f"r{upcoming.pk}"
    assert first.content.decode().count("Glider reservation: Student Member") == 1
    assert DutyAssignment.objects.filter(date=PAST_DAY).exists()

    second = publisher([(DAY_ONE, {})], confirm_cancel_bookings=offered, **whole_range)

    assert second.status_code == 302
    assert not DutyAssignment.objects.filter(date__in=[PAST_DAY, DAY_TWO]).exists()
    past_reservation.refresh_from_db()
    assert past_reservation.status == "confirmed"
    assert past_reservation.cancelled_at is None
    assert reservation_counts(student, PAST_DAY) == (1, 1, 1)
    upcoming.refresh_from_db()
    assert upcoming.status == "cancelled"
    # The one notice the member gets names the future day only.
    assert [m.to for m in mail.outbox] == [[student.email]]
    assert long_date(DAY_TWO) in mail.outbox[0].body
    assert long_date(PAST_DAY) not in mail.outbox[0].body
    (notice,) = Notification.objects.exclude(pk__in=notices)
    assert notice.user == student
    assert long_date(DAY_TWO) in notice.message
    assert long_date(PAST_DAY) not in notice.message
    shown = " ".join(shown_messages(second))
    assert "1 operating day(s) with bookings removed" in shown
    assert "1 of 1 member(s)" in shown
    # The past day's reservation is reported as kept, not as cancelled.
    (kept_notice,) = kept_notices(second)
    assert long_date(PAST_DAY) in kept_notice
    assert "1 glider reservation(s) on it were kept" in kept_notice
    assert kept_notice.endswith("reservation limits.")
    assert not any(
        "confirmed cancelling" in message for message in shown_messages(second)
    )


def test_a_reservation_dated_today_is_still_cancelled(
    publisher, clock, airfield, glider, student
):
    today = timezone.localdate()
    clock(today)
    DutyAssignment.objects.create(date=today, location=airfield)
    reservation = reserve(glider, student, today)
    mail.outbox.clear()
    todays_range = {
        "range_start": today - timedelta(days=1),
        "range_end": today + timedelta(days=1),
    }

    first = publisher([], **todays_range)

    assert first.status_code == 200
    assert first.context["cancel_confirmation_bookings"] == f"r{reservation.pk}"
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"

    second = publisher([], confirm_cancel_bookings=f"r{reservation.pk}", **todays_range)

    assert second.status_code == 302
    reservation.refresh_from_db()
    assert reservation.status == "cancelled"
    assert reservation.cancelled_at is not None
    assert reservation_counts(student, today) == (0, 0, 0)
    assert [m.to for m in mail.outbox] == [[student.email]]
    assert Notification.objects.filter(user=student).count() == 1
    assert not any("kept" in message for message in shown_messages(second))


# ---------------------------------------------------------------------------
# Whether a day is past is decided once, when the day is read
# ---------------------------------------------------------------------------


def test_a_hand_built_day_decides_whether_it_is_past_when_it_is_built(clock, airfield):
    today = timezone.localdate()
    assignment = DutyAssignment(date=today, location=airfield)
    clock(today)
    day = roster_publish.RemovedDay(assignment=assignment)
    assert day.is_past is False

    clock(today + timedelta(days=1))

    assert day.is_past is False
    assert roster_publish.RemovedDay(assignment=assignment).is_past is True
    # A value passed in is kept as given.
    assert roster_publish.RemovedDay(assignment=assignment, is_past=False).is_past is (
        False
    )


def test_a_day_read_as_today_is_still_cancelled_if_midnight_passes_before_removal(
    clock, airfield, glider, student
):
    today = timezone.localdate()
    clock(today)
    assignment = DutyAssignment.objects.create(date=today, location=airfield)
    reservation = reserve(glider, student, today)
    (day,) = roster_publish.collect_removed_days([assignment])
    assert day.booking_keys == [f"r{reservation.pk}"]

    clock(today + timedelta(days=1))
    roster_publish.remove_day(day)

    reservation.refresh_from_db()
    assert reservation.status == "cancelled"
    assert [r.pk for r in day.reservations] == [reservation.pk]
    assert roster_publish.kept_past_reservations([day]) == []


def test_a_day_removed_as_today_is_still_notified_if_midnight_passes_before_the_notices(
    clock, airfield, glider, rostermeister, student
):
    today = timezone.localdate()
    clock(today)
    assignment = DutyAssignment.objects.create(date=today, location=airfield)
    reserve(glider, student, today)
    (day,) = roster_publish.collect_removed_days([assignment])
    roster_publish.remove_day(day)
    mail.outbox.clear()
    notices = notification_pks()

    clock(today + timedelta(days=1))
    result = roster_publish.send_day_cancelled_notifications([day], rostermeister)

    assert result["member_count"] == 1
    assert result["notified_count"] == 1
    assert [m.to for m in mail.outbox] == [[student.email]]
    (notice,) = Notification.objects.exclude(pk__in=notices)
    assert notice.user == student


def test_a_day_read_as_past_is_never_cancelled(clock, airfield, glider, student):
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    clock(today)
    assignment = DutyAssignment.objects.create(date=yesterday, location=airfield)
    reservation = reserve(glider, student, yesterday)
    (day,) = roster_publish.collect_removed_days([assignment])
    assert day.is_past is True

    # Even if the date then read were one on which the day is not past.
    clock(yesterday)
    roster_publish.remove_day(day)

    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert reservation.cancelled_at is None
    assert day.reservations == []
    assert not DutyAssignment.objects.filter(pk=assignment.pk).exists()
    assert roster_publish.send_day_cancelled_notifications([day], student) == {
        "member_count": 0,
        "notified_count": 0,
        "no_email": [],
        "errors": [],
    }


@pytest.mark.parametrize("notices_fail", [False, True])
def test_midnight_during_the_publish_still_notifies_or_names_the_member(
    publisher, clock, airfield, glider, student, notices_fail
):
    today = timezone.localdate()
    clock(today)
    DutyAssignment.objects.create(date=today, location=airfield)
    reservation = reserve(glider, student, today)
    mail.outbox.clear()

    def notify_after_midnight(days, cancelled_by):
        clock(today + timedelta(days=1))
        if notices_fail:
            raise RuntimeError("boom")
        return roster_publish.send_day_cancelled_notifications(days, cancelled_by)

    with patch(
        "duty_roster.views.send_day_cancelled_notifications",
        side_effect=notify_after_midnight,
    ):
        response = publisher(
            [],
            confirm_cancel_bookings=f"r{reservation.pk}",
            range_start=today - timedelta(days=1),
            range_end=today + timedelta(days=1),
        )

    assert response.status_code == 302
    reservation.refresh_from_db()
    assert reservation.status == "cancelled"
    shown = " ".join(shown_messages(response))
    if notices_fail:
        # The publisher is given the name to contact.
        assert mail.outbox == []
        assert "could not be notified" in shown
        assert "Student Member" in shown
    else:
        assert [m.to for m in mail.outbox] == [[student.email]]
        assert "1 of 1 member(s)" in shown
    assert "kept" not in shown


def test_midnight_between_the_prompt_and_the_confirmation_keeps_the_reservation(
    publisher, clock, caplog, airfield, glider, student, second_student
):
    today = timezone.localdate()
    clock(today)
    dropped = DutyAssignment.objects.create(date=today, location=airfield)
    reservation = reserve(glider, student, today)
    # Confirmed and on a past date, but not on a day that is being removed.
    elsewhere = reserve(glider, second_student, today - timedelta(days=5))
    mail.outbox.clear()
    notices = notification_pks()
    todays_range = {
        "range_start": today - timedelta(days=1),
        "range_end": today + timedelta(days=1),
    }

    first = publisher([], **todays_range)

    assert first.status_code == 200
    offered = first.context["cancel_confirmation_bookings"]
    assert offered == f"r{reservation.pk}"

    clock(today + timedelta(days=1))
    with caplog.at_level(logging.INFO, logger="duty_roster.views"):
        second = publisher(
            [],
            confirm_cancel_bookings=f"{offered},r{elsewhere.pk},rubbish,r",
            **todays_range,
        )

    # The day is past by now, so it goes without its reservation.
    assert second.status_code == 302
    assert not DutyAssignment.objects.filter(pk=dropped.pk).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert reservation.cancelled_at is None
    elsewhere.refresh_from_db()
    assert elsewhere.status == "confirmed"
    assert mail.outbox == []
    assert notification_pks() == notices
    # The publisher confirmed a cancellation that did not happen, and is
    # told so in the one message about the day, which is a warning.
    (warning,) = shown_messages(second, "warning")
    assert warning == (
        f"{long_date(today)} is already past and was removed from the roster; "
        "1 glider reservation(s) on it were kept and still count towards the "
        "members' reservation limits, including 1 that you confirmed "
        "cancelling before the day ended."
    )
    assert kept_notices(second) == []
    logged = [
        record.getMessage()
        for record in caplog.records
        if "confirmed cancelling" in record.getMessage()
    ]
    assert logged == [
        f"Kept 1 glider reservation(s) on {today.isoformat()} that the publisher "
        "confirmed cancelling: the day is now past"
    ]


def test_each_removed_past_day_gets_its_own_message_with_its_own_counts(
    publisher, clock, caplog, airfield, glider, student, second_student
):
    today = timezone.localdate()
    clock(today)
    older = today - timedelta(days=5)
    spare = Glider.objects.create(
        make="Schleicher",
        model="ASK-23",
        n_number="N1309",
        competition_number="39",
        seats=1,
        is_active=True,
        club_owned=True,
    )
    DutyAssignment.objects.create(date=today, location=airfield)
    DutyAssignment.objects.create(date=older, location=airfield)
    confirmed = reserve(glider, student, today)
    unconfirmed = reserve(spare, second_student, today)
    on_older_day = reserve(glider, student, older)
    whole_range = {
        "range_start": older - timedelta(days=1),
        "range_end": today + timedelta(days=1),
    }

    first = publisher([], **whole_range)

    # Only today's reservations are put to the publisher.
    assert first.status_code == 200
    assert first.context["cancel_confirmation_bookings"].split(",") == [
        f"r{confirmed.pk}",
        f"r{unconfirmed.pk}",
    ]

    clock(today + timedelta(days=1))
    with caplog.at_level(logging.INFO, logger="duty_roster.views"):
        second = publisher(
            [], confirm_cancel_bookings=f"r{confirmed.pk}", **whole_range
        )

    assert second.status_code == 302
    assert not DutyAssignment.objects.filter(date__in=[today, older]).exists()
    for reservation in (confirmed, unconfirmed, on_older_day):
        reservation.refresh_from_db()
        assert reservation.status == "confirmed"
    # Today's day had a reservation the publisher confirmed, so it is a
    # warning, and it counts the kept and the confirmed separately.
    (warning,) = shown_messages(second, "warning")
    assert long_date(today) in warning
    assert "2 glider reservation(s) on it were kept" in warning
    assert "including 1 that you confirmed" in warning
    # The older day had none, so it is an info, whatever today's day had.
    (kept_notice,) = kept_notices(second)
    assert long_date(older) in kept_notice
    assert "1 glider reservation(s) on it were kept" in kept_notice
    assert kept_notice.endswith("reservation limits.")
    logged = [
        record.getMessage()
        for record in caplog.records
        if "confirmed cancelling" in record.getMessage()
    ]
    assert logged == [
        f"Kept 1 glider reservation(s) on {today.isoformat()} that the publisher "
        "confirmed cancelling: the day is now past"
    ]


def test_kept_past_reservations_counts_each_past_day_in_one_query(
    clock, django_assert_num_queries, airfield, glider, student, second_student
):
    today = timezone.localdate()
    clock(today)
    older, recent = today - timedelta(days=9), today - timedelta(days=2)
    spare = Glider.objects.create(
        make="Schleicher",
        model="ASK-23",
        n_number="N1309",
        competition_number="39",
        seats=1,
        is_active=True,
        club_owned=True,
    )
    assignments = [
        DutyAssignment.objects.create(date=day, location=airfield)
        for day in (today, recent, older)
    ]
    first = reserve(glider, student, older)
    reserve(spare, second_student, older)
    reserve(glider, student, recent)
    # Not counted: cancelled, dated today, and on a past date not in the days.
    GliderReservation.objects.filter(
        pk=reserve(spare, second_student, recent).pk
    ).update(status="cancelled")
    reserve(glider, student, today)
    stray = reserve(glider, student, today - timedelta(days=4))
    days = roster_publish.collect_removed_days(assignments)
    for day in days:
        roster_publish.remove_day(day)

    with django_assert_num_queries(1):
        kept = roster_publish.kept_past_reservations(
            days, {f"r{first.pk}", f"r{stray.pk}", "s1", "rubbish"}
        )

    assert kept == [
        {"date": older, "kept": 2, "confirmed": 1},
        {"date": recent, "kept": 1, "confirmed": 0},
    ]
    # With no past day there is nothing to look up.
    with django_assert_num_queries(0):
        assert roster_publish.kept_past_reservations(days[-1:], {f"r{first.pk}"}) == []


# ---------------------------------------------------------------------------
# What the publisher is told about the notices
# ---------------------------------------------------------------------------


def _two_students_booked_on_day_two(airfield, instructor, student, second_student):
    dropped = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(dropped, student, instructor)
    request_instruction(dropped, second_student, instructor)
    mail.outbox.clear()


def test_one_failed_email_does_not_stop_the_others_and_is_not_counted(
    publisher, airfield, instructor, student, second_student
):
    _two_students_booked_on_day_two(airfield, instructor, student, second_student)
    real_send = roster_publish.send_mail

    def flaky_send(**kwargs):
        if kwargs["recipient_list"] == [student.email]:
            raise OSError("relay unreachable")
        return real_send(**kwargs)

    with patch.object(roster_publish, "send_mail", side_effect=flaky_send):
        response = publisher(
            [(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO)
        )

    assert response.status_code == 302
    assert [m.to for m in mail.outbox] == [[second_student.email]]
    # Both still have the in-app notice.
    assert Notification.objects.filter(user=student).count() == 1
    assert Notification.objects.filter(user=second_student).count() == 1
    shown = " ".join(shown_messages(response))
    assert "1 of 2 member(s)" in shown
    assert "Student Member" in shown
    assert "e-mail" in shown


def test_an_email_the_backend_did_not_accept_is_reported(
    publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(dropped, student, instructor)

    with patch.object(roster_publish, "send_mail", return_value=0):
        response = publisher(
            [(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO)
        )

    shown = " ".join(shown_messages(response))
    assert "0 of 1 member(s)" in shown
    assert "Student Member" in shown


def test_a_member_without_an_email_address_gets_the_in_app_notice_only(
    publisher, airfield, instructor, student, second_student
):
    _two_students_booked_on_day_two(airfield, instructor, student, second_student)
    Member.objects.filter(pk=student.pk).update(email="")

    response = publisher([(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO))

    assert [m.to for m in mail.outbox] == [[second_student.email]]
    assert Notification.objects.filter(user=student).count() == 1
    shown = " ".join(shown_messages(response))
    assert "Student Member has no e-mail address" in shown


def test_if_the_notices_cannot_be_sent_the_publisher_is_told_who_to_contact(
    publisher, airfield, instructor, student, second_student
):
    _two_students_booked_on_day_two(airfield, instructor, student, second_student)

    with patch(
        "duty_roster.views.send_day_cancelled_notifications",
        side_effect=RuntimeError("boom"),
    ):
        response = publisher(
            [(DAY_ONE, {})], confirm_cancel_bookings=booking_keys(DAY_TWO)
        )

    # The roster stays published.
    assert response.status_code == 302
    assert not DutyAssignment.objects.filter(date=DAY_TWO).exists()
    shown = " ".join(shown_messages(response))
    assert "Student Member" in shown
    assert "Pupil Member" in shown


def test_a_member_with_bookings_on_two_removed_days_gets_one_message(
    publisher, airfield, instructor, student
):
    for day in (DAY_ONE, DAY_TWO):
        assignment = DutyAssignment.objects.create(date=day, location=airfield)
        request_instruction(assignment, student, instructor)
    mail.outbox.clear()

    publisher([], confirm_cancel_bookings=booking_keys(DAY_ONE, DAY_TWO))

    assert len(mail.outbox) == 1
    assert "2 days" in mail.outbox[0].subject
    assert Notification.objects.filter(user=student).count() == 1


# ---------------------------------------------------------------------------
# A missing draft is not published
# ---------------------------------------------------------------------------


def test_publishing_without_a_draft_in_the_session_changes_nothing(
    client, rostermeister, airfield, instructor
):
    """A second click, or a session that expired, posts with no draft."""
    # Today is always inside the range the view falls back to.
    kept = DutyAssignment.objects.create(
        date=timezone.localdate(), location=airfield, instructor=instructor
    )
    client.login(username="rm1308", password="testpass123")
    url = reverse("duty_roster:propose_roster")

    response = client.post(url, {"action": "publish"})

    assert DutyAssignment.objects.filter(pk=kept.pk).exists()
    assert any("no draft" in message.lower() for message in shown_messages(response))

    # Removing dates must not leave an empty draft behind to publish.
    client.post(url, {"action": "remove_dates", "remove_date": "2000-01-01"})
    assert "proposed_roster" not in client.session
    client.post(url, {"action": "publish"})

    assert DutyAssignment.objects.filter(pk=kept.pk).exists()


def test_the_confirmation_page_skips_a_draft_entry_it_cannot_read(
    client, publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(dropped, student, instructor)

    class NotADate:
        @staticmethod
        def isoformat():
            return "not-a-date"

    response = publisher([(DAY_ONE, {}), (NotADate, {})])

    assert response.status_code == 200
    assert [entry["date"] for entry in response.context["draft"]] == [DAY_ONE]
    assert response.context["cancel_confirmation"]


def test_a_member_with_no_email_whose_notice_fails_is_reported_as_not_told(
    publisher, airfield, instructor, student
):
    dropped = DutyAssignment.objects.create(date=DAY_TWO, location=airfield)
    request_instruction(dropped, student, instructor)
    Member.objects.filter(pk=student.pk).update(email="")
    keys = booking_keys(DAY_TWO)

    with patch.object(
        roster_publish.Notification.objects, "create", side_effect=RuntimeError("boom")
    ):
        response = publisher([(DAY_ONE, {})], confirm_cancel_bookings=keys)

    shown = " ".join(shown_messages(response))
    assert "0 of 1 member(s)" in shown
    assert "told in the app only" not in shown
    assert "Please contact them" in shown


def test_a_new_instructor_sees_the_requests_they_inherit_at_once(
    publisher, airfield, instructor, other_instructor, student
):
    """The pending-request badge is cached per instructor."""
    from django.core.cache import cache

    from duty_roster.context_processors import get_instructor_pending_count

    kept = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    request_instruction(kept, student, instructor)
    cache.clear()
    assert get_instructor_pending_count(instructor) == 1
    assert get_instructor_pending_count(other_instructor) == 0

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assert get_instructor_pending_count(instructor) == 0
    assert get_instructor_pending_count(other_instructor) == 1


# ---------------------------------------------------------------------------
# A kept day whose instructor changes (#1395)
# ---------------------------------------------------------------------------


def accepted_request(assignment, member, instructor, **extra):
    return request_instruction(
        assignment,
        member,
        instructor,
        status="confirmed",
        instructor_response="accepted",
        instructor_note="See you at nine",
        instructor_response_at=timezone.now(),
        **extra,
    )


def ask_for_instruction(assignment, member):
    """Make a request the way the student's form does, which can name an instructor."""
    form = InstructionRequestForm(
        {"instruction_types": ["general"], "student_notes": ""},
        assignment=assignment,
        student=member,
    )
    assert form.is_valid(), form.errors
    return form.save()


def is_back_to_pending(slot):
    slot.refresh_from_db()
    return (
        slot.status,
        slot.instructor_response,
        slot.instructor,
        slot.instructor_note,
        slot.instructor_response_at,
    ) == ("pending", "pending", None, "", None)


def test_a_request_accepted_by_a_replaced_instructor_goes_back_to_pending(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, instructor)
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assert is_back_to_pending(slot)
    assert slot.assignment_id == assignment.pk
    [message] = mail.outbox
    assert message.to == [student.email]
    assert "Instruction request no longer confirmed" in message.subject
    for body in (str(message.body), str(message.alternatives[0][0])):
        assert long_date(DAY_ONE) in body
        assert "Teacher Member is no longer instructing that day" in body
        assert "no longer confirmed: it is pending again" in body
        assert "for Mentor Member to accept or decline" in body
    [notice] = Notification.objects.filter(user=student)
    assert long_date(DAY_ONE) in notice.message
    assert notice.url == reverse("duty_roster:my_instruction_requests")
    assert any("1 of 1 student(s) were told" in m for m in shown_messages(response))


def test_the_old_instructors_students_count_towards_the_new_instructors_limit(
    publisher,
    client,
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    second_student,
):
    """Before, they stayed accepted outside the new instructor's count."""
    site_config.instruction_max_students_per_instructor = 1
    site_config.save()
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    first = accepted_request(assignment, student, instructor)
    # Made directly: the request form refuses a day that is already full.
    second = request_instruction(assignment, second_student, instructor)
    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])
    other_instructor._sync_groups()
    client.force_login(other_instructor)

    for slot in (first, second):
        client.post(
            reverse("duty_roster:instructor_respond", args=[slot.pk]),
            {"action": "accept"},
        )

    first.refresh_from_db()
    assert first.instructor == other_instructor
    assert first.instructor_response == "accepted"
    # The limit of one is reached by the student taken over.
    second.refresh_from_db()
    assert second.instructor_response == "pending"
    assert second.instructor is None


def test_a_day_left_with_no_instructor_keeps_its_requests_and_tells_the_students(
    publisher, airfield, instructor, student, second_student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    accepted = accepted_request(assignment, student, instructor)
    waiting = ask_for_instruction(assignment, second_student)
    assert waiting.instructor == instructor
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {})])

    assignment.refresh_from_db()
    assert assignment.instructor is None
    assert is_back_to_pending(accepted)
    assert is_back_to_pending(waiting)
    bodies = {message.to[0]: message.body for message in mail.outbox}
    assert set(bodies) == {student.email, second_student.email}
    assert "Teacher Member is no longer instructing that day, and no" in (
        bodies[student.email]
    )
    assert "No instructor is scheduled for that day at present" in (
        bodies[second_student.email]
    )
    subjects = {message.to[0]: message.subject for message in mail.outbox}
    assert "Instruction request no longer confirmed" in subjects[student.email]
    assert "No instructor scheduled" in subjects[second_student.email]
    notices = {
        notice.user: notice.message
        for notice in Notification.objects.filter(user__in=[student, second_student])
    }
    never_accepted = (
        f"No instructor is scheduled for {long_date(DAY_ONE)} at present; "
        "your instruction request for that day is kept, but cannot be "
        "accepted until one is."
    )
    assert notices[second_student] == never_accepted
    assert notices[student] == (
        never_accepted
        + f" The earlier acceptance for {long_date(DAY_ONE)} no longer stands."
    )
    shown = shown_messages(response)
    assert any("2 of 2 student(s) were told" in m for m in shown)
    assert any(
        f"No instructor is scheduled on {long_date(DAY_ONE)}; 2 instruction "
        "request(s)" in m
        for m in shown_messages(response, "warning")
    )


def test_a_student_with_different_kinds_of_day_is_told_the_truth_about_each(
    publisher, airfield, instructor, other_instructor, student
):
    """One confirmation lost, and one request that never had one."""
    replaced = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    emptied = DutyAssignment.objects.create(
        date=DAY_TWO, location=airfield, instructor=instructor
    )
    accepted_request(replaced, student, instructor)
    ask_for_instruction(emptied, student)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)}), (DAY_TWO, {})])

    notice = Notification.objects.filter(user=student).latest("pk").message
    assert notice == (
        f"Your instruction request for {long_date(DAY_ONE)} is no longer "
        "confirmed: the instructor who accepted it is no longer instructing "
        "that day, and it is pending again. No instructor is scheduled for "
        f"{long_date(DAY_TWO)} at present; your instruction request for that "
        "day is kept, but cannot be accepted until one is."
    )
    [message] = mail.outbox
    assert "Instruction requests changed - 2 days" in message.subject
    for body in (str(message.body), str(message.alternatives[0][0])):
        assert "no longer confirmed: it is pending again" in body
        assert "they are no longer confirmed" not in body
        assert "they do not all stand as they did" in body


def test_the_notice_names_the_days_whose_acceptance_no_longer_stands():
    """On days with no instructor, only some requests may have been accepted."""

    def released(day, was_accepted):
        return roster_publish.ReleasedRequest(
            slot=SimpleNamespace(assignment=SimpleNamespace(date=day)),
            was_accepted=was_accepted,
        )

    both_days = (
        f"No instructor is scheduled for {long_date(DAY_ONE)}, "
        f"{long_date(DAY_TWO)} at present; your instruction requests for those "
        "days are kept, but cannot be accepted until one is."
    )
    assert roster_publish._notice_text(
        [released(DAY_ONE, True), released(DAY_TWO, False)]
    ) == (
        f"{both_days} The earlier acceptance for {long_date(DAY_ONE)} no "
        "longer stands."
    )
    assert roster_publish._notice_text(
        [released(DAY_ONE, True), released(DAY_TWO, True)]
    ) == (
        f"{both_days} The earlier acceptances for {long_date(DAY_ONE)}, "
        f"{long_date(DAY_TWO)} no longer stand."
    )
    assert (
        roster_publish._notice_text(
            [released(DAY_ONE, False), released(DAY_TWO, False)]
        )
        == both_days
    )


def test_every_pending_request_is_reported_on_a_day_whose_instructors_had_gone(
    publisher, airfield, instructor, other_instructor, student, second_student
):
    """Both left before the publish; one request names one of them, one nobody."""
    assignment = DutyAssignment.objects.create(date=DAY_ONE, location=airfield)
    accepted_request(assignment, student, instructor)
    request_instruction(assignment, second_student, None)
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {})])

    assert sorted(message.to[0] for message in mail.outbox) == sorted(
        [student.email, second_student.email]
    )
    assert any(
        f"No instructor is scheduled on {long_date(DAY_ONE)}; 2 instruction "
        "request(s)" in m
        for m in shown_messages(response, "warning")
    )


def test_republishing_a_day_that_still_has_no_instructor_tells_nobody_again(
    publisher, airfield, instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    ask_for_instruction(assignment, student)
    # Messages stay queued until a page shows them, so count the first ones.
    told_before = [
        m for m in shown_messages(publisher([(DAY_ONE, {})])) if "were told" in m
    ]
    assert len(told_before) == 1
    mail.outbox.clear()
    notices = notification_pks()

    response = publisher([(DAY_ONE, {})])

    assert mail.outbox == []
    assert notification_pks() == notices
    assert [m for m in shown_messages(response) if "were told" in m] == told_before
    # The publisher is still warned about the day, each time.
    assert (
        sum(
            "1 instruction request(s) on that day cannot be answered" in m
            for m in shown_messages(response, "warning")
        )
        == 2
    )


def test_a_pending_request_is_not_mentioned_when_the_day_still_has_an_instructor(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = ask_for_instruction(assignment, student)
    assert slot.instructor == instructor
    mail.outbox.clear()
    notices = notification_pks()

    response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    # It no longer names the instructor who left, and is otherwise as it was.
    assert is_back_to_pending(slot)
    assert mail.outbox == []
    assert notification_pks() == notices
    assert not any("student(s) were told" in m for m in shown_messages(response))


def test_a_departing_surge_instructors_students_go_back_to_pending(
    publisher, airfield, instructor, other_instructor, student, second_student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
    )
    released = accepted_request(assignment, student, other_instructor)
    kept = accepted_request(assignment, second_student, instructor)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(instructor.pk), "surge_instructor": ""})])

    assert is_back_to_pending(released)
    kept.refresh_from_db()
    assert kept.instructor == instructor
    [message] = mail.outbox
    assert message.to == [student.email]
    assert "Mentor Member is no longer instructing that day" in message.body
    assert "for Teacher Member to accept or decline" in message.body


def test_a_request_left_with_an_instructor_who_went_earlier_is_released_too(
    publisher, airfield, instructor, other_instructor, student
):
    """For instance a surge instructor who retracted before this publish."""
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, other_instructor)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    assert is_back_to_pending(slot)
    [message] = mail.outbox
    assert "Mentor Member is no longer instructing that day" in message.body


def test_an_accepted_request_that_names_nobody_is_left_alone(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, None)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    # The publish went through, and left the request alone.
    assignment.refresh_from_db()
    assert assignment.instructor == other_instructor
    slot.refresh_from_db()
    assert (slot.status, slot.instructor_response) == ("confirmed", "accepted")
    assert mail.outbox == []


def test_a_student_who_becomes_the_days_instructor_is_not_named_as_their_own(
    publisher, airfield, instructor, other_instructor
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, other_instructor, instructor)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assert is_back_to_pending(slot)
    [message] = mail.outbox
    assert "Mentor Member to accept" not in message.body
    assert "no other instructor is scheduled for it at present" in message.body


def test_a_change_of_instructor_today_releases_the_request(
    airfield,
    instructor,
    other_instructor,
    student,
    django_capture_on_commit_callbacks,
    caplog,
):
    assignment = DutyAssignment.objects.create(
        date=timezone.localdate(), location=airfield, instructor=other_instructor
    )
    slot = accepted_request(assignment, student, instructor)

    with django_capture_on_commit_callbacks(execute=True):
        [released] = roster_publish.release_requests_from_departed_instructors(
            assignment, {instructor.pk}
        )

    # Logged at a level the default configuration keeps.
    [record] = [r for r in caplog.records if "Roster publish" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert f"named member {instructor.pk}" in record.getMessage()
    assert released.slot == slot
    assert released.was_accepted
    assert is_back_to_pending(slot)


def test_an_instructor_who_moves_to_the_surge_position_keeps_their_students(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, instructor)
    mail.outbox.clear()

    publisher(
        [
            (
                DAY_ONE,
                {
                    "instructor": str(other_instructor.pk),
                    "surge_instructor": str(instructor.pk),
                },
            )
        ]
    )

    slot.refresh_from_db()
    assert slot.instructor == instructor
    assert slot.instructor_response == "accepted"
    assert slot.status == "confirmed"
    assert mail.outbox == []


def test_only_the_departed_instructors_students_are_released(
    publisher, airfield, instructor, other_instructor, student, second_student
):
    replacement = make_member("coach", instructor=True)
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
    )
    released = accepted_request(assignment, student, instructor)
    kept = accepted_request(assignment, second_student, other_instructor)
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(replacement.pk)})])

    assert is_back_to_pending(released)
    kept.refresh_from_db()
    assert kept.instructor == other_instructor
    assert kept.instructor_response == "accepted"
    [message] = mail.outbox
    assert message.to == [student.email]
    assert "for Coach Member and Mentor Member to accept or decline" in message.body


def test_declined_and_cancelled_requests_are_left_as_they_are(
    publisher, airfield, instructor, other_instructor, student, second_student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    declined = request_instruction(
        assignment,
        student,
        instructor,
        status="cancelled",
        instructor_response="rejected",
    )
    withdrawn = request_instruction(
        assignment,
        second_student,
        instructor,
        status="cancelled",
        instructor_response="accepted",
    )
    mail.outbox.clear()

    publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    for slot, response in ((declined, "rejected"), (withdrawn, "accepted")):
        slot.refresh_from_db()
        assert (slot.status, slot.instructor_response) == ("cancelled", response)
        assert slot.instructor == instructor
    assert mail.outbox == []


def test_a_student_with_requests_on_two_changed_days_gets_one_message(
    publisher, airfield, instructor, other_instructor, student
):
    for day in (DAY_TWO, DAY_ONE):
        assignment = DutyAssignment.objects.create(
            date=day, location=airfield, instructor=instructor
        )
        accepted_request(assignment, student, instructor)
    mail.outbox.clear()

    publisher(
        [
            (DAY_ONE, {"instructor": str(other_instructor.pk)}),
            (DAY_TWO, {"instructor": str(other_instructor.pk)}),
        ]
    )

    [message] = mail.outbox
    assert "2 days" in message.subject
    assert message.body.index(long_date(DAY_ONE)) < message.body.index(
        long_date(DAY_TWO)
    )
    assert Notification.objects.filter(user=student).count() == 1
    assert Notification.objects.get(user=student).message == (
        f"Your instruction requests for {long_date(DAY_ONE)}, "
        f"{long_date(DAY_TWO)} are no longer confirmed: whoever accepted them "
        "is no longer instructing on those days, and they are pending again."
    )


def test_a_past_day_whose_instructor_changes_is_left_as_it_is(
    airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=PAST_DAY, location=airfield, instructor=other_instructor
    )
    slot = accepted_request(assignment, student, instructor)

    released = roster_publish.release_requests_from_departed_instructors(
        assignment, {instructor.pk}
    )

    assert released == []
    slot.refresh_from_db()
    assert slot.instructor == instructor
    assert slot.instructor_response == "accepted"


def test_a_publish_that_is_undone_releases_nothing_and_tells_nobody(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, instructor)
    mail.outbox.clear()
    new_day = DAY_ONE + timedelta(days=1)

    with patch.object(
        DutyAssignment.objects, "create", side_effect=RuntimeError("insert failed")
    ):
        publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)}), (new_day, {})])

    slot.refresh_from_db()
    assert slot.instructor == instructor
    assert slot.instructor_response == "accepted"
    assert slot.instructor_note == "See you at nine"
    assert mail.outbox == []
    assert not Notification.objects.filter(user=student).exists()


def test_if_the_students_cannot_be_told_the_publisher_is_told_who_to_contact(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    slot = accepted_request(assignment, student, instructor)

    with patch(
        "duty_roster.views.send_instructor_changed_notifications",
        side_effect=RuntimeError("mail is down"),
    ):
        response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    # The publish stands.
    assert is_back_to_pending(slot)
    [warning] = [
        m for m in shown_messages(response, "warning") if "could not be notified" in m
    ]
    assert "Student Member" in warning


def test_a_failed_email_about_the_change_is_reported_and_not_counted(
    publisher, airfield, instructor, other_instructor, student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    accepted_request(assignment, student, instructor)

    with patch.object(roster_publish, "send_mail", return_value=0):
        response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    shown = " ".join(shown_messages(response))
    assert "0 of 1 student(s) were told" in shown
    assert "The e-mail to Student Member about the instruction request(s) on" in shown
    assert Notification.objects.filter(user=student).count() == 1


def test_one_failed_email_about_the_change_does_not_stop_the_others(
    publisher, airfield, instructor, other_instructor, student, second_student
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    accepted_request(assignment, student, instructor)
    accepted_request(assignment, second_student, instructor)
    real_send = roster_publish.send_mail

    def fail_for_the_first(**kwargs):
        if kwargs["recipient_list"] == [student.email]:
            raise RuntimeError("mail is down")
        return real_send(**kwargs)

    mail.outbox.clear()
    with patch.object(roster_publish, "send_mail", side_effect=fail_for_the_first):
        response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assert [message.to for message in mail.outbox] == [[second_student.email]]
    shown = " ".join(shown_messages(response))
    assert "1 of 2 student(s) were told" in shown
    assert "The e-mail to Student Member about the instruction request(s) on" in shown
    assert Notification.objects.filter(user__in=[student, second_student]).count() == 2


def test_a_student_without_an_email_address_is_told_in_the_app_only(
    publisher, airfield, instructor, other_instructor, student
):
    student.email = ""
    student.save()
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE, location=airfield, instructor=instructor
    )
    accepted_request(assignment, student, instructor)
    mail.outbox.clear()

    response = publisher([(DAY_ONE, {"instructor": str(other_instructor.pk)})])

    assert mail.outbox == []
    assert Notification.objects.filter(user=student).count() == 1
    assert any(
        "Student Member has no e-mail address" in m
        for m in shown_messages(response, "warning")
    )


# ---------------------------------------------------------------------------
# Surge notices after a republish empties the surge slot (#1396)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "draft_role, surge_field, flag",
    [
        ("surge_instructor", "surge_instructor", "surge_notified"),
        ("surge_towpilot", "surge_tow_pilot", "tow_surge_notified"),
    ],
)
def test_emptying_a_surge_slot_lets_the_surge_notice_go_out_again(
    publisher, airfield, instructor, other_instructor, draft_role, surge_field, flag
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_notified=True,
        tow_surge_notified=True,
        **{surge_field: other_instructor},
    )
    other_flag = ({"surge_notified", "tow_surge_notified"} - {flag}).pop()

    publisher([(DAY_ONE, {"instructor": str(instructor.pk), draft_role: ""})])

    assignment.refresh_from_db()
    assert getattr(assignment, surge_field) is None
    assert getattr(assignment, flag) is False
    # The other role's slot was not emptied by this publish.
    assert getattr(assignment, other_flag) is True


def test_a_surge_slot_that_stays_filled_keeps_its_notice_flag(
    publisher, airfield, instructor, other_instructor
):
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
        surge_notified=True,
    )

    publisher([(DAY_ONE, {"instructor": str(instructor.pk)})])

    assignment.refresh_from_db()
    assert assignment.surge_instructor == other_instructor
    assert assignment.surge_notified is True


def test_the_surge_notice_goes_out_again_after_the_slot_is_emptied(
    publisher, site_config, airfield, instructor, other_instructor, student
):
    from duty_roster.views import _check_surge_instructor_needed

    site_config.instruction_surge_threshold = 1
    site_config.save()
    assignment = DutyAssignment.objects.create(
        date=DAY_ONE,
        location=airfield,
        instructor=instructor,
        surge_instructor=other_instructor,
        surge_notified=True,
    )
    accepted_request(assignment, student, instructor)
    publisher([(DAY_ONE, {"instructor": str(instructor.pk), "surge_instructor": ""})])
    assignment.refresh_from_db()

    with patch(
        "duty_roster.views._notify_surge_instructor_needed", return_value=True
    ) as notify:
        _check_surge_instructor_needed(assignment)

    notify.assert_called_once()
    assignment.refresh_from_db()
    assert assignment.surge_notified is True
