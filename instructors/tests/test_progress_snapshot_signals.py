"""Issue #1335: every ORM write to a training record refreshes the snapshot.

``StudentProgressSnapshot`` is computed from the report, session and score
rows. The receivers in ``instructors.signals`` recompute it after the
transaction that changed any of those rows commits. These tests change the
rows the ways the instruction forms do not (Django admin, deletion, the
legacy import) and check the snapshot that is stored afterwards.

The recompute is registered with ``transaction.on_commit``. Most tests here
run inside the test transaction, which never commits, so they run the
registered callbacks with ``django_capture_on_commit_callbacks``. The tests
marked ``transaction=True`` commit for real.

``instructors.signals.is_safe_to_run_signals`` skips the snapshot receivers
when ``sys.argv`` contains the exact element ``test`` or ``pytest``. Whether
that matches depends on how the run was launched, so the
``live_snapshot_signals`` fixture forces them on.
"""

import logging
from datetime import date, timedelta

import pytest
from django.db import connection, transaction
from django.urls import reverse

from instructors.management.commands.import_legacy_instruction import (
    Command as ImportLegacyInstruction,
)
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
def admin_member(db):
    return Member.objects.create(
        username="snapshot-admin",
        first_name="Ada",
        last_name="Admin",
        is_staff=True,
        is_superuser=True,
    )


@pytest.fixture
def instructor(db):
    return Member.objects.create(
        username="snapshot-instructor",
        first_name="Ivy",
        last_name="Instructor",
        legacy_username="ivy",
    )


@pytest.fixture
def student(db):
    return Member.objects.create(
        username="snapshot-student",
        first_name="Sam",
        last_name="Student",
        legacy_username="sam",
    )


@pytest.fixture
def other_student(db):
    return Member.objects.create(
        username="snapshot-other-student", first_name="Olly", last_name="Other"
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


@pytest.fixture
def report(student, instructor, lessons):
    """A flight report with both lessons at standard and a current snapshot."""
    report = InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=date.today()
    )
    LessonScore.objects.create(report=report, lesson=lessons[0], score="3")
    LessonScore.objects.create(report=report, lesson=lessons[1], score="4")
    update_student_progress_snapshot(student)
    return report


@pytest.fixture
def session(student, instructor, lessons):
    """A ground session with both lessons at standard and a current snapshot."""
    session = GroundInstruction.objects.create(
        student=student, instructor=instructor, date=date.today()
    )
    GroundLessonScore.objects.create(session=session, lesson=lessons[0], score="3")
    GroundLessonScore.objects.create(session=session, lesson=lessons[1], score="4")
    update_student_progress_snapshot(student)
    return session


@pytest.fixture
def recomputes(monkeypatch):
    """Record each deferred recompute: the student and whether a transaction is open."""
    seen = []

    def recording(student):
        seen.append((student.pk, connection.in_atomic_block))
        return update_student_progress_snapshot(student)

    monkeypatch.setattr(
        "instructors.signals.update_student_progress_snapshot", recording
    )
    return seen


def _snapshot(student):
    snapshot = StudentProgressSnapshot.objects.get(student=student)
    return snapshot.sessions, snapshot.solo_progress, snapshot.checkride_progress


def _inline_data(parent_field, parent, rows, initial, extra=()):
    """POST data for a score inline: ``rows`` are (score row, score, delete)."""
    data = {
        "lesson_scores-TOTAL_FORMS": str(len(rows) + len(extra)),
        "lesson_scores-INITIAL_FORMS": str(initial),
        "lesson_scores-MIN_NUM_FORMS": "0",
        "lesson_scores-MAX_NUM_FORMS": "1000",
    }
    for index, (row, score, delete) in enumerate(rows):
        prefix = f"lesson_scores-{index}"
        data[f"{prefix}-id"] = str(row.pk)
        data[f"{prefix}-{parent_field}"] = str(parent.pk)
        data[f"{prefix}-lesson"] = str(row.lesson_id)
        data[f"{prefix}-score"] = score
        if delete:
            data[f"{prefix}-DELETE"] = "on"
    for offset, (lesson, score) in enumerate(extra):
        prefix = f"lesson_scores-{len(rows) + offset}"
        data[f"{prefix}-id"] = ""
        data[f"{prefix}-{parent_field}"] = str(parent.pk)
        data[f"{prefix}-lesson"] = str(lesson.pk)
        data[f"{prefix}-score"] = score
    return data


