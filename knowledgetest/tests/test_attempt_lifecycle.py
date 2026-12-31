"""Regression tests for the written-test attempt lifecycle and historical
integrity (issue #1193, PR 1).

Covers, each mapped to a review item:

* 0011 data-migration backfill (scores/passed/dates preserved, snapshot NULL)
* start/submit lifecycle (GET never mutates, idempotent start, retake)
* attempt binding (wrong student/template/id/already-completed rejected)
* DB-level uniqueness for in-progress attempts
* snapshot-based grading (content, count, threshold) and validation against
  populated snapshot options
* student payload disclosure (no correct_answer / explanation)
* historical rendering (unanswered questions, legacy banner)
* history/instructor stats exclude in-progress attempts
* deletion behavior (assignment delete blocked, template PROTECT)
* media snapshot integrity + entropy-unique replacement filenames
* Question.last_updated is a DateTimeField; QuestionAdmin stamps timezone.now()
"""

import html
import json
import re
import shutil
import tempfile
import types
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib import admin as django_admin
from django.contrib.auth.models import Permission
from django.core import mail as django_mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from instructors.models import (
    ClubQualificationType,
    InstructionReport,
    LessonScore,
    MemberQualification,
    TrainingLesson,
)
from knowledgetest.admin import QuestionAdmin
from knowledgetest.models import (
    Question,
    QuestionCategory,
    WrittenTestAnswer,
    WrittenTestAssignment,
    WrittenTestAttempt,
    WrittenTestTemplate,
)
from knowledgetest.views import WrittenTestSubmitView
from utils.upload_entropy import upload_written_test_media

try:
    from django.contrib.auth import get_user_model
except ImportError:  # pragma: no cover
    from django.contrib.auth.models import User as get_user_model  # type: ignore

User = get_user_model()


# ---------------------------------------------------------------------------
# 0011 data migration: pre-existing attempts become 'completed', data intact.
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_backfill_marks_preexisting_attempts_completed_and_preserves_data():
    """Rows that exist when 0010 adds the lifecycle columns are backfilled to
    'completed' by 0011, preserving score, pass/fail, date_taken; snapshot
    stays NULL (they were graded under the old flow)."""
    executor = MigrationExecutor(connection)
    leaf_targets = executor.loader.graph.leaf_nodes()
    schema_target = ("knowledgetest", "0010_attempt_lifecycle_schema")
    backfill_target = (
        "knowledgetest",
        "0011_backfill_completed_status_and_add_constraint",
    )

    try:
        MigrationExecutor(connection).migrate([schema_target])

        student = User.objects.create_user(
            username="legacy-student",
            password="x",
            membership_status="Student Member",
        )
        template = WrittenTestTemplate.objects.create(
            name="Legacy Test", pass_percentage=70
        )
        when = timezone.now() - timedelta(days=10)
        attempt = WrittenTestAttempt.objects.create(
            template=template,
            student=student,
            score_percentage=85.0,
            passed=True,
        )
        # date_taken is auto_now_add: create() ignores an explicit value, so
        # backdate the stored row via queryset.update (which bypasses it).
        WrittenTestAttempt.objects.filter(pk=attempt.pk).update(date_taken=when)

        # At the 0010 schema state the new column defaults every row (old and
        # new alike) to in_progress; 0011 must flip it back.
        attempt.refresh_from_db()
        assert attempt.status == WrittenTestAttempt.STATUS_IN_PROGRESS

        MigrationExecutor(connection).migrate([backfill_target])

        attempt.refresh_from_db()
        assert attempt.status == WrittenTestAttempt.STATUS_COMPLETED
        assert float(attempt.score_percentage) == 85.0
        assert attempt.passed is True
        assert attempt.date_taken == when
        assert attempt.question_snapshot is None
    finally:
        MigrationExecutor(connection).migrate(leaf_targets)


# ---------------------------------------------------------------------------
# Shared fixtures for the view-level lifecycle tests.
# ---------------------------------------------------------------------------


