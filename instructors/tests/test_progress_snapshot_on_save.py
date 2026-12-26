"""Issue #1257: the progress snapshot must include the session just entered.

``StudentProgressSnapshot`` is computed from the lesson score rows. Both
instruction forms save the parent record first and write its scores afterwards,
so a recompute triggered by the parent's ``post_save`` signal runs before the
new scores exist. These tests submit the real forms and check the snapshot that
is stored once the request has finished.

Without the second refresh the stored snapshot lags one step: zero progress
after a student's first session (though the session itself is counted), and
the pre-edit scores after an edit.

``instructors.signals.is_safe_to_run_signals`` skips the snapshot receivers
when ``sys.argv`` contains the exact element ``test`` or ``pytest`` (for
example ``manage.py test``). Whether that matches depends on how the run was
launched, so the ``live_snapshot_signals`` fixture forces them on and the tests
always run the production sequence: signal first, scores second.
"""

from datetime import date, timedelta

import pytest
from django.urls import reverse

from instructors.models import (
    GroundInstruction,
    InstructionReport,
    LessonScore,
    StudentProgressSnapshot,
    TrainingLesson,
)
from members.models import Member


@pytest.fixture(autouse=True)
def live_snapshot_signals(monkeypatch):
    monkeypatch.setattr("instructors.signals.is_safe_to_run_signals", lambda: True)


@pytest.fixture
def instructor(db):
    return Member.objects.create(
        username="snapshot-instructor",
        first_name="Ivy",
        last_name="Instructor",
        is_superuser=True,
    )


@pytest.fixture
def student(db):
    return Member.objects.create(
        username="snapshot-student", first_name="Sam", last_name="Student"
    )


@pytest.fixture
def lessons(db):
    """Two solo-required lessons, one of which is also required for the rating."""
    return [
        TrainingLesson.objects.create(
            code="S1", title="Solo one", sort_key="00001", far_requirement="61.87(d)"
        ),
        TrainingLesson.objects.create(
            code="S2",
            title="Solo and rating",
            sort_key="00002",
            far_requirement="61.87(i)",
            pts_reference="PTS IV.A",
        ),
    ]


def _formset_data(lessons, scores):
    data = {
        "form-TOTAL_FORMS": str(len(lessons)),
        "form-INITIAL_FORMS": "0",
        "form-MIN_NUM_FORMS": "0",
        "form-MAX_NUM_FORMS": "1000",
    }
    for index, (lesson, score) in enumerate(zip(lessons, scores)):
        data[f"form-{index}-lesson"] = str(lesson.pk)
        data[f"form-{index}-score"] = score
    return data


def _post_flight_report(client, student, lessons, scores, report_date=None):
    report_date = report_date or date.today()
    url = reverse(
        "instructors:fill_instruction_report",
        args=[student.pk, report_date.isoformat()],
    )
    data = {"report_text": "<p>Good progress.</p>", **_formset_data(lessons, scores)}
    return client.post(url, data)


def _post_ground_session(client, student, lessons, scores):
    url = reverse("instructors:log_ground_instruction") + f"?student={student.pk}"
    data = {
        "date": date.today().isoformat(),
        "duration": "0:30",
        "notes": "<p>Briefing.</p>",
        **_formset_data(lessons, scores),
    }
    return client.post(url, data)


@pytest.mark.django_db
def test_new_flight_report_scores_are_in_the_snapshot(
    client, instructor, student, lessons
):
    client.force_login(instructor)

    response = _post_flight_report(client, student, lessons, ["3", "4"])

    assert response.status_code == 302
    assert LessonScore.objects.filter(report__student=student).count() == 2
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 1
    assert snapshot.solo_progress == 1.0
    assert snapshot.checkride_progress == 1.0


@pytest.mark.django_db
def test_editing_a_flight_report_replaces_its_scores_in_the_snapshot(
    client, instructor, student, lessons
):
    client.force_login(instructor)
    _post_flight_report(client, student, lessons, ["3", "4"])

    response = _post_flight_report(client, student, lessons, ["2", "3"])

    assert response.status_code == 302
    assert InstructionReport.objects.filter(student=student).count() == 1
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 1
    # Only the second lesson is still at solo standard, and nothing is at
    # rating standard any more.
    assert snapshot.solo_progress == 0.5
    assert snapshot.checkride_progress == 0.0


@pytest.mark.django_db
def test_new_ground_session_scores_are_in_the_snapshot(
    client, instructor, student, lessons
):
    client.force_login(instructor)

    response = _post_ground_session(client, student, lessons, ["3", ""])

    assert response.status_code == 302
    assert GroundInstruction.objects.filter(student=student).count() == 1
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 1
    assert snapshot.solo_progress == 0.5
    assert snapshot.checkride_progress == 0.0


@pytest.mark.django_db
def test_snapshot_counts_flight_and_ground_sessions_together(
    client, instructor, student, lessons
):
    client.force_login(instructor)
    _post_flight_report(
        client, student, lessons, ["3", ""], date.today() - timedelta(days=1)
    )

    _post_ground_session(client, student, lessons, ["", "4"])

    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 2
    assert snapshot.solo_progress == 1.0
    assert snapshot.checkride_progress == 1.0


@pytest.mark.django_db
def test_invalid_flight_report_leaves_no_snapshot(client, instructor, student, lessons):
    client.force_login(instructor)

    response = _post_flight_report(client, student, lessons, ["not-a-score", "4"])

    assert response.status_code == 200
    assert not InstructionReport.objects.filter(student=student).exists()
    assert not StudentProgressSnapshot.objects.filter(student=student).exists()