def _report_admin_data(report, rows, student=None, extra=()):
    return {
        "student": str((student or report.student).pk),
        "instructor": str(report.instructor_id),
        "report_date": report.report_date.isoformat(),
        "report_text": "<p>Edited in admin.</p>",
        **_inline_data("report", report, rows, len(rows), extra),
    }


def _session_admin_data(session, rows, extra=()):
    return {
        "student": str(session.student_id),
        "instructor": str(session.instructor_id),
        "date": session.date.isoformat(),
        "location": "",
        "duration": "",
        "notes": "",
        **_inline_data("session", session, rows, len(rows), extra),
    }


def _scores(parent):
    return list(parent.lesson_scores.order_by("lesson__sort_key"))


# --- Django admin: inline score edits -------------------------------------


@pytest.mark.django_db
def test_report_admin_inline_score_edit_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    first, second = _scores(report)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            _report_admin_data(report, [(first, "2", False), (second, "3", False)]),
        )

    assert response.status_code == 302
    assert [s.score for s in _scores(report)] == ["2", "3"]
    # Only the second lesson is still at solo standard, and nothing is at
    # rating standard any more.
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_report_admin_inline_score_delete_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    first, second = _scores(report)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            _report_admin_data(report, [(first, "3", False), (second, "4", True)]),
        )

    assert response.status_code == 302
    assert [s.score for s in _scores(report)] == ["3"]
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_report_admin_inline_score_add_is_in_the_snapshot(
    client,
    admin_member,
    student,
    instructor,
    lessons,
    django_capture_on_commit_callbacks,
):
    client.force_login(admin_member)
    report = InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=date.today()
    )
    update_student_progress_snapshot(student)
    assert _snapshot(student) == (1, 0.0, 0.0)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            _report_admin_data(report, [], extra=[(lessons[1], "4")]),
        )

    assert response.status_code == 302
    assert _snapshot(student) == (1, 0.5, 1.0)


@pytest.mark.django_db
def test_report_admin_add_page_with_scores_is_in_the_snapshot(
    client,
    admin_member,
    student,
    instructor,
    lessons,
    django_capture_on_commit_callbacks,
):
    client.force_login(admin_member)
    data = {
        "student": str(student.pk),
        "instructor": str(instructor.pk),
        "report_date": date.today().isoformat(),
        "report_text": "",
        "lesson_scores-TOTAL_FORMS": "2",
        "lesson_scores-INITIAL_FORMS": "0",
        "lesson_scores-MIN_NUM_FORMS": "0",
        "lesson_scores-MAX_NUM_FORMS": "1000",
        "lesson_scores-0-lesson": str(lessons[0].pk),
        "lesson_scores-0-score": "3",
        "lesson_scores-1-lesson": str(lessons[1].pk),
        "lesson_scores-1-score": "4",
    }

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(reverse("admin:instructors_instructionreport_add"), data)

    assert response.status_code == 302
    assert _snapshot(student) == (1, 1.0, 1.0)