class AttemptLifecycleTestCase(TestCase):
    """An assigned student, two questions, and a 50%-threshold template."""

    def setUp(self):
        self.student = User.objects.create_user(
            username="student", password="pass", membership_status="Student Member"
        )

        self.cat = QuestionCategory.objects.create(code="PRE", description="Pre-solo")
        self.q1 = Question.objects.create(
            qnum=1,
            category=self.cat,
            question_text="Q1?",
            option_a="A1",
            option_b="B1",
            option_c="C1",
            option_d="D1",
            correct_answer="A",
            explanation="Because A.",
        )
        self.q2 = Question.objects.create(
            qnum=2,
            category=self.cat,
            question_text="Q2?",
            option_a="A2",
            option_b="B2",
            option_c="C2",
            option_d="D2",
            correct_answer="B",
            explanation="Because B.",
        )

        self.tmpl = WrittenTestTemplate.objects.create(
            name="Pre-solo Test", pass_percentage=50
        )
        self.tmpl.questions.add(self.q1, through_defaults={"order": 1})
        self.tmpl.questions.add(self.q2, through_defaults={"order": 2})

        self.assignment = WrittenTestAssignment.objects.create(
            template=self.tmpl, student=self.student, instructor=None, completed=False
        )

        self.client.login(username="student", password="pass")

    def begin_attempt(self):
        """Start a test the way the UI does: POST quiz-start, then return the
        created in-progress attempt (with its snapshot)."""
        resp = self.client.post(
            reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertEqual(resp.status_code, 302)
        return WrittenTestAttempt.objects.get(
            template=self.tmpl,
            student=self.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        )

    def submit(self, attempt, answers, tmpl=None):
        tmpl = tmpl if tmpl is not None else self.tmpl
        payload = {"answers": json.dumps(answers), "attempt_pk": attempt.pk}
        return self.client.post(
            reverse("knowledgetest:quiz-submit", args=[tmpl.pk]), payload
        )

    def result_url(self, attempt):
        return reverse("knowledgetest:quiz-result", args=[attempt.pk])

    def messages_after_follow(self, redirect_resp):
        """Return the rendered message strings for a 302 response.

        assertRedirects would follow the redirect and consume the messages
        framework storage, so check the status/location manually and follow
        exactly once.
        """
        self.assertEqual(redirect_resp.status_code, 302)
        follow = self.client.get(redirect_resp.url)
        return [str(m) for m in follow.context["messages"]]


class AttemptLifecycleTests(AttemptLifecycleTestCase):
    """Start/submit lifecycle and attempt binding."""

    def test_get_start_never_creates_an_attempt(self):
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["mode"], "start")
        self.assertFalse(WrittenTestAttempt.objects.filter(template=self.tmpl).exists())

    def test_post_start_creates_in_progress_attempt_with_snapshot(self):
        attempt = self.begin_attempt()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertIsNone(attempt.score_percentage)
        snapshot = attempt.question_snapshot
        self.assertEqual(snapshot["template_name"], self.tmpl.name)
        self.assertEqual(snapshot["pass_percentage"], 50.0)
        self.assertIsInstance(snapshot["created_at"], str)
        self.assertEqual([q["qnum"] for q in snapshot["questions"]], [1, 2])
        self.assertEqual([q["order"] for q in snapshot["questions"]], [1, 2])

    def test_snapshot_captures_category_metadata(self):
        attempt = self.begin_attempt()
        snap_q = attempt.question_snapshot["questions"][0]
        self.assertEqual(snap_q["category_code"], "PRE")
        self.assertEqual(snap_q["category_description"], "Pre-solo")
        self.assertEqual(snap_q["correct_answer"], "A")
        self.assertEqual(snap_q["explanation"], "Because A.")
        self.assertIsNone(snap_q["media_path"])

    def test_repeated_start_reuses_the_in_progress_attempt(self):
        """Refresh / second tab: start is idempotent while in progress."""
        self.begin_attempt()
        again_resp = self.client.post(
            reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertEqual(again_resp.status_code, 302)
        self.assertEqual(
            WrittenTestAttempt.objects.filter(template=self.tmpl).count(), 1
        )
        # GET now renders quiz mode for the existing attempt, still no new row
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["mode"], "quiz")
        self.assertEqual(
            WrittenTestAttempt.objects.filter(template=self.tmpl).count(), 1
        )

    def test_second_in_progress_attempt_violates_db_constraint(self):
        self.begin_attempt()
        with self.assertRaises(IntegrityError), transaction.atomic():
            WrittenTestAttempt.objects.create(
                template=self.tmpl,
                student=self.student,
                status=WrittenTestAttempt.STATUS_IN_PROGRESS,
            )

    def test_duplicate_submission_is_rejected_after_completion(self):
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "A", "2": "B"})
        self.assertRedirects(resp, self.result_url(attempt))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_COMPLETED)
        self.assertAlmostEqual(float(attempt.score_percentage), 100.0)

        resp = self.submit(attempt, {"1": "C", "2": "D"})
        self.assertRedirects(resp, self.result_url(attempt))
        attempt.refresh_from_db()
        self.assertAlmostEqual(float(attempt.score_percentage), 100.0)
        self.assertEqual(WrittenTestAnswer.objects.filter(attempt=attempt).count(), 2)

    def test_retake_after_completion_creates_second_attempt(self):
        attempt = self.begin_attempt()
        self.submit(attempt, {"1": "A", "2": "B"})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_COMPLETED)

        retake = self.begin_attempt()
        self.assertNotEqual(retake.pk, attempt.pk)
        self.assertEqual(retake.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertEqual(
            WrittenTestAttempt.objects.filter(template=self.tmpl).count(), 2
        )

    def test_result_url_is_404_while_in_progress(self):
        attempt = self.begin_attempt()
        resp = self.client.get(self.result_url(attempt))
        self.assertEqual(resp.status_code, 404)
        self.submit(attempt, {"1": "A", "2": "B"})
        resp = self.client.get(self.result_url(attempt))
        self.assertEqual(resp.status_code, 200)

    def test_submit_without_attempt_pk_warns_and_never_grades_live_content(self):
        """Pre-deployment straddle: no matching attempt → friendly restart,
        silent live grading is impossible."""
        resp = self.client.post(
            reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk]),
            {"answers": json.dumps({"1": "A", "2": "B"})},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertFalse(WrittenTestAttempt.objects.exists())
        self.assertFalse(WrittenTestAnswer.objects.exists())

        messages = self.messages_after_follow(resp)
        self.assertTrue(any("start the test again" in m for m in messages), messages)

    def test_submit_with_nonexistent_attempt_pk_warns_and_redirects(self):
        resp = self.client.post(
            reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk]),
            {"answers": json.dumps({"1": "A"}), "attempt_pk": 99999},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertFalse(WrittenTestAttempt.objects.exists())

    def test_submit_another_students_attempt_is_rejected_like_nonexistent(self):
        """Ownership mismatch must be indistinguishable from a nonexistent id
        (no 403-vs-302 oracle for enumerating attempt ids)."""
        attempt = self.begin_attempt()

        other = User.objects.create_user(
            username="other", password="pass", membership_status="Student Member"
        )
        WrittenTestAssignment.objects.create(
            template=self.tmpl, student=other, instructor=None, completed=False
        )
        self.client.login(username="other", password="pass")
        resp = self.submit(attempt, {"1": "A", "2": "B"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )

        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertFalse(WrittenTestAnswer.objects.exists())

    def test_submit_attempt_from_wrong_template_is_rejected_like_nonexistent(self):
        attempt = self.begin_attempt()

        other_tmpl = WrittenTestTemplate.objects.create(
            name="Other Test", pass_percentage=50
        )
        other_tmpl.questions.add(self.q1, through_defaults={"order": 1})
        WrittenTestAssignment.objects.create(
            template=other_tmpl, student=self.student, instructor=None, completed=False
        )

        resp = self.submit(attempt, {"1": "A"}, tmpl=other_tmpl)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[other_tmpl.pk])
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)


