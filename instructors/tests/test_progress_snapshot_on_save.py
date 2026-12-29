"""Issue #1257: the progress snapshot must include the session just entered.

``StudentProgressSnapshot`` is computed from the lesson score rows. Both
instruction forms save the parent record first and write its scores afterwards,
and refresh the snapshot themselves once the scores are written, in the same
transaction. These tests submit the real forms and check the snapshot that is
stored once the request has finished.

When #1257 was fixed the parent's ``post_save`` receiver recomputed at once,
before the scores existed, so without the view's refresh the stored snapshot
lagged one step. Since Issue #1335 the receivers in ``instructors.signals``
recompute after the commit instead. Most tests here run inside the test
transaction, which never commits, so what they check is the view's own
refresh; ``test_progress_snapshot_signals`` covers the receivers.

``instructors.signals.is_safe_to_run_signals`` skips the snapshot receivers
when ``sys.argv`` contains the exact element ``test`` or ``pytest`` (for
example ``manage.py test``). Whether that matches depends on how the run was
launched, so the ``live_snapshot_signals`` fixture forces them on.
"""

import threading
from datetime import date, timedelta

import pytest
from django.db import connection, transaction
from django.urls import reverse

from instructors.models import (
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    StudentProgressSnapshot,
    TrainingLesson,
)
from instructors.utils import update_student_progress_snapshot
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


class _RefreshFailed(Exception):
    pass


def _fail_the_final_refresh(monkeypatch):
    """Make the view's own refresh raise; the receivers' one is not patched."""

    def fail(student):
        raise _RefreshFailed

    monkeypatch.setattr("instructors.views.update_student_progress_snapshot", fail)


@pytest.mark.django_db
def test_failed_refresh_rolls_back_a_new_flight_report(
    client, instructor, student, lessons, monkeypatch
):
    client.force_login(instructor)
    _fail_the_final_refresh(monkeypatch)

    with pytest.raises(_RefreshFailed):
        _post_flight_report(client, student, lessons, ["3", "4"])

    assert not InstructionReport.objects.filter(student=student).exists()
    assert not LessonScore.objects.filter(report__student=student).exists()
    assert not StudentProgressSnapshot.objects.filter(student=student).exists()


@pytest.mark.django_db
def test_failed_refresh_leaves_an_edited_flight_report_as_it_was(
    client, instructor, student, lessons, monkeypatch
):
    client.force_login(instructor)
    _post_flight_report(client, student, lessons, ["3", "4"])
    _fail_the_final_refresh(monkeypatch)

    with pytest.raises(_RefreshFailed):
        _post_flight_report(client, student, lessons, ["1", "1"])

    scores = LessonScore.objects.filter(report__student=student)
    assert sorted(scores.values_list("score", flat=True)) == ["3", "4"]
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.solo_progress == 1.0
    assert snapshot.checkride_progress == 1.0


@pytest.mark.django_db
def test_retry_after_a_failed_refresh_records_one_ground_session(
    client, instructor, student, lessons, monkeypatch
):
    client.force_login(instructor)

    with monkeypatch.context() as patched:
        _fail_the_final_refresh(patched)
        with pytest.raises(_RefreshFailed):
            _post_ground_session(client, student, lessons, ["3", "4"])

    assert not GroundInstruction.objects.filter(student=student).exists()
    assert not GroundLessonScore.objects.filter(session__student=student).exists()

    response = _post_ground_session(client, student, lessons, ["3", "4"])

    assert response.status_code == 302
    assert GroundInstruction.objects.filter(student=student).count() == 1
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 1
    assert snapshot.solo_progress == 1.0


def _record_rows_present_when_the_view_locks(monkeypatch):
    """Record how many training records exist when a view takes the lock."""
    from instructors import utils

    seen = []

    def recording_lock(student):
        seen.append(
            InstructionReport.objects.filter(student=student).count()
            + GroundInstruction.objects.filter(student=student).count()
        )
        return utils.lock_student_progress_snapshot(student)

    monkeypatch.setattr(
        "instructors.views.lock_student_progress_snapshot", recording_lock
    )
    return seen


@pytest.mark.django_db
def test_flight_report_view_locks_the_student_before_it_writes(
    client, instructor, student, lessons, monkeypatch
):
    client.force_login(instructor)
    seen = _record_rows_present_when_the_view_locks(monkeypatch)

    _post_flight_report(client, student, lessons, ["3", "4"])

    assert seen == [0]
    assert InstructionReport.objects.filter(student=student).count() == 1


@pytest.mark.django_db
def test_ground_session_view_locks_the_student_before_it_writes(
    client, instructor, student, lessons, monkeypatch
):
    client.force_login(instructor)
    seen = _record_rows_present_when_the_view_locks(monkeypatch)

    _post_ground_session(client, student, lessons, ["3", "4"])

    assert seen == [0]
    assert GroundInstruction.objects.filter(student=student).count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_refresh_waits_for_the_session_being_saved(
    instructor, student, lessons
):
    """A recompute for the same student must not overwrite a newer result.

    One connection is part-way through saving a report: its scores are
    written and its snapshot refreshed, but nothing is committed. A second
    connection recomputes the same student's snapshot. It cannot see the
    uncommitted scores, so if it went ahead it would store zero progress,
    and that write would land after the first one. It has to wait, and
    then count the scores that were committed while it waited.
    """
    StudentProgressSnapshot.objects.create(student=student)
    finished = threading.Event()
    errors = []

    def recompute_on_another_connection():
        try:
            update_student_progress_snapshot(student)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connection.close()
            finished.set()

    with transaction.atomic():
        report = InstructionReport.objects.create(
            student=student, instructor=instructor, report_date=date.today()
        )
        for lesson, score in zip(lessons, ["3", "4"]):
            LessonScore.objects.create(report=report, lesson=lesson, score=score)
        update_student_progress_snapshot(student)

        worker = threading.Thread(target=recompute_on_another_connection)
        worker.start()
        assert not finished.wait(1.0), "the second recompute did not wait"

    worker.join(timeout=10)
    assert finished.is_set()
    assert errors == []
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    assert snapshot.sessions == 1
    assert snapshot.solo_progress == 1.0
    assert snapshot.checkride_progress == 1.0
