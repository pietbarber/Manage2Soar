"""The "Add Qualification Only" button on the flight instruction report page
(issue #1344)."""

from datetime import date

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse

from instructors.models import (
    ClubQualificationType,
    InstructionReport,
    LessonScore,
    MemberQualification,
    TrainingLesson,
)
from members.models import Member


@pytest.fixture
def instructor(db):
    user = Member.objects.create_user(
        username="instructor_1344",
        password="x",
        membership_status="Full Member",
        instructor=True,
    )
    user._sync_groups()
    return user


@pytest.fixture
def student(db):
    return Member.objects.create_user(
        username="student_1344",
        password="x",
        email="student_1344@example.org",
        membership_status="Full Member",
    )


@pytest.fixture
def qualification(db):
    return ClubQualificationType.objects.create(code="ASK", name="ASK-21 back seat")


@pytest.fixture
def url(student):
    return reverse(
        "instructors:fill_instruction_report",
        args=[student.pk, date.today().isoformat()],
    )


def button_post(qualification_type, **changes):
    """The fields ``submitQualificationOnly()`` copies into the hidden form."""
    data = {
        "form_type": "qualification",
        "qualification": qualification_type.pk,
        "is_qualified": "on",
        "date_awarded": date.today().isoformat(),
        "expiration_date": "",
        "notes": "Checked out today.",
    }
    data.update(changes)
    return data


# The button itself; its label also appears in an HTML comment.
BUTTON = 'onclick="submitQualificationOnly()"'


def messages_of(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


def test_button_assigns_the_qualification(
    client, instructor, student, qualification, url
):
    client.force_login(instructor)

    response = client.post(url, button_post(qualification))

    assert response.status_code == 302
    assert response.url == url
    assert messages_of(response) == ["Qualification assigned successfully."]
    awarded = MemberQualification.objects.get(member=student)
    assert awarded.qualification == qualification
    assert awarded.is_qualified
    assert awarded.instructor == instructor
    assert awarded.date_awarded == date.today()
    assert awarded.notes == "Checked out today."


def test_button_leaves_the_days_report_and_scores_alone(
    client, instructor, student, qualification, url
):
    report = InstructionReport.objects.create(
        student=student,
        instructor=instructor,
        report_date=date.today(),
        report_text="<p>Flew two pattern tows today.</p>",
    )
    lesson = TrainingLesson.objects.create(code="1a", title="Preflight")
    LessonScore.objects.create(report=report, lesson=lesson, score="2")
    client.force_login(instructor)

    response = client.post(url, button_post(qualification))

    assert response.status_code == 302
    report.refresh_from_db()
    assert report.report_text == "<p>Flew two pattern tows today.</p>"
    assert list(report.lesson_scores.values_list("lesson_id", "score")) == [
        (lesson.pk, "2")
    ]
    # No instruction report e-mail: no report was filed.
    assert mail.outbox == []


def test_button_files_no_report_when_none_exists(
    client, instructor, student, qualification, url
):
    client.force_login(instructor)

    response = client.post(url, button_post(qualification))

    assert response.status_code == 302
    assert MemberQualification.objects.filter(member=student).exists()
    assert not InstructionReport.objects.exists()


def test_unticked_box_records_the_member_as_not_qualified(
    client, instructor, student, qualification, url
):
    client.force_login(instructor)

    # The script sends an empty string for an unticked box.
    client.post(url, button_post(qualification, is_qualified=""))

    assert MemberQualification.objects.get(member=student).is_qualified is False


def test_invalid_qualification_shows_the_page_with_the_report_still_in_it(
    client, instructor, student, qualification, url
):
    report = InstructionReport.objects.create(
        student=student,
        instructor=instructor,
        report_date=date.today(),
        report_text="<p>Flew two pattern tows today.</p>",
    )
    lesson = TrainingLesson.objects.create(code="1a", title="Preflight")
    LessonScore.objects.create(report=report, lesson=lesson, score="2")
    client.force_login(instructor)

    response = client.post(url, button_post(qualification, qualification=""))

    assert response.status_code == 200
    # The stored scores and the version the next full save will be checked
    # against are those of the stored report.
    assert [form.initial for form in response.context["formset"]] == [
        {"lesson": lesson.pk, "score": "2"}
    ]
    assert response.context["report_version"] == report.updated_at.isoformat()
    assert messages_of(response) == ["Please correct the qualification form errors."]
    assert not MemberQualification.objects.exists()
    # The report form is the stored report, not an empty one.
    assert (
        response.context["report_form"]["report_text"].value()
        == "<p>Flew two pattern tows today.</p>"
    )
    assert "qualification" in response.context["qualification_form"].errors
    assert "This field is required." in response.content.decode()


def test_invalid_date_shows_the_page_with_the_qualification_still_selected(
    client, instructor, student, qualification, url
):
    client.force_login(instructor)

    response = client.post(
        url, button_post(qualification, expiration_date="not a date")
    )

    assert response.status_code == 200
    assert not MemberQualification.objects.exists()
    assert f'<option value="{qualification.pk}" selected>' in response.content.decode()


def test_button_is_refused_without_qualification_assignment_access(
    client, student, qualification, url, monkeypatch
):
    """A member who may file reports but not assign qualifications."""
    filer = Member.objects.create_user(
        username="filer_1344",
        password="x",
        membership_status="Full Member",
        instructor=True,
    )
    monkeypatch.setattr(
        "instructors.views.has_qualification_assignment_access", lambda user: False
    )
    filer._sync_groups()
    client.force_login(filer)

    # The page offers neither the card nor the button ...
    page = client.get(url).content.decode()
    assert 'id="qualificationFormFields"' not in page
    assert BUTTON not in page

    # ... and a hand-made post is refused.
    response = client.post(url, button_post(qualification))

    assert response.status_code == 403
    assert not MemberQualification.objects.exists()


def test_page_offers_the_card_and_button_with_assignment_access(
    client, instructor, student, qualification, url
):
    client.force_login(instructor)

    page = client.get(url).content.decode()

    assert 'id="qualificationFormFields"' in page
    assert BUTTON in page