class SnapshotGradingTests(AttemptLifecycleTestCase):
    """Grading uses the snapshot's content, count and threshold."""

    def test_grading_uses_snapshot_correct_answer_not_live_bank(self):
        attempt = self.begin_attempt()
        # The bank changes mid-test: q1's correct answer flips A → C.
        self.q1.correct_answer = "C"
        self.q1.save(update_fields=["correct_answer"])

        resp = self.submit(attempt, {"1": "C", "2": "B"})
        self.assertEqual(resp.status_code, 302)
        attempt.refresh_from_db()
        # Snapshot still says A: "C" is wrong even though it is the live answer.
        self.assertAlmostEqual(float(attempt.score_percentage), 50.0)
        a1 = WrittenTestAnswer.objects.get(attempt=attempt, question=self.q1)
        self.assertFalse(a1.is_correct)

    def test_score_uses_snapshot_count_and_threshold(self):
        attempt = self.begin_attempt()
        # Template changes mid-test: a third question is added and the pass
        # mark rises to 100%.
        q3 = Question.objects.create(
            qnum=3,
            category=self.cat,
            question_text="Q3?",
            option_a="A3",
            option_b="B3",
            option_c="C3",
            option_d="D3",
            correct_answer="A",
        )
        self.tmpl.questions.add(q3, through_defaults={"order": 3})
        self.tmpl.pass_percentage = 100
        self.tmpl.save(update_fields=["pass_percentage"])

        resp = self.submit(attempt, {"1": "A", "2": "B"})
        self.assertEqual(resp.status_code, 302)
        attempt.refresh_from_db()
        # Snapshot: 2 questions, both correct → 100% (live grading would be
        # 2/3 = 66.7% against the raised 100% threshold → fail).
        self.assertAlmostEqual(float(attempt.score_percentage), 100.0)
        self.assertTrue(attempt.passed)

    def test_qnum_outside_snapshot_is_rejected(self):
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "A", "999": "A"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Question 999 is not part of this test.")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertFalse(WrittenTestAnswer.objects.exists())

    def test_choice_not_populated_in_snapshot_is_rejected(self):
        attempt = self.begin_attempt()
        # Snapshot option_d is empty (Question options cannot be blank via the
        # ORM, so tamper with the stored snapshot directly).
        snapshot = attempt.question_snapshot
        snapshot["questions"][0]["option_d"] = ""
        attempt.question_snapshot = snapshot
        attempt.save(update_fields=["question_snapshot"])

        resp = self.submit(attempt, {"1": "D"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Question 1: choice D is not a valid option.")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertFalse(WrittenTestAnswer.objects.exists())

    def test_invalid_payload_re_render_preserves_answers_and_uses_snapshot(self):
        attempt = self.begin_attempt()
        self.q1.question_text = "EDITED MID-TEST"
        self.q1.save(update_fields=["question_text"])

        resp = self.submit(attempt, {"1": "ZZ"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Invalid answer payload")
        # The re-render comes from the same snapshot and keeps the typed
        # answers (raw values, before form validation).
        self.assertEqual(resp.context["answers"], {"1": "ZZ"})
        self.assertEqual(resp.context["questions"][0]["question_text"], "Q1?")
        self.assertNotContains(resp, "EDITED MID-TEST")

    def test_invalid_rerender_drops_answer_keys_outside_snapshot(self):
        # quiz.js seeds its React state from the echoed answers payload and
        # re-serializes every key on each submit. A key for a question not in
        # this test has no rendered control that could clear it, so echoing it
        # back would fail validation forever. Only snapshot keys may be echoed.
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "A", "999": "A"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["answers"], {"1": "A"})

    def test_non_dict_json_payload_is_a_form_error_not_a_crash(self):
        # Valid JSON, but not an object (an array here): clean_answers must
        # reject it with a form error. Iterating it as a dict would raise an
        # unhandled AttributeError (500) instead.
        attempt = self.begin_attempt()
        resp = self.client.post(
            reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk]),
            {"answers": "[1, 2]", "attempt_pk": str(attempt.pk)},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Invalid answer payload")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertFalse(WrittenTestAnswer.objects.exists())


class PayloadDisclosureTests(AttemptLifecycleTestCase):
    """The student-facing payload never carries correct_answer/explanation."""

    def test_start_mode_payload_has_no_answers_or_explanations(self):
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        for payload in resp.context["questions"]:
            self.assertNotIn("correct_answer", payload)
            self.assertNotIn("explanation", payload)
        self.assertNotContains(resp, "correct_answer")
        self.assertNotContains(resp, "Because A.")

    def test_quiz_mode_payload_has_no_answers_or_explanations(self):
        self.begin_attempt()
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["mode"], "quiz")
        for payload in resp.context["questions"]:
            self.assertNotIn("correct_answer", payload)
            self.assertNotIn("explanation", payload)
        self.assertNotContains(resp, "correct_answer")

    def test_invalid_re_render_payload_has_no_answers_or_explanations(self):
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "ZZ"})
        self.assertEqual(resp.status_code, 200)
        for payload in resp.context["questions"]:
            self.assertNotIn("correct_answer", payload)
            self.assertNotIn("explanation", payload)
        self.assertNotContains(resp, "correct_answer")


