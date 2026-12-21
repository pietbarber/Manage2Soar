from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.management import call_command
from django.urls import reverse

from billing.models import ClubObligation, ObligationCompletion
from billing.obligation_forms import ClubObligationForm
from billing.obligations import (
    OVERDUE_STAGE,
    add_months,
    record_completion,
    reminder_stage_due,
    send_obligation_reminders,
)
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today

TODAY = date(2026, 6, 15)


@pytest.fixture(autouse=True)
def no_email_redirect(settings):
    settings.EMAIL_DEV_MODE = False


@pytest.fixture
def treasurer(db):
    member = Member.objects.create_user(
        username="obligation-treasurer",
        email="treasurer@example.com",
        first_name="Terry",
        treasurer=True,
        membership_status="Full Member",
    )
    member.groups.add(Group.objects.get(name="Treasurer"))
    return member


@pytest.fixture
def secretary(db):
    return Member.objects.create_user(
        username="obligation-secretary",
        email="secretary@example.com",
        membership_status="Full Member",
    )


@pytest.fixture
def member(db):
    return Member.objects.create_user(
        username="obligation-member", membership_status="Full Member"
    )


def make_obligation(**overrides):
    values = dict(
        name="IRS Form 990-N",
        agency="IRS",
        interval_months=12,
        next_due_date=TODAY + timedelta(days=90),
        reminder_days="60, 30, 7",
    )
    values.update(overrides)
    return ClubObligation.objects.create(**values)


# ---------------------------------------------------------------------------
# Due-date math and completing a cycle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "start, months, expected",
    [
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2028, 2, 29), 12, date(2029, 2, 28)),
        (date(2026, 11, 15), 3, date(2027, 2, 15)),
        (date(2026, 5, 15), 24, date(2028, 5, 15)),
    ],
)
def test_add_months_clamps_to_month_end(start, months, expected):
    assert add_months(start, months) == expected


@pytest.mark.django_db
def test_completion_moves_due_date_from_old_due_date_and_resets_reminders(treasurer):
    obligation = make_obligation(
        next_due_date=date(2026, 5, 15),
        interval_months=24,
        reminder_stage_sent=OVERDUE_STAGE,
        last_reminded_on=TODAY,
    )

    completion = record_completion(
        obligation,
        completed_on=TODAY,
        completed_by=treasurer,
        amount_paid=Decimal("20.00"),
        confirmation="SI-100 #123",
        recorded_by=treasurer,
    )

    obligation.refresh_from_db()
    # Filed a month late, but the schedule stays anchored to May 15.
    assert obligation.next_due_date == date(2028, 5, 15)
    assert obligation.is_active
    assert obligation.reminder_stage_sent is None
    assert obligation.last_reminded_on is None
    assert completion.due_date == date(2026, 5, 15)
    assert completion.amount_paid == Decimal("20.00")


@pytest.mark.django_db
def test_one_time_obligation_becomes_inactive_when_completed(treasurer):
    obligation = make_obligation(interval_months=None, next_due_date=TODAY)

    record_completion(obligation, completed_on=TODAY, recorded_by=treasurer)

    obligation.refresh_from_db()
    assert not obligation.is_active
    assert obligation.next_due_date == TODAY


# ---------------------------------------------------------------------------
# When reminders are due
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_reminder_stages_send_once_each_and_only_the_closest():
    obligation = make_obligation(next_due_date=TODAY + timedelta(days=61))
    assert reminder_stage_due(obligation, TODAY) is None

    obligation.next_due_date = TODAY + timedelta(days=60)
    assert reminder_stage_due(obligation, TODAY) == 60
    obligation.reminder_stage_sent = 60
    assert reminder_stage_due(obligation, TODAY) is None

    # Missed runs (or a late-added item) skip straight to the closest stage.
    obligation.next_due_date = TODAY + timedelta(days=5)
    assert reminder_stage_due(obligation, TODAY) == 7


