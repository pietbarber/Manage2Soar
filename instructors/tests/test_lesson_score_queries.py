from datetime import date
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from instructors.models import (
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    TrainingLesson,
)
from instructors.utils import get_student_lesson_max_scores
from instructors.views import fill_instruction_report, log_ground_instruction
from members.models import Member


@pytest.fixture
def score_history(db):
    instructor = Member.objects.create(username="score-instructor", is_superuser=True)
    student = Member.objects.create(username="score-student")
    other = Member.objects.create(username="other-student")
    lessons = [
        TrainingLesson.objects.create(code=f"Q{i}", title=f"Lesson {i}")
        for i in range(12)
    ]
    report = InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=date.today()
    )
    other_report = InstructionReport.objects.create(
        student=other, instructor=instructor, report_date=date.today()
    )
    ground = GroundInstruction.objects.create(
        student=student, instructor=instructor, date=date.today()
    )
    LessonScore.objects.bulk_create(
        [
            LessonScore(report=report, lesson=lessons[0], score="2"),
            LessonScore(report=report, lesson=lessons[1], score="!"),
            LessonScore(report=report, lesson=lessons[2], score="4"),
            LessonScore(report=other_report, lesson=lessons[0], score="4"),
            LessonScore(report=other_report, lesson=lessons[3], score="4"),
        ]
    )
    GroundLessonScore.objects.bulk_create(
        [
            GroundLessonScore(session=ground, lesson=lessons[0], score="3"),
            GroundLessonScore(session=ground, lesson=lessons[1], score="!"),
            GroundLessonScore(session=ground, lesson=lessons[2], score="1"),
        ]
    )
    return instructor, student, lessons


@pytest.mark.django_db
def test_lesson_maxima_batch_both_histories_and_isolate_student(
    score_history, django_assert_num_queries
):
    _, student, lessons = score_history
    with django_assert_num_queries(2):
        maxima = get_student_lesson_max_scores(student)
    assert maxima == {lessons[0].pk: "3", lessons[2].pk: "4"}


@pytest.mark.django_db
@pytest.mark.parametrize("ground", [False, True])
def test_instruction_views_batch_scores_and_preserve_initial_values(
    score_history, ground
):
    instructor, student, lessons = score_history
    request = RequestFactory().get("/", {"student_id": student.pk})
    request.user = instructor
    view = log_ground_instruction if ground else fill_instruction_report
    args = () if ground else (student.pk, date.today().isoformat())
    with patch(
        "instructors.views.render",
        side_effect=lambda request, template, context: context,
    ):
        with CaptureQueriesContext(connection) as queries:
            # ``__wrapped__`` is the undecorated view; plain attribute access
            # is unknown to pyright because the decorator stack is dynamic.
            context = getattr(view, "__wrapped__")(request, *args)
    flight_reads = [q for q in queries if 'FROM "instructors_lessonscore"' in q["sql"]]
    ground_reads = [
        q for q in queries if 'FROM "instructors_groundlessonscore"' in q["sql"]
    ]
    assert len(flight_reads) == (1 if ground else 2)
    assert len(ground_reads) == 1
    rows = {
        lesson.pk: (form, maximum) for form, lesson, maximum in context["form_rows"]
    }
    assert rows[lessons[0].pk][1] == "3"
    assert rows[lessons[1].pk][1] == ""
    assert rows[lessons[2].pk][1] == "4"
    assert rows[lessons[3].pk][1] == ""
    if not ground:
        assert rows[lessons[0].pk][0].initial["score"] == "2"
        assert rows[lessons[1].pk][0].initial["score"] == "!"
        assert rows[lessons[3].pk][0].initial["score"] == ""