class HistoricalRenderingTests(AttemptLifecycleTestCase):
    """Result page renders every snapshot question; legacy attempts banner."""

    def test_unanswered_questions_still_rendered(self):
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "A"})
        self.assertEqual(resp.status_code, 302)

        resp = self.client.get(self.result_url(attempt))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Not answered")
        self.assertContains(resp, "Q2?")

    def test_legacy_attempt_without_snapshot_renders_live_content_with_banner(self):
        attempt = WrittenTestAttempt.objects.create(
            template=self.tmpl,
            student=self.student,
            score_percentage=50.0,
            passed=True,
            status=WrittenTestAttempt.STATUS_COMPLETED,
            question_snapshot=None,
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=self.q1, selected_answer="A", is_correct=True
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=self.q2, selected_answer="C", is_correct=False
        )

        resp = self.client.get(self.result_url(attempt))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "may have changed")
        self.assertContains(resp, "Q1?")


class TemplateCommentHygieneTests(AttemptLifecycleTestCase):
    """Multi-line Django template comments must not leak into rendered output.

    ``{# ... #}`` spans only one line; a multi-line note written that way
    renders its later lines as visible text before every card.
    """

    def test_quiz_page_does_not_leak_template_comment_text(self):
        self.begin_attempt()
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Student-visible projection")

    def test_result_page_does_not_leak_template_comment_text(self):
        attempt = self.begin_attempt()
        resp = self.submit(attempt, {"1": "A"})
        self.assertEqual(resp.status_code, 302)
        resp = self.client.get(self.result_url(attempt))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Renders one question card")
        self.assertNotContains(resp, "Expects:")


class InstructionReportTests(AttemptLifecycleTestCase):
    """The written-test InstructionReport uses snapshot data, and a failing
    notification signal cannot cost the student their submission."""

    def setUp(self):
        super().setUp()
        # InstructionReport creation is guarded on tmpl.created_by (the
        # proctor); without it the submit flow never creates a report.
        self.instructor = User.objects.create_user(
            username="instructor", password="pass", membership_status="Full Member"
        )
        self.tmpl.created_by = self.instructor
        self.tmpl.save(update_fields=["created_by"])

    def test_report_breakdown_uses_snapshot_category_and_counts_unanswered(self):
        attempt = self.begin_attempt()
        # The category is renamed after the attempt starts: the permanent
        # report must describe the test the student took (the snapshot),
        # not the live category label, and must count every snapshot
        # question including the one left unanswered.
        self.cat.description = "Renamed Later"
        self.cat.save(update_fields=["description"])

        resp = self.submit(attempt, {"1": "A"})
        self.assertEqual(resp.status_code, 302)

        report = InstructionReport.objects.get(student=self.student)
        self.assertIn("Pre-solo (2)", report.report_text)
        self.assertNotIn("Renamed Later", report.report_text)

    def test_notification_signal_failure_does_not_lose_submission(self):
        # notify_student_on_instruction_report fires inside the submit
        # transaction; a database error there is isolated in a savepoint and
        # swallowed, so the finalized attempt and report must survive.
        # (SQLite cannot abort a transaction mid-statement, so this test
        # documents the contract rather than reproducing Postgres behaviour.)
        attempt = self.begin_attempt()
        with mock.patch(
            "instructors.signals._create_notification_if_not_exists",
            side_effect=Exception("db boom"),
        ):
            resp = self.submit(attempt, {"1": "A", "2": "B"})
        self.assertEqual(resp.status_code, 302)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_COMPLETED)
        self.assertTrue(InstructionReport.objects.filter(student=self.student).exists())


