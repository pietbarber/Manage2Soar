"""Stale overdue-SPR reminders are hidden on every member-facing display
(issue #1295)."""

from datetime import timedelta

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from instructors.utils import OVERDUE_SPR_NOTIFICATION_FRAGMENT
from logsheet.models import Airfield, Flight, Glider, Logsheet
from notifications.context_processors import notifications as notifications_context
from notifications.models import Notification
from notifications.services import get_display_notifications

SPR_REMINDER = f"You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)"


def make_member(django_user_model, username):
    return django_user_model.objects.create_user(
        username=username, password="pw", membership_status="Full Member"
    )


@pytest.fixture
def instructor(django_user_model):
    return make_member(django_user_model, "spr_instructor")


def give_overdue_spr(instructor, django_user_model):
    """A finalized instructional flight 8 days ago with no report filed."""
    student = make_member(django_user_model, "spr_student")
    logsheet = Logsheet.objects.create(
        log_date=timezone.localdate() - timedelta(days=8),
        airfield=Airfield.objects.create(identifier="T295", name="Test 295"),
        created_by=instructor,
        finalized=True,
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=student,
        instructor=instructor,
        glider=Glider.objects.create(make="Schweizer", model="2-33", n_number="N295"),
        flight_type="dual",
    )


def notify(user, message, **extra):
    return Notification.objects.create(user=user, message=message, **extra)


def list_page(client, user):
    client.force_login(user)
    response = client.get(reverse("notifications_list"))
    assert response.status_code == 200
    return response


@pytest.mark.django_db
def test_list_page_hides_stale_spr_reminder_and_keeps_ordinary_notification(
    client, instructor
):
    stale = notify(instructor, SPR_REMINDER)
    notify(instructor, "Ordinary notification")

    response = list_page(client, instructor)

    content = response.content.decode()
    assert OVERDUE_SPR_NOTIFICATION_FRAGMENT not in content
    assert "Ordinary notification" in content
    stale.refresh_from_db()
    assert stale.dismissed is False


@pytest.mark.django_db
def test_list_page_shows_spr_reminder_while_reports_are_overdue(
    client, instructor, django_user_model
):
    give_overdue_spr(instructor, django_user_model)
    notify(instructor, SPR_REMINDER)

    response = list_page(client, instructor)

    assert OVERDUE_SPR_NOTIFICATION_FRAGMENT in response.content.decode()


@pytest.mark.django_db
def test_list_page_hides_dismissed_expired_and_other_users_notifications(
    client, instructor, django_user_model
):
    other = make_member(django_user_model, "spr_other")
    notify(instructor, "Dismissed one", dismissed=True)
    notify(instructor, "Expired one", created_at=timezone.now() - timedelta(days=31))
    notify(other, "Someone else's")
    notify(instructor, "Visible one")

    content = list_page(client, instructor).content.decode()

    assert "Visible one" in content
    assert "Dismissed one" not in content
    assert "Expired one" not in content
    assert "Someone else's" not in content


@pytest.mark.django_db
def test_context_processor_and_list_page_show_the_same_notifications(
    client, instructor
):
    notify(instructor, SPR_REMINDER)
    older = notify(instructor, "Older", created_at=timezone.now() - timedelta(days=2))
    newer = notify(instructor, "Newer")
    request = RequestFactory().get("/")
    request.user = instructor

    from_helper = get_display_notifications(instructor)
    from_context_processor = notifications_context(request)["notifications"]
    from_list_page = list(list_page(client, instructor).context["notifications"])

    assert from_helper == [newer, older]
    assert from_context_processor == [newer, older]
    assert from_list_page == [newer, older]


@pytest.mark.django_db
def test_overdue_check_is_skipped_when_no_spr_reminder_is_present(
    instructor, monkeypatch
):
    def fail(*args, **kwargs):
        raise AssertionError("overdue-SPR check should not run")

    monkeypatch.setattr("instructors.utils.get_instructor_has_overdue_sprs", fail)
    ordinary = notify(instructor, "Ordinary notification")

    assert get_display_notifications(instructor) == [ordinary]