@pytest.mark.django_db
def test_overdue_reminders_repeat_weekly():
    obligation = make_obligation(next_due_date=TODAY, reminder_stage_sent=7)
    assert reminder_stage_due(obligation, TODAY) == OVERDUE_STAGE

    obligation.reminder_stage_sent = OVERDUE_STAGE
    obligation.last_reminded_on = TODAY
    assert reminder_stage_due(obligation, TODAY + timedelta(days=6)) is None
    assert reminder_stage_due(obligation, TODAY + timedelta(days=7)) == OVERDUE_STAGE


@pytest.mark.django_db
def test_inactive_obligations_are_never_reminded():
    obligation = make_obligation(next_due_date=TODAY, is_active=False)
    assert reminder_stage_due(obligation, TODAY) is None


# ---------------------------------------------------------------------------
# Sending reminders
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_reminder_goes_to_responsible_member_once(treasurer, secretary):
    obligation = make_obligation(
        name="CA Statement of Information",
        responsible=secretary,
        next_due_date=TODAY + timedelta(days=30),
    )

    summary = send_obligation_reminders(TODAY)

    assert summary["email_count"] == 1
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["secretary@example.com"]
    assert "CA Statement of Information" in mail.outbox[0].subject
    path = reverse("billing:obligation_detail", args=[obligation.pk])
    assert path in mail.outbox[0].body
    assert Notification.objects.filter(user=secretary, url=path).count() == 1
    assert not Notification.objects.filter(user=treasurer).exists()

    obligation.refresh_from_db()
    assert obligation.reminder_stage_sent == 30
    assert obligation.last_reminded_on == TODAY

    # Running again the same day sends nothing new.
    send_obligation_reminders(TODAY)
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_unassigned_reminder_goes_to_treasurers(treasurer, member):
    make_obligation(next_due_date=TODAY - timedelta(days=3))

    send_obligation_reminders(TODAY)

    assert [message.to for message in mail.outbox] == [["treasurer@example.com"]]
    assert mail.outbox[0].subject.startswith("Overdue:")
    assert not Notification.objects.filter(user=member).exists()


@pytest.mark.django_db
def test_inactive_responsible_member_falls_back_to_treasurers(treasurer, secretary):
    secretary.is_active = False
    secretary.save(update_fields=["is_active"])
    make_obligation(responsible=secretary, next_due_date=TODAY)

    send_obligation_reminders(TODAY)

    assert [message.to for message in mail.outbox] == [["treasurer@example.com"]]


@pytest.mark.django_db
def test_dry_run_sends_nothing_and_keeps_state(treasurer):
    obligation = make_obligation(next_due_date=TODAY)

    summary = send_obligation_reminders(TODAY, dry_run=True)

    assert summary["obligation_count"] == 1
    assert mail.outbox == []
    assert not Notification.objects.exists()
    obligation.refresh_from_db()
    assert obligation.reminder_stage_sent is None


@pytest.mark.django_db
def test_no_reminders_while_billing_is_disabled(treasurer):
    SiteConfiguration.objects.update(billing_app_enabled=False)
    make_obligation(next_due_date=TODAY)

    summary = send_obligation_reminders(TODAY)

    assert summary["obligation_count"] == 0
    assert mail.outbox == []