class SameDayInstructionReportTests(AttemptLifecycleTestCase):
    """There is one InstructionReport per student, instructor and day, so a
    written-test result joins the report that is already there (issue #1276)."""

    def setUp(self):
        super().setUp()
        self.instructor = User.objects.create_user(
            username="instructor", password="pass", membership_status="Full Member"
        )
        self.tmpl.created_by = self.instructor
        self.tmpl.save(update_fields=["created_by"])

    def test_result_is_appended_to_the_report_the_instructor_filed_that_day(self):
        existing = InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=timezone.now().date(),
            report_text="<p>Flew two pattern tows today.</p>",
        )
        attempt = self.begin_attempt()

        resp = self.submit(attempt, {"1": "A", "2": "B"})

        self.assertEqual(resp.status_code, 302)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_COMPLETED)
        self.assertEqual(attempt.score_percentage, 100)
        self.assignment.refresh_from_db()
        self.assertTrue(self.assignment.completed)
        report = InstructionReport.objects.get(student=self.student)
        self.assertEqual(report.pk, existing.pk)
        self.assertTrue(
            report.report_text.startswith("<p>Flew two pattern tows today.</p>")
        )
        self.assertIn(
            '<p>Written test "Pre-solo Test" completed: 100%', report.report_text
        )
        # The record page shows "(edited ...)" from updated_at.
        self.assertGreater(report.updated_at, existing.updated_at)
        self.assertIn(self.result_url(attempt), report.report_text)

    def test_second_written_test_the_same_day_is_recorded_too(self):
        first = self.begin_attempt()
        self.assertEqual(self.submit(first, {"1": "A", "2": "B"}).status_code, 302)
        other = WrittenTestTemplate.objects.create(
            name="Second Test", pass_percentage=50, created_by=self.instructor
        )
        other.questions.add(self.q1, through_defaults={"order": 1})
        WrittenTestAssignment.objects.create(
            template=other, student=self.student, instructor=None, completed=False
        )
        self.client.post(reverse("knowledgetest:quiz-start", args=[other.pk]))
        second = WrittenTestAttempt.objects.get(
            template=other, status=WrittenTestAttempt.STATUS_IN_PROGRESS
        )

        resp = self.submit(second, {"1": "B"}, tmpl=other)

        self.assertEqual(resp.status_code, 302)
        second.refresh_from_db()
        self.assertEqual(second.status, WrittenTestAttempt.STATUS_COMPLETED)
        report = InstructionReport.objects.get(student=self.student)
        self.assertIn('"Pre-solo Test" completed: 100% (Passed)', report.report_text)
        self.assertIn('"Second Test" completed: 0% (Failed)', report.report_text)
        self.assertIn(self.result_url(first), report.report_text)
        self.assertIn(self.result_url(second), report.report_text)

    def test_empty_existing_report_gets_the_result_without_a_leading_gap(self):
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=timezone.now().date(),
            report_text="",
        )
        attempt = self.begin_attempt()

        self.assertEqual(self.submit(attempt, {"1": "A", "2": "B"}).status_code, 302)

        report = InstructionReport.objects.get(student=self.student)
        self.assertTrue(report.report_text.startswith("Written test "))