@pytest.mark.django_db
def test_ground_admin_inline_score_edit_is_in_the_snapshot(
    client, admin_member, student, session, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    first, second = _scores(session)
    url = reverse("admin:instructors_groundinstruction_change", args=[session.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            _session_admin_data(session, [(first, "2", False), (second, "3", False)]),
        )

    assert response.status_code == 302
    assert [s.score for s in _scores(session)] == ["2", "3"]
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_ground_admin_inline_score_add_is_in_the_snapshot(
    client,
    admin_member,
    student,
    instructor,
    lessons,
    django_capture_on_commit_callbacks,
):
    client.force_login(admin_member)
    session = GroundInstruction.objects.create(
        student=student, instructor=instructor, date=date.today()
    )
    update_student_progress_snapshot(student)
    url = reverse("admin:instructors_groundinstruction_change", args=[session.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url, _session_admin_data(session, [], extra=[(lessons[0], "3")])
        )

    assert response.status_code == 302
    assert _snapshot(student) == (1, 0.5, 0.0)


# --- Django admin: the standalone LessonScore page -------------------------


@pytest.mark.django_db
def test_lesson_score_admin_edit_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    score = _scores(report)[1]
    url = reverse("admin:instructors_lessonscore_change", args=[score.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            {"report": str(report.pk), "lesson": str(score.lesson_id), "score": "2"},
        )

    assert response.status_code == 302
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_lesson_score_admin_delete_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    score = _scores(report)[1]
    url = reverse("admin:instructors_lessonscore_delete", args=[score.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_lesson_score_moved_to_another_report_refreshes_both_students(
    client,
    admin_member,
    student,
    other_student,
    instructor,
    report,
    django_capture_on_commit_callbacks,
):
    client.force_login(admin_member)
    other_report = InstructionReport.objects.create(
        student=other_student, instructor=instructor, report_date=date.today()
    )
    update_student_progress_snapshot(other_student)
    score = _scores(report)[1]
    url = reverse("admin:instructors_lessonscore_change", args=[score.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            {
                "report": str(other_report.pk),
                "lesson": str(score.lesson_id),
                "score": "4",
            },
        )

    assert response.status_code == 302
    assert _snapshot(student) == (1, 0.5, 0.0)
    assert _snapshot(other_student) == (1, 0.5, 1.0)


# --- A record whose student changes ----------------------------------------


@pytest.mark.django_db
def test_report_moved_to_another_student_refreshes_both_students(
    client,
    admin_member,
    student,
    other_student,
    report,
    django_capture_on_commit_callbacks,
):
    client.force_login(admin_member)
    first, second = _scores(report)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            _report_admin_data(
                report,
                [(first, "3", False), (second, "4", False)],
                student=other_student,
            ),
        )

    assert response.status_code == 302
    assert _snapshot(student) == (0, 0.0, 0.0)
    assert _snapshot(other_student) == (1, 1.0, 1.0)


@pytest.mark.django_db
def test_ground_session_moved_to_another_student_refreshes_both_students(
    student, other_student, session, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        session.student = other_student
        session.save()

    assert _snapshot(student) == (0, 0.0, 0.0)
    assert _snapshot(other_student) == (1, 1.0, 1.0)


# --- Deletion ---------------------------------------------------------------


@pytest.mark.django_db
def test_deleting_a_report_in_admin_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    url = reverse("admin:instructors_instructionreport_delete", args=[report.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert not InstructionReport.objects.filter(pk=report.pk).exists()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_deleting_a_ground_session_in_admin_is_in_the_snapshot(
    client, admin_member, student, session, django_capture_on_commit_callbacks
):
    client.force_login(admin_member)
    url = reverse("admin:instructors_groundinstruction_delete", args=[session.pk])

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert not GroundInstruction.objects.filter(pk=session.pk).exists()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_admin_delete_selected_reports_is_in_the_snapshot(
    client, admin_member, student, report, django_capture_on_commit_callbacks
):
    """The changelist action deletes through a queryset; signals still fire."""
    client.force_login(admin_member)
    url = reverse("admin:instructors_instructionreport_changelist")

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            url,
            {
                "action": "delete_selected",
                "_selected_action": [str(report.pk)],
                "post": "yes",
            },
        )

    assert response.status_code == 302
    assert not InstructionReport.objects.filter(pk=report.pk).exists()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_instance_delete_of_a_report_is_in_the_snapshot(
    student, report, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        report.delete()

    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_instance_delete_of_a_ground_session_is_in_the_snapshot(
    student, session, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        session.delete()

    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_queryset_delete_of_sessions_and_scores_is_in_the_snapshot(
    student, instructor, lessons, report, django_capture_on_commit_callbacks
):
    session = GroundInstruction.objects.create(
        student=student, instructor=instructor, date=date.today()
    )
    GroundLessonScore.objects.create(session=session, lesson=lessons[1], score="4")
    update_student_progress_snapshot(student)
    assert _snapshot(student) == (2, 1.0, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        LessonScore.objects.filter(report=report, lesson=lessons[0]).delete()
    assert _snapshot(student) == (2, 0.5, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        GroundInstruction.objects.filter(student=student).delete()
    assert _snapshot(student) == (1, 0.5, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        InstructionReport.objects.filter(student=student).delete()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_deleting_one_of_two_reports_keeps_the_other_in_the_snapshot(
    student, instructor, lessons, report, django_capture_on_commit_callbacks
):
    earlier = InstructionReport.objects.create(
        student=student,
        instructor=instructor,
        report_date=date.today() - timedelta(days=1),
    )
    LessonScore.objects.create(report=earlier, lesson=lessons[0], score="3")

    with django_capture_on_commit_callbacks(execute=True):
        report.delete()

    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db
def test_deleting_the_student_does_not_fail_the_recompute(
    student, report, django_capture_on_commit_callbacks, caplog
):
    """The cascade schedules the student, who is gone when the recompute runs."""
    with caplog.at_level(logging.ERROR, logger="instructors.signals"):
        with django_capture_on_commit_callbacks(execute=True):
            student.delete()

    assert not StudentProgressSnapshot.objects.filter(student_id=report.student_id)
    assert caplog.records == []


# --- When the recompute runs ------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_admin_save_recomputes_once_after_its_transaction_commits(
    client, admin_member, student, report, recomputes
):
    """One admin save touches the report and two scores, and recomputes once.

    The recompute takes the lock on the student's snapshot row. It must not
    do that inside the admin's transaction, which already holds the report
    row: the instruction forms lock the two in the other order.
    """
    client.force_login(admin_member)
    first, second = _scores(report)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    response = client.post(
        url, _report_admin_data(report, [(first, "2", False), (second, "3", False)])
    )

    assert response.status_code == 302
    assert recomputes == [(student.pk, False)]
    assert _snapshot(student) == (1, 0.5, 0.0)


@pytest.mark.django_db(transaction=True)
def test_admin_delete_recomputes_once_after_its_transaction_commits(
    client, admin_member, student, report, recomputes
):
    client.force_login(admin_member)
    url = reverse("admin:instructors_instructionreport_delete", args=[report.pk])

    response = client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert recomputes == [(student.pk, False)]
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db(transaction=True)
def test_write_outside_a_transaction_refreshes_the_snapshot_at_once(
    student, report, lessons, recomputes
):
    """Under autocommit there is nothing to wait for."""
    LessonScore.objects.filter(report=report, lesson=lessons[1]).update(score="1")
    score = LessonScore.objects.get(report=report, lesson=lessons[0])

    score.score = "1"
    score.save()

    assert recomputes == [(student.pk, False)]
    assert _snapshot(student) == (1, 0.0, 0.0)


@pytest.mark.django_db
def test_rolled_back_write_does_not_recompute(
    student, report, recomputes, django_capture_on_commit_callbacks
):
    class _Abort(Exception):
        pass

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(_Abort):
            with transaction.atomic():
                report.delete()
                raise _Abort

    assert callbacks == []
    assert recomputes == []
    assert _snapshot(student) == (1, 1.0, 1.0)


@pytest.mark.django_db
def test_write_after_a_rolled_back_savepoint_still_recomputes(
    student, report, lessons, recomputes, django_capture_on_commit_callbacks
):
    """A callback dropped with its savepoint must not stop a later one."""

    class _Abort(Exception):
        pass

    first, second = _scores(report)
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            with pytest.raises(_Abort):
                with transaction.atomic():
                    first.score = "1"
                    first.save()
                    raise _Abort
            second.score = "3"
            second.save()

    assert [pk for pk, _in_transaction in recomputes] == [student.pk]
    assert _snapshot(student) == (1, 1.0, 0.0)


@pytest.mark.django_db(transaction=True)
def test_failed_recompute_is_logged_and_keeps_the_save(
    client, admin_member, student, report, monkeypatch, caplog
):
    """The save has committed by then, so the failure cannot undo it."""

    def fail(student):
        raise RuntimeError("snapshot table unavailable")

    monkeypatch.setattr("instructors.signals.update_student_progress_snapshot", fail)
    client.force_login(admin_member)
    first, second = _scores(report)
    url = reverse("admin:instructors_instructionreport_change", args=[report.pk])

    with caplog.at_level(logging.ERROR, logger="instructors.signals"):
        response = client.post(
            url,
            _report_admin_data(report, [(first, "2", False), (second, "3", False)]),
        )

    assert response.status_code == 302
    assert [s.score for s in _scores(report)] == ["2", "3"]
    failures = [r for r in caplog.records if r.name == "instructors.signals"]
    assert len(failures) == 1
    assert str(student.pk) in failures[0].getMessage()
    assert failures[0].exc_info is not None
    # Stale, as the recompute failed; the next one corrects it.
    assert _snapshot(student) == (1, 1.0, 1.0)


@pytest.mark.django_db
def test_failure_to_resolve_pending_ids_is_logged_with_the_ids(
    student, report, session, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    """Nothing can be recomputed, so the log has to say what was pending."""

    def fail():
        raise RuntimeError("member table unavailable")

    monkeypatch.setattr("instructors.signals.get_user_model", fail)
    score = _scores(report)[0]
    ground_score = _scores(session)[0]

    with caplog.at_level(logging.ERROR, logger="instructors.signals"):
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                score.score = "1"
                score.save()
                ground_score.score = "1"
                ground_score.save()
                report.report_text = "<p>Changed.</p>"
                report.save()

    failures = [r for r in caplog.records if r.name == "instructors.signals"]
    assert len(failures) == 1
    assert failures[0].exc_info is not None
    student_ids, report_ids, session_ids = failures[0].args
    assert student.pk in student_ids
    assert report.pk in report_ids
    assert session.pk in session_ids
    message = failures[0].getMessage()
    assert str(student.pk) in message
    assert str(report.pk) in message
    assert str(session.pk) in message


@pytest.mark.django_db
def test_failed_recompute_for_one_student_does_not_stop_the_next(
    student,
    other_student,
    instructor,
    lessons,
    report,
    monkeypatch,
    caplog,
    django_capture_on_commit_callbacks,
):
    other_report = InstructionReport.objects.create(
        student=other_student, instructor=instructor, report_date=date.today()
    )
    update_student_progress_snapshot(other_student)
    # Students are recomputed in primary-key order; the first one fails.
    assert student.pk < other_student.pk
    attempted = []

    def fail_for_the_first(member):
        attempted.append(member.pk)
        if member.pk == student.pk:
            raise RuntimeError("snapshot row unavailable")
        return update_student_progress_snapshot(member)

    monkeypatch.setattr(
        "instructors.signals.update_student_progress_snapshot", fail_for_the_first
    )

    with caplog.at_level(logging.ERROR, logger="instructors.signals"):
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                report.delete()
                LessonScore.objects.create(
                    report=other_report, lesson=lessons[1], score="4"
                )

    assert attempted == [student.pk, other_student.pk]
    assert _snapshot(other_student) == (1, 0.5, 1.0)
    # Not refreshed: still counts the deleted report.
    assert _snapshot(student) == (1, 1.0, 1.0)
    failures = [r for r in caplog.records if r.name == "instructors.signals"]
    assert len(failures) == 1
    assert failures[0].args == (student.pk,)
    assert failures[0].exc_info is not None


@pytest.mark.django_db
def test_deleting_instances_loaded_with_deferred_fields_is_in_the_snapshot(
    student, instructor, lessons, report, django_capture_on_commit_callbacks
):
    """The owner id is not loaded, and the row is gone after the delete."""
    session = GroundInstruction.objects.create(
        student=student, instructor=instructor, date=date.today()
    )
    GroundLessonScore.objects.create(session=session, lesson=lessons[1], score="4")
    update_student_progress_snapshot(student)
    assert _snapshot(student) == (2, 1.0, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        LessonScore.objects.only("id").get(report=report, lesson=lessons[0]).delete()
    assert _snapshot(student) == (2, 0.5, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        GroundLessonScore.objects.only("id").get(session=session).delete()
    assert _snapshot(student) == (2, 0.5, 1.0)

    with django_capture_on_commit_callbacks(execute=True):
        InstructionReport.objects.only("id").get(pk=report.pk).delete()
    assert _snapshot(student) == (1, 0.0, 0.0)

    with django_capture_on_commit_callbacks(execute=True):
        GroundInstruction.objects.only("id").get(pk=session.pk).delete()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_queryset_delete_with_deferred_fields_is_in_the_snapshot(
    student, report, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        InstructionReport.objects.filter(pk=report.pk).only("id").delete()

    assert not InstructionReport.objects.filter(pk=report.pk).exists()
    assert _snapshot(student) == (0, 0.0, 0.0)


@pytest.mark.django_db
def test_delete_receiver_without_the_owner_id_warns_and_does_not_raise(
    report, recomputes, caplog, django_capture_on_commit_callbacks
):
    """What is left if the id could not be loaded before the delete."""
    from instructors import signals

    bare = InstructionReport.objects.only("id").get(pk=report.pk)

    with caplog.at_level(logging.WARNING, logger="instructors.signals"):
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            signals.training_record_deleted(
                sender=InstructionReport, instance=bare, using="default"
            )

    assert callbacks == []
    assert recomputes == []
    warnings = [r for r in caplog.records if r.name == "instructors.signals"]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert str(report.pk) in warnings[0].getMessage()


@pytest.mark.django_db
def test_snapshot_receivers_do_nothing_when_signals_are_not_safe(
    student, report, recomputes, monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr("instructors.signals.is_safe_to_run_signals", lambda: False)

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        report.delete()

    assert callbacks == []
    assert recomputes == []


# --- The instruction form still works with the deferred recompute -----------


@pytest.mark.django_db(transaction=True)
def test_flight_report_form_leaves_the_snapshot_current(
    client, student, lessons, recomputes
):
    instructor = Member.objects.create(
        username="snapshot-form-instructor",
        first_name="Fay",
        last_name="Form",
        is_superuser=True,
    )
    client.force_login(instructor)
    url = reverse(
        "instructors:fill_instruction_report",
        args=[student.pk, date.today().isoformat()],
    )
    data = {
        "report_text": "<p>Good progress.</p>",
        "form-TOTAL_FORMS": "2",
        "form-INITIAL_FORMS": "0",
        "form-MIN_NUM_FORMS": "0",
        "form-MAX_NUM_FORMS": "1000",
        "form-0-lesson": str(lessons[0].pk),
        "form-0-score": "3",
        "form-1-lesson": str(lessons[1].pk),
        "form-1-score": "4",
    }

    response = client.post(url, data)

    assert response.status_code == 302
    # The view refreshes inside its transaction (not recorded here: it calls
    # the function through its own import); the receivers add one recompute
    # after the commit.
    assert recomputes == [(student.pk, False)]
    assert _snapshot(student) == (1, 1.0, 1.0)


# --- The legacy import -------------------------------------------------------


class _LegacyCursor:
    """Stands in for the psycopg2 cursor: hands back the rows it was given."""

    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return None


@pytest.mark.django_db(transaction=True)
def test_legacy_import_leaves_the_snapshot_current(
    student, instructor, lessons, recomputes
):
    """Each report is imported in one transaction, and refreshed once after it."""
    today = date.today()
    yesterday = today - timedelta(days=1)
    rows = [
        # handle, lesson code, score, instructor, date, narrative, lastupdated
        ("sam", "S1", "3", "ivy", yesterday, None, None),
        ("sam", "S2", "3", "ivy", yesterday, "First flight.", 1700000000),
        ("sam", "S2", "4", "ivy", today, "Second flight.", 1700086400),
    ]
    command = ImportLegacyInstruction()

    command.import_flight_instruction_reports(_LegacyCursor(rows))

    assert InstructionReport.objects.filter(student=student).count() == 2
    assert _snapshot(student) == (2, 1.0, 1.0)
    assert recomputes == [(student.pk, False), (student.pk, False)]


@pytest.mark.django_db(transaction=True)
def test_legacy_ground_import_leaves_the_snapshot_current(student, instructor):
    command = ImportLegacyInstruction()

    command.import_ground_instruction(
        _LegacyCursor(
            [("sam", "ivy", date.today(), timedelta(minutes=30), "Hangar", 1)]
        )
    )

    assert GroundInstruction.objects.filter(student=student).count() == 1
    assert _snapshot(student) == (1, 0.0, 0.0)