@pytest.mark.django_db
def test_reminder_command_runs(treasurer):
    make_obligation(next_due_date=get_club_today())

    call_command("send_obligation_reminders", verbosity=0)

    assert len(mail.outbox) == 1


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value, expected",
    [("7,60, 30 ,30", "60, 30, 7"), ("", ""), ("14", "14")],
)
def test_reminder_days_are_normalized(value, expected):
    form = ClubObligationForm(
        data={
            "name": "Insurance",
            "next_due_date": "2027-02-01",
            "reminder_days": value,
        }
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["reminder_days"] == expected


@pytest.mark.django_db
@pytest.mark.parametrize("value", ["soon", "0", "-5", "1000", "7.5"])
def test_reminder_days_reject_bad_values(value):
    form = ClubObligationForm(
        data={
            "name": "Insurance",
            "next_due_date": "2027-02-01",
            "reminder_days": value,
        }
    )
    assert not form.is_valid()
    assert "reminder_days" in form.errors


# ---------------------------------------------------------------------------
# Pages and access
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_treasurer_adds_and_lists_obligations(client, treasurer):
    client.force_login(treasurer)

    response = client.post(
        reverse("billing:obligation_create"),
        {
            "name": "Aircraft property tax",
            "agency": "County Assessor",
            "next_due_date": "2027-08-31",
            "interval_months": "12",
            "reminder_days": "30, 7",
            "expected_cost": "750.00",
        },
    )

    obligation = ClubObligation.objects.get(name="Aircraft property tax")
    assert response.status_code == 302
    assert obligation.interval_months == 12
    assert obligation.responsible is None
    assert obligation.created_by == treasurer
    response = client.get(reverse("billing:obligation_list"))
    assert response.status_code == 200
    assert b"Aircraft property tax" in response.content


@pytest.mark.django_db
def test_ordinary_member_is_denied(client, member):
    make_obligation()
    client.force_login(member)

    assert client.get(reverse("billing:obligation_list")).status_code == 403
    assert client.get(reverse("billing:obligation_create")).status_code == 403


@pytest.mark.django_db
def test_assigned_member_sees_and_completes_only_their_obligations(client, secretary):
    mine = make_obligation(name="Statement of Information", responsible=secretary)
    other = make_obligation(name="Insurance renewal")
    client.force_login(secretary)

    listing = client.get(reverse("billing:obligation_list"))
    assert b"Statement of Information" in listing.content
    assert b"Insurance renewal" not in listing.content
    assert (
        client.get(reverse("billing:obligation_detail", args=[other.pk])).status_code
        == 403
    )
    assert (
        client.get(reverse("billing:obligation_edit", args=[mine.pk])).status_code
        == 403
    )

    response = client.post(
        reverse("billing:obligation_complete", args=[mine.pk]),
        {
            "due_date": mine.next_due_date.isoformat(),
            "completed_on": get_club_today().isoformat(),
            "confirmation": "ABC-1",
        },
    )

    assert response.status_code == 302
    completion = ObligationCompletion.objects.get(obligation=mine)
    assert completion.recorded_by == secretary
    assert completion.confirmation == "ABC-1"
    assert not ObligationCompletion.objects.filter(obligation=other).exists()


@pytest.mark.django_db
def test_completion_date_cannot_be_in_the_future(client, treasurer):
    obligation = make_obligation()
    client.force_login(treasurer)

    response = client.post(
        reverse("billing:obligation_complete", args=[obligation.pk]),
        {
            "due_date": obligation.next_due_date.isoformat(),
            "completed_on": (get_club_today() + timedelta(days=1)).isoformat(),
        },
    )

    assert response.status_code == 400
    assert not ObligationCompletion.objects.exists()


@pytest.mark.django_db
def test_repeated_mark_as_done_records_one_cycle(client, treasurer):
    obligation = make_obligation(next_due_date=date(2026, 5, 15))
    client.force_login(treasurer)
    data = {
        "due_date": "2026-05-15",
        "completed_on": get_club_today().isoformat(),
    }
    url = reverse("billing:obligation_complete", args=[obligation.pk])

    client.post(url, data)
    client.post(url, data)

    obligation.refresh_from_db()
    assert obligation.next_due_date == date(2027, 5, 15)
    assert ObligationCompletion.objects.filter(obligation=obligation).count() == 1


@pytest.mark.django_db
def test_changing_the_due_date_restarts_reminders(client, treasurer):
    obligation = make_obligation(reminder_stage_sent=7, last_reminded_on=TODAY)
    client.force_login(treasurer)

    client.post(
        reverse("billing:obligation_edit", args=[obligation.pk]),
        {
            "name": obligation.name,
            "next_due_date": "2027-03-01",
            "interval_months": "12",
            "reminder_days": "60, 30, 7",
            "is_active": "on",
        },
    )

    obligation.refresh_from_db()
    assert obligation.next_due_date == date(2027, 3, 1)
    assert obligation.reminder_stage_sent is None
    assert obligation.last_reminded_on is None