class StaleInstructorEditTests(AttemptLifecycleTestCase):
    """An instructor's report form opened before a written test was submitted
    must not erase the result the submission added (review of PR #1328)."""

    def setUp(self):
        super().setUp()
        self.instructor = User.objects.create_user(
            username="instructor",
            password="pass",
            membership_status="Full Member",
            instructor=True,
        )
        self.instructor._sync_groups()
        self.tmpl.created_by = self.instructor
        self.tmpl.save(update_fields=["created_by"])
        self.today = timezone.now().date()
        self.edit_url = reverse(
            "instructors:fill_instruction_report",
            args=[self.student.pk, self.today.isoformat()],
        )
        self.instructor_client = self.client_class()
        self.instructor_client.force_login(self.instructor)

    def open_form(self):
        resp = self.instructor_client.get(self.edit_url)
        self.assertEqual(resp.status_code, 200)
        return resp

    def version_in_page(self, resp):
        """The value a browser would send back: read from the HTML."""
        found = re.findall(
            r'<input type="hidden" name="report_version" value="([^"]*)">',
            resp.content.decode(),
        )
        self.assertEqual(len(found), 1)
        return html.unescape(found[0])

    def save_form(self, opened, text, **extra):
        formset = opened.context["formset"]
        data = {
            "report_text": text,
            "report_version": self.version_in_page(opened),
            "form-TOTAL_FORMS": formset.total_form_count(),
            "form-INITIAL_FORMS": formset.initial_form_count(),
            **extra,
        }
        return self.instructor_client.post(self.edit_url, data)

    def take_test(self):
        attempt = self.begin_attempt()
        self.assertEqual(self.submit(attempt, {"1": "A", "2": "B"}).status_code, 302)

    def test_submission_takes_the_student_lock_before_touching_the_report(self):
        """The instructor's save locks the student's snapshot row and then
        the report row. The submission has to take them in the same order,
        or the two can deadlock."""
        report = InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=self.today,
            report_text="<p>Flew two pattern tows today.</p>",
        )
        seen = []

        def record(student):
            report.refresh_from_db()
            seen.append((student, report.report_text))

        with mock.patch(
            "knowledgetest.views.lock_student_progress_snapshot", side_effect=record
        ):
            self.take_test()

        self.assertEqual(seen, [(self.student, "<p>Flew two pattern tows today.</p>")])
        report.refresh_from_db()
        self.assertIn('Written test "Pre-solo Test" completed', report.report_text)

    def test_stale_form_does_not_erase_the_result_and_keeps_the_draft(self):
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=self.today,
            report_text="<p>Flew two pattern tows today.</p>",
        )
        opened = self.open_form()
        self.take_test()

        resp = self.save_form(opened, "<p>Flew two tows; good progress.</p>")

        self.assertEqual(resp.status_code, 200)
        report = InstructionReport.objects.get(student=self.student)
        self.assertIn("Flew two pattern tows today.", report.report_text)
        self.assertIn('Written test "Pre-solo Test" completed', report.report_text)
        # The instructor's text is still in the form, and the page shows what
        # was saved in the meantime.
        self.assertEqual(
            resp.context["report_form"]["report_text"].value(),
            "<p>Flew two tows; good progress.</p>",
        )
        self.assertContains(resp, "changed after you opened this form")
        # The saved text is shown with its link, so it can be copied back.
        attempt = WrittenTestAttempt.objects.get(student=self.student)
        self.assertContains(
            resp, f'<a href="{self.result_url(attempt)}">View written test result</a>'
        )
        self.assertEqual(django_mail.outbox, [])

        # Saving again from the refreshed page is the instructor's decision.
        again = self.save_form(
            resp, "<p>Flew two tows; good progress. Passed the written test.</p>"
        )
        self.assertEqual(again.status_code, 302)
        report.refresh_from_db()
        self.assertIn("Passed the written test.", report.report_text)

    def test_blank_form_opened_before_the_test_does_not_erase_the_result(self):
        opened = self.open_form()
        self.take_test()

        resp = self.save_form(opened, "<p>Ground briefing only.</p>")

        self.assertEqual(resp.status_code, 200)
        report = InstructionReport.objects.get(student=self.student)
        self.assertIn('Written test "Pre-solo Test" completed', report.report_text)
        self.assertNotIn("Ground briefing only.", report.report_text)

    def test_stale_form_saves_no_scores_and_says_the_qualification_was_lost(self):
        report = InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=self.today,
            report_text="<p>Flew two pattern tows today.</p>",
        )
        lesson = TrainingLesson.objects.create(code="1a", title="Preflight")
        LessonScore.objects.create(report=report, lesson=lesson, score="2")
        qualification = ClubQualificationType.objects.create(
            code="ASK", name="ASK-21 back seat"
        )
        opened = self.open_form()
        self.take_test()

        resp = self.save_form(
            opened,
            "<p>Rewritten.</p>",
            **{
                "form-0-lesson": lesson.pk,
                "form-0-score": "4",
                "qual_qualification": qualification.pk,
                "qual_is_qualified": "on",
            },
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            list(report.lesson_scores.values_list("lesson_id", "score")),
            [(lesson.pk, "2")],
        )
        self.assertFalse(MemberQualification.objects.exists())
        self.assertContains(resp, "The qualification you entered was not saved")
        # The score the instructor chose is still selected in the form.
        self.assertEqual(resp.context["formset"].forms[0]["score"].value(), "4")

    def test_pressing_save_twice_is_not_reported_as_a_conflict(self):
        opened = self.open_form()

        first = self.save_form(opened, "<p>First report of the day.</p>")
        second = self.save_form(opened, "<p>First report of the day.</p>")

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)

    def test_form_that_is_not_stale_saves(self):
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=self.today,
            report_text="<p>Flew two pattern tows today.</p>",
        )
        self.take_test()
        opened = self.open_form()

        resp = self.save_form(opened, "<p>Rewritten after reading the result.</p>")

        self.assertEqual(resp.status_code, 302)
        report = InstructionReport.objects.get(student=self.student)
        self.assertEqual(
            report.report_text, "<p>Rewritten after reading the result.</p>"
        )

    def test_new_report_saves(self):
        opened = self.open_form()

        resp = self.save_form(opened, "<p>First report of the day.</p>")

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            InstructionReport.objects.get(student=self.student).report_text,
            "<p>First report of the day.</p>",
        )


