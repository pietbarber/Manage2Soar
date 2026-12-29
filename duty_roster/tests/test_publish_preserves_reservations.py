"""Publishing a roster keeps what members have booked on its days (#1308).

A day that stays in the roster is updated in place, so the instruction
requests that hang off its ``DutyAssignment`` survive. A day that is dropped
from the roster while members have instruction requests or glider
reservations on it is only removed after the publisher confirms, and those
members are then told that the day and their bookings are cancelled.
"""

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse

from duty_roster import roster_publish
from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyRoleDefinition,
    GliderReservation,
    InstructionSlot,
)
from logsheet.models import Airfield, Glider
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration

# Two operating days a month ahead, a week apart, and the range around them.
DAY_ONE = date.today() + timedelta(days=30)
DAY_TWO = DAY_ONE + timedelta(days=7)
RANGE_START = DAY_ONE - timedelta(days=2)
RANGE_END = DAY_TWO + timedelta(days=2)
OUTSIDE_RANGE = RANGE_END + timedelta(days=10)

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
        joined_club=date.today(),
        **extra,
    )


def booking_keys(*days):
    """What the confirmation form posts back: every booking on ``days``."""
    assignments = DutyAssignment.objects.filter(date__in=days)
    removed = roster_publish.collect_removed_days(assignments)
    return ",".join(key for day in removed for key in day.booking_keys)


def shown_messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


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
    """Return ``publish(entries, **post)``: store a draft, then POST publish."""
    client.login(username="rm1308", password="testpass123")
    url = reverse("duty_roster:propose_roster")

    def publish(entries, **post):
        session = client.session
        session["proposed_roster"] = [
            {"date": day.isoformat(), "slots": slots, "diagnostics": {}}
            for day, slots in entries
        ]
        session["proposed_roster_range"] = {
            "start_date": RANGE_START.isoformat(),
            "end_date": RANGE_END.isoformat(),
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
    past = date.today() - timedelta(days=3)
    dropped = DutyAssignment.objects.create(
        date=past, location=airfield, instructor=instructor
    )
    request_instruction(dropped, student, instructor)
    mail.outbox.clear()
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
    assert not Notification.objects.filter(user=student).exists()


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

    assert response.status_code == 302
    kept.refresh_from_db()
    assert kept.instructor == instructor
    assert DutyAssignment.objects.filter(pk=dropped.pk).exists()
    assert InstructionSlot.objects.filter(pk=slot.pk).exists()
    reservation.refresh_from_db()
    assert reservation.status == "confirmed"
    assert not DutyAssignment.objects.filter(date=new_day).exists()
    assert mail.outbox == []
    assert not Notification.objects.filter(user=student).exists()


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
        date=date.today(), location=airfield, instructor=instructor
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