class HistoryFilteringTests(AttemptLifecycleTestCase):
    """In-progress attempts never appear as completed tests."""

    def _complete_then_start_retake(self):
        attempt = self.begin_attempt()
        self.submit(attempt, {"1": "A", "2": "B"})
        attempt.refresh_from_db()
        retake = self.begin_attempt()
        return attempt, retake

    def test_member_history_excludes_in_progress_attempts(self):
        completed, retake = self._complete_then_start_retake()
        resp = self.client.get(reverse("knowledgetest:member-test-history"))
        self.assertEqual(resp.status_code, 200)
        attempts = list(resp.context["attempts"])
        self.assertEqual([a.pk for a in attempts], [completed.pk])
        self.assertEqual(resp.context["total_tests"], 1)

    def test_instructor_recent_tests_excludes_in_progress_attempts(self):
        instructor = User.objects.create_user(
            username="recent-instr",
            password="pass",
            membership_status="Full Member",
        )
        instructor.is_staff = True
        instructor.save()
        from django.contrib.auth.models import Group

        instructor.groups.add(Group.objects.get(name="Written Test Administrators"))
        completed, retake = self._complete_then_start_retake()

        self.client.login(username="recent-instr", password="pass")
        resp = self.client.get(reverse("knowledgetest:instructor-recent-tests"))
        self.assertEqual(resp.status_code, 200)
        attempts = list(resp.context["attempts"])
        self.assertIn(completed.pk, [a.pk for a in attempts])
        self.assertNotIn(retake.pk, [a.pk for a in attempts])


class DeletionGuardTests(AttemptLifecycleTestCase):
    """Deletion behavior with an in-progress attempt."""

    def test_assignment_delete_blocked_while_attempt_in_progress(self):
        self.begin_attempt()
        delete_url = reverse(
            "knowledgetest:assignment-delete", args=[self.assignment.pk]
        )

        resp = self.client.get(delete_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse("knowledgetest:quiz-pending"))
        messages = self.messages_after_follow(resp)
        self.assertTrue(any("in-progress attempt" in m for m in messages), messages)

        resp = self.client.post(delete_url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )

    def test_assignment_not_deletable_once_attempted(self):
        """After completion the assignment carries the attempt link, so the
        student's delete-permission branch (asn.attempt is None) no longer
        applies and the delete is refused."""
        attempt = self.begin_attempt()
        self.submit(attempt, {"1": "A", "2": "B"})
        self.assignment.refresh_from_db()
        self.assertIsNotNone(self.assignment.attempt)

        delete_url = reverse(
            "knowledgetest:assignment-delete", args=[self.assignment.pk]
        )
        resp = self.client.post(delete_url)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )

    def test_template_delete_protected_while_attempt_exists(self):
        """PROTECT FKs keep the template (and its attempt) intact."""
        self.begin_attempt()
        with self.assertRaises(ProtectedError):
            self.tmpl.delete()
        self.assertTrue(WrittenTestTemplate.objects.filter(pk=self.tmpl.pk).exists())
        self.assertTrue(WrittenTestAttempt.objects.filter(template=self.tmpl).exists())


class MediaIntegrityTests(AttemptLifecycleTestCase):
    """Snapshot media paths are immune to bank-side replacement.

    Cleanup audit (issue #1193 item 5): no management command or orphan-cleanup
    mechanism in this codebase removes files under ``written_test_media/`` —
    the only scheduled cleanup targets a different directory — so
    snapshot-referenced media cannot be reclaimed indirectly.
    """

    def test_replacing_attachment_leaves_snapshot_path_untouched(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with self.settings(MEDIA_ROOT=tmp):
            self.q1.media = SimpleUploadedFile(
                "chart.png", b"first-bytes", content_type="image/png"
            )
            self.q1.save(update_fields=["media"])
            original_name = self.q1.media.name

            attempt = self.begin_attempt()
            snap_path = attempt.question_snapshot["questions"][0]["media_path"]
            self.assertEqual(snap_path, original_name)

            # Replace the attachment with the same original filename.
            self.q1.media = SimpleUploadedFile(
                "chart.png", b"replacement-bytes", content_type="image/png"
            )
            self.q1.save(update_fields=["media"])
            attempt.refresh_from_db()
            self.assertEqual(
                attempt.question_snapshot["questions"][0]["media_path"], original_name
            )
            self.assertNotEqual(self.q1.media.name, original_name)

    def test_upload_filename_entropy_is_unique_per_upload(self):
        """upload_written_test_media appends an entropy token, so two uploads
        of the same filename never collide (replacement cannot clobber a
        snapshot-referenced file)."""
        first = upload_written_test_media(self.q1, "chart.png")
        second = upload_written_test_media(self.q1, "chart.png")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("written_test_media/"))


class AdminStampingTests(TestCase):
    """QuestionAdmin stamps updated_by + last_updated with a real timestamp."""

    def test_last_updated_is_a_datetime_field(self):
        field = Question._meta.get_field("last_updated")
        self.assertIsInstance(field, models.DateTimeField)

    def test_save_model_stamps_now_and_editor(self):
        editor = User.objects.create_user(
            username="editor", password="pass", membership_status="Student Member"
        )
        category = QuestionCategory.objects.create(code="ADM", description="Admin")
        question = Question.objects.create(
            qnum=4242,
            category=category,
            question_text="Stamped?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )

        model_admin = QuestionAdmin(Question, django_admin.site)
        request = types.SimpleNamespace(user=editor)
        before = timezone.now()
        model_admin.save_model(request, question, form=None, change=False)
        after = timezone.now()

        question.refresh_from_db()
        self.assertEqual(question.updated_by, editor)
        self.assertIsNotNone(question.last_updated)
        # The stamp is a real timestamp captured between the two bounds —
        # a DateTimeField carrying time-of-day, not a coerced date.
        self.assertGreaterEqual(question.last_updated, before)
        self.assertLessEqual(question.last_updated, after)


class BrokenAttemptRecoveryTests(AttemptLifecycleTestCase):
    """A template can be emptied via CASCADE-deleted question links; an
    attempt whose snapshot holds no questions can never be graded.  Both
    states must resolve to a friendly restart, not a start/submit loop."""

    def test_start_refuses_template_with_no_questions(self):
        empty_tmpl = WrittenTestTemplate.objects.create(
            name="Empty Test", pass_percentage=50
        )
        WrittenTestAssignment.objects.create(
            template=empty_tmpl, student=self.student, instructor=None, completed=False
        )

        resp = self.client.post(
            reverse("knowledgetest:quiz-start", args=[empty_tmpl.pk])
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[empty_tmpl.pk])
        )
        self.assertFalse(
            WrittenTestAttempt.objects.filter(
                template=empty_tmpl, student=self.student
            ).exists()
        )
        msgs = self.messages_after_follow(resp)
        self.assertTrue(
            any("no questions" in m.lower() for m in msgs),
            f"expected a 'no questions' warning, got: {msgs}",
        )

    def test_attempt_with_empty_snapshot_is_discarded_on_submit(self):
        # The state pre-fix code could leave behind: an in-progress attempt
        # whose snapshot captured no questions.  Submitting it must not trap
        # the student in a warning/redirect loop.
        WrittenTestAttempt.objects.create(
            template=self.tmpl,
            student=self.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
            question_snapshot={"questions": []},
        )

        resp = self.submit(
            WrittenTestAttempt.objects.get(
                template=self.tmpl,
                student=self.student,
                status=WrittenTestAttempt.STATUS_IN_PROGRESS,
            ),
            {"1": "A", "2": "B"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertFalse(
            WrittenTestAttempt.objects.filter(
                template=self.tmpl, student=self.student
            ).exists()
        )
        msgs = self.messages_after_follow(resp)
        self.assertTrue(
            any("start the test again" in m.lower() for m in msgs),
            f"expected a restart warning, got: {msgs}",
        )
        # The next page load offers a fresh start.
        resp = self.client.get(reverse("knowledgetest:quiz-start", args=[self.tmpl.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["mode"], "start")

    def test_submit_attempt_deleted_after_resolve_redirects(self):
        # The student deletes the attempt (another tab) between the view
        # resolving it and locking it: no DoesNotExist 500.
        attempt = self.begin_attempt()
        original_resolve = WrittenTestSubmitView._resolve_attempt

        def resolve_then_delete(self, request, tmpl):
            resolved = original_resolve(self, request, tmpl)
            if resolved is not None:
                WrittenTestAttempt.objects.filter(pk=resolved.pk).delete()
            return resolved

        with mock.patch.object(
            WrittenTestSubmitView, "_resolve_attempt", resolve_then_delete
        ):
            resp = self.submit(attempt, {"1": "A", "2": "B"})

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        msgs = self.messages_after_follow(resp)
        self.assertTrue(
            any("start the test again" in m.lower() for m in msgs),
            f"expected a restart warning, got: {msgs}",
        )

    def test_empty_snapshot_discarded_even_with_malformed_payload(self):
        # The discard branch must run before payload validation, so recovery
        # works even for a POST that would fail form validation.
        attempt = WrittenTestAttempt.objects.create(
            template=self.tmpl,
            student=self.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
            question_snapshot={"questions": []},
        )
        resp = self.client.post(
            reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk]),
            {"answers": "not-json{{{", "attempt_pk": str(attempt.pk)},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.url, reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=attempt.pk).exists())


class AttemptAdminTamperTests(AttemptLifecycleTestCase):
    """The snapshot is the grading key: the admin change form must not let
    anyone with change permission tamper with it."""

    def test_admin_change_form_cannot_edit_question_snapshot(self):
        attempt = self.begin_attempt()
        original_snapshot = attempt.question_snapshot

        grader = User.objects.create_user(
            username="grader", password="pass", is_staff=True
        )
        grader.membership_status = "Full Member"
        grader.save()
        grader.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="knowledgetest",
                codename="change_writtentestattempt",
            )
        )
        self.client.logout()
        self.client.login(username="grader", password="pass")

        resp = self.client.post(
            reverse("admin:knowledgetest_writtentestattempt_change", args=[attempt.pk]),
            {
                # ReadOnly fields are excluded from the admin ModelForm, so
                # these must be silently ignored.
                "question_snapshot": json.dumps({"questions": [], "tampered": True}),
                "score_percentage": "100",
                "passed": "on",
            },
        )
        self.assertIn(resp.status_code, (200, 302))

        attempt.refresh_from_db()
        self.assertEqual(attempt.question_snapshot, original_snapshot)
        self.assertIsNone(attempt.score_percentage)
