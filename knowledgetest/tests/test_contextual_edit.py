"""Regression tests for contextual question editing on the completed-result
page (issue #1193, PR 3).

Covers:

* ``compare_snapshot_with_bank`` unit behaviour (field detection, None/""
  equivalence, media path, category change, missing question)
* the result page marks changed questions (banner + per-question markers)
  and the snapshot/score/pass content is untouched by bank edits
* the Edit action appears only for question-bank managers — a student sees
  neither the button nor the modal shell
* saving via the question-edit endpoint never alters the attempt's snapshot,
  answers, score, or pass/fail
* per-attempt comparison: two attempts of the same student+template where
  only the older one differs → only the older report is flagged
* qnum high-water mark: deletion of the highest-numbered question followed
  by a new creation never reuses the number, so a historical report keeps
  marking the original as missing instead of pointing at the replacement
* legacy attempts (NULL snapshot) still render, with the legacy banner and
  no comparison banner
"""

import json

from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from knowledgetest.models import (
    Question,
    QuestionCategory,
    WrittenTestAnswer,
    WrittenTestAssignment,
    WrittenTestAttempt,
    WrittenTestTemplate,
)
from knowledgetest.views import compare_snapshot_with_bank

try:
    from django.contrib.auth import get_user_model
except ImportError:  # pragma: no cover
    from django.contrib.auth.models import User as get_user_model  # type: ignore

User = get_user_model()


def _question_perm(codename):
    return Permission.objects.get(
        content_type=ContentType.objects.get(
            app_label="knowledgetest", model="question"
        ),
        codename=codename,
    )


class ContextualEditTestCase(TestCase):
    """Student, two questions, 50%-threshold template, one completed attempt."""

    def setUp(self):
        self.student = User.objects.create_user(
            username="ctx-student", password="pass", membership_status="Student Member"
        )
        self.instructor = User.objects.create_user(
            username="ctx-instructor",
            password="pass",
            membership_status="Student Member",
        )
        self.instructor.user_permissions.add(_question_perm("can_manage_question_bank"))
        self.instructor = User.objects.get(pk=self.instructor.pk)

        self.cat = QuestionCategory.objects.create(code="CTX", description="Context")
        self.other_cat = QuestionCategory.objects.create(
            code="CTX2", description="Context 2"
        )
        self.q1 = Question.objects.create(
            qnum=101,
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
            qnum=102,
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
            name="Context Test", pass_percentage=50
        )
        self.tmpl.questions.add(self.q1, through_defaults={"order": 1})
        self.tmpl.questions.add(self.q2, through_defaults={"order": 2})
        WrittenTestAssignment.objects.create(
            template=self.tmpl, student=self.student, instructor=None, completed=False
        )

    # -- helpers ----------------------------------------------------------

    def complete_attempt(self, answers):
        """Start and submit a real attempt; returns the completed attempt.

        The bank manager is recorded as the grading instructor so the result
        view grants access (student / instructor / creator / capability).
        """
        self.client.login(username="ctx-student", password="pass")
        resp = self.client.post(
            reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        )
        self.assertEqual(resp.status_code, 302)
        attempt = WrittenTestAttempt.objects.get(
            template=self.tmpl,
            student=self.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        )
        payload = {"answers": json.dumps(answers), "attempt_pk": attempt.pk}
        resp = self.client.post(
            reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk]), payload
        )
        self.assertEqual(resp.status_code, 302)
        WrittenTestAttempt.objects.filter(pk=attempt.pk).update(
            instructor=self.instructor
        )
        attempt.refresh_from_db()
        return attempt

    def result_url(self, attempt):
        return reverse("knowledgetest:quiz-result", args=[attempt.pk])

    def view_as(self, username, attempt):
        self.client.login(username=username, password="pass")
        return self.client.get(self.result_url(attempt))


# ---------------------------------------------------------------------------
# compare_snapshot_with_bank — unit-level behaviour.
# ---------------------------------------------------------------------------


class CompareSnapshotWithBankTests(ContextualEditTestCase):
    def _snapshot_of(self, attempt):
        return attempt.question_snapshot

    def test_identical_bank_produces_no_changes(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        assert compare_snapshot_with_bank(self._snapshot_of(attempt)) == {}

    def test_changed_text_detected(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")
        changes = compare_snapshot_with_bank(self._snapshot_of(attempt))
        assert changes == {101: ["question_text"]}

    def test_changed_correct_answer_and_option_detected(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=102).update(correct_answer="C", option_c="new C")
        changes = compare_snapshot_with_bank(self._snapshot_of(attempt))
        assert changes == {102: ["option_c", "correct_answer"]}

    def test_none_and_empty_string_compare_equal(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        # explanation "Because B." → "" is a change.
        Question.objects.filter(qnum=102).update(explanation="")
        snapshot = self._snapshot_of(attempt)
        assert compare_snapshot_with_bank(snapshot) == {102: ["explanation"]}
        # The bank column is NOT NULL, so the None side of the equivalence is
        # exercised on a snapshot value: a snapshot storing None for a field
        # the bank now holds as "" is *not* a change.
        for q in snapshot["questions"]:
            if q["qnum"] == 102:
                q["explanation"] = None
        assert compare_snapshot_with_bank(snapshot) == {}

    def test_media_path_change_detected(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(
            media="written_test_media/new_attachment.png"
        )
        changes = compare_snapshot_with_bank(self._snapshot_of(attempt))
        assert changes == {101: ["media_path"]}

    def test_category_change_detected(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(category=self.other_cat)
        changes = compare_snapshot_with_bank(self._snapshot_of(attempt))
        assert changes == {101: ["category_code"]}

    def test_missing_question_flagged(self):
        attempt = self.complete_attempt({"101": "A"})  # q102 left unanswered
        Question.objects.filter(qnum=102).delete()
        changes = compare_snapshot_with_bank(self._snapshot_of(attempt))
        assert changes == {102: ["missing"]}

    def test_malformed_entries_are_skipped(self):
        # Mirrors the guards in WrittenTestAttempt.max_qnum_in_snapshot:
        # a corrupted snapshot must not raise KeyError/TypeError.
        attempt = self.complete_attempt({"101": "A"})
        snapshot = self._snapshot_of(attempt)
        snapshot["questions"].extend(
            ["garbage", {"no_qnum_key": 1}, {"qnum": "not-an-int"}, None]
        )
        assert compare_snapshot_with_bank(snapshot) == {}

    def test_null_or_non_dict_snapshot_is_tolerated(self):
        assert compare_snapshot_with_bank({"questions": None}) == {}
        assert compare_snapshot_with_bank(None) == {}


# ---------------------------------------------------------------------------
# Result-page rendering: markers, banner, edit action visibility.
# ---------------------------------------------------------------------------


class ResultPageChangeMarkerTests(ContextualEditTestCase):
    def test_changed_question_gets_marker_and_banner_for_manager(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")

        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["snapshot_changes"])
        rows = {row["question"]["qnum"]: row for row in resp.context["result_rows"]}
        assert rows[101]["question_changed"] is True
        assert rows[101]["changed_fields"] == ["question_text"]
        assert rows[102]["question_changed"] is False
        content = resp.content.decode()
        assert "data-snapshot-changed-banner" in content
        assert "data-question-changed" in content
        assert "Changed in bank since this attempt" in content
        # Only the changed question carries the marker attribute.
        assert content.count('data-question-changed="true"') == 1

    def test_snapshot_content_and_score_not_affected_by_bank_edit(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")

        resp = self.view_as("ctx-instructor", attempt)
        content = resp.content.decode()
        # The report renders the SNAPSHOT wording, not the revised bank text.
        assert "Q1?" in content
        assert "Q1 — revised?" not in content
        attempt.refresh_from_db()
        assert float(attempt.score_percentage) == 100.0
        assert attempt.passed is True
        assert WrittenTestAnswer.objects.filter(attempt=attempt).count() == 2

    def test_result_page_tolerates_malformed_snapshot(self):
        # A corrupted snapshot must degrade the page, not 500 it: the
        # well-formed entry still renders and the malformed ones are
        # skipped (views._snapshot_question_entries).
        attempt = self.complete_attempt({"101": "A"})
        WrittenTestAttempt.objects.filter(pk=attempt.pk).update(
            question_snapshot={"questions": [{"qnum": 101}, "garbage", None]}
        )
        attempt.refresh_from_db()

        resp = self.view_as("ctx-student", attempt)
        self.assertEqual(resp.status_code, 200)
        rows = resp.context["result_rows"]
        assert [row["question"]["qnum"] for row in rows] == [101]

    def test_result_page_tolerates_non_dict_snapshot(self):
        # A top-level non-dict snapshot (e.g. a hand-pasted JSON list in
        # admin) must degrade to the legacy banner path, not 500 on .get().
        attempt = self.complete_attempt({"101": "A"})
        WrittenTestAttempt.objects.filter(pk=attempt.pk).update(
            question_snapshot=[{"qnum": 101}]
        )
        attempt.refresh_from_db()

        resp = self.view_as("ctx-student", attempt)
        self.assertEqual(resp.status_code, 200)
        assert resp.context["uses_snapshot"] is False

    def test_student_sees_no_edit_action_or_modal(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")

        resp = self.view_as("ctx-student", attempt)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["can_manage_bank"])
        assert all(row["edit_url"] is None for row in resp.context["result_rows"])
        content = resp.content.decode()
        assert "data-question-editor-url" not in content
        assert "Edit Question" not in content
        # The modal shell and its script must not be rendered for students.
        assert "question-editor-modal.js" not in content

    def test_manager_gets_edit_url_and_modal(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})

        resp = self.view_as("ctx-instructor", attempt)
        self.assertTrue(resp.context["can_manage_bank"])
        rows = {row["question"]["qnum"]: row for row in resp.context["result_rows"]}
        assert rows[101]["edit_url"] == reverse(
            "knowledgetest:question-edit", args=[101]
        )
        content = resp.content.decode()
        assert "data-question-editor-url" in content
        assert "question-editor-modal.js" in content

    def test_missing_question_offers_no_edit_action(self):
        # q102 stays unanswered so the question can be deleted (answers are
        # PROTECT-referenced), mirroring test_missing_question_flagged.
        attempt = self.complete_attempt({"101": "A"})
        Question.objects.filter(qnum=102).delete()

        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.status_code, 200)
        rows = {row["question"]["qnum"]: row for row in resp.context["result_rows"]}
        # The missing question still renders, flagged as changed...
        assert rows[102]["question_changed"] is True
        assert rows[102]["changed_fields"] == ["missing"]
        # ...but offers no edit action: QuestionEditView would 404.
        assert rows[102]["edit_url"] is None
        # The surviving question keeps its edit action.
        assert rows[101]["edit_url"] == reverse(
            "knowledgetest:question-edit", args=[101]
        )
        content = resp.content.decode()
        assert content.count("data-question-editor-url") == 1

    def test_manager_banner_marks_deleted_questions_as_uneditable(self):
        # q102 stays unanswered so the question can be deleted (answers are
        # PROTECT-referenced), mirroring test_missing_question_flagged.
        attempt = self.complete_attempt({"101": "A"})
        Question.objects.filter(qnum=102).delete()
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")

        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        assert "data-snapshot-changed-banner" in content
        # The deleted qnum is listed but flagged as deleted, and the banner
        # no longer tells managers to edit a question that has no edit action.
        assert "Q102</strong> (deleted from the bank)" in content
        assert "Q101</strong>," in content
        assert "(deleted from the bank)" not in content.split("Q101</strong>")[0]
        assert "deleted questions can no" in content

    def test_unchanged_attempt_has_no_banner(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.context["snapshot_changes"], {})
        assert "data-snapshot-changed-banner" not in resp.content.decode()


# ---------------------------------------------------------------------------
# qnum high-water mark: deletion followed by creation must not reuse numbers.
# ---------------------------------------------------------------------------


class DeletedQnumReuseHistoricalReportTests(ContextualEditTestCase):
    """Historical-report regression for qnum reuse (PR review comment).

    If the highest-numbered question of a retained attempt is unanswered it
    can be deleted (answers are PROTECT-referenced, unanswered ones are
    not).  A naive ``max(qnum) + 1`` allocation would then hand its number
    to a new, unrelated question, and the historical report would offer to
    edit that replacement instead of marking the original as missing.
    """

    def _create_via_endpoint(self, text):
        self.client.login(username="ctx-instructor", password="pass")
        resp = self.client.post(
            reverse("knowledgetest:question-create"),
            {
                "category": str(self.cat.pk),
                "question_text": text,
                "option_a": "A",
                "option_b": "B",
                "option_c": "C",
                "option_d": "D",
                "correct_answer": "A",
                "explanation": "Because.",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content[:500])
        return resp.json()["qnum"]

    def test_delete_then_create_keeps_report_marking_original_missing(self):
        # A question created through the bank UI joins the template.
        original_qnum = self._create_via_endpoint("Original high-water question?")
        original = Question.objects.get(qnum=original_qnum)
        self.tmpl.questions.add(original, through_defaults={"order": 3})

        # The student completes the attempt leaving it UNANSWERED, so the
        # question is deletable while the attempt is retained.
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        Question.objects.filter(qnum=original_qnum).delete()
        self.assertFalse(Question.objects.filter(qnum=original_qnum).exists())

        # A later creation must NOT reuse the deleted qnum.
        new_qnum = self._create_via_endpoint("Unrelated replacement question?")
        self.assertGreater(new_qnum, original_qnum)

        # The historical report still marks the ORIGINAL qnum as missing
        # with no edit action — it does not silently resolve to the new,
        # unrelated question that happens to sit at a different qnum.
        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.status_code, 200)
        rows = {row["question"]["qnum"]: row for row in resp.context["result_rows"]}
        assert rows[original_qnum]["changed_fields"] == ["missing"]
        assert rows[original_qnum]["edit_url"] is None
        # The untouched questions keep their edit actions.
        assert rows[101]["edit_url"] == reverse(
            "knowledgetest:question-edit", args=[101]
        )
        content = resp.content.decode()
        assert "Unrelated replacement question?" not in content
        # Only the two surviving questions offer edit actions.
        assert content.count("data-question-editor-url") == 2


# ---------------------------------------------------------------------------
# Saving through the contextual edit endpoint leaves the attempt untouched.
# ---------------------------------------------------------------------------


class ContextualEditDoesNotMutateAttemptTests(ContextualEditTestCase):
    def test_save_via_question_edit_keeps_attempt_intact(self):
        attempt = self.complete_attempt({"101": "A", "102": "B"})
        snapshot_before = json.loads(
            json.dumps(attempt.question_snapshot)
        )  # plain-JSON copy for comparison
        score_before = float(attempt.score_percentage)
        passed_before = attempt.passed

        edit_url = reverse("knowledgetest:question-edit", args=[101])
        self.client.login(username="ctx-instructor", password="pass")
        Question.objects.filter(qnum=101).update(last_updated=timezone.now())
        question = Question.objects.get(qnum=101)
        post_data = {
            "category": str(self.cat.pk),
            "question_text": "Q1 — revised in the bank?",
            "option_a": "A1",
            "option_b": "B1",
            "option_c": "C1",
            "option_d": "D1",
            "correct_answer": "A",
            "explanation": "Still because A.",
            "original_last_updated": question.last_updated.isoformat(),
        }
        resp = self.client.post(edit_url, post_data)
        self.assertIn(resp.status_code, (200, 302), resp.content[:500])

        question.refresh_from_db()
        assert question.question_text == "Q1 — revised in the bank?"

        attempt.refresh_from_db()
        assert json.loads(json.dumps(attempt.question_snapshot)) == snapshot_before
        assert float(attempt.score_percentage) == score_before
        assert attempt.passed is passed_before
        answers = list(WrittenTestAnswer.objects.filter(attempt=attempt))
        assert len(answers) == 2
        assert all(a.is_correct for a in answers)

        # And the report now flags the question, with the snapshot wording kept.
        self.client.login(username="ctx-student", password="pass")
        resp = self.client.get(self.result_url(attempt))
        content = resp.content.decode()
        assert "data-snapshot-changed-banner" in content
        assert "Q1 — revised in the bank?" not in content


# ---------------------------------------------------------------------------
# Per-attempt comparison: retakes of the same student+template.
# ---------------------------------------------------------------------------


class PerAttemptComparisonTests(ContextualEditTestCase):
    def test_only_the_older_attempt_is_flagged(self):
        older = self.complete_attempt({"101": "A", "102": "B"})
        # Revise the question, then take a second attempt (retake).
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")
        newer = self.complete_attempt({"101": "A", "102": "B"})
        assert older.pk != newer.pk

        self.client.login(username="ctx-instructor", password="pass")
        older_resp = self.client.get(self.result_url(older))
        newer_resp = self.client.get(self.result_url(newer))

        older_content = older_resp.content.decode()
        newer_content = newer_resp.content.decode()
        assert "data-snapshot-changed-banner" in older_content
        assert older_resp.context["snapshot_changes"] == {101: ["question_text"]}
        # The newer attempt's snapshot matches the current bank: no flags.
        assert "data-snapshot-changed-banner" not in newer_content
        assert newer_resp.context["snapshot_changes"] == {}
        # Both keep their own score/pass state.
        assert float(older.score_percentage) == float(newer.score_percentage) == 100.0


# ---------------------------------------------------------------------------
# Legacy attempts (NULL snapshot) still render.
# ---------------------------------------------------------------------------


class LegacyAttemptRenderingTests(ContextualEditTestCase):
    def _legacy_attempt(self):
        attempt = WrittenTestAttempt.objects.create(
            template=self.tmpl,
            student=self.student,
            instructor=self.instructor,
            score_percentage=50.0,
            passed=False,
            status=WrittenTestAttempt.STATUS_COMPLETED,
            question_snapshot=None,
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=self.q1, selected_answer="A", is_correct=True
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=self.q2, selected_answer="A", is_correct=False
        )
        return attempt

    def test_legacy_attempt_renders_with_legacy_banner(self):
        attempt = self._legacy_attempt()
        Question.objects.filter(qnum=101).update(question_text="Q1 — revised?")

        resp = self.view_as("ctx-instructor", attempt)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["uses_snapshot"])
        content = resp.content.decode()
        assert "data-snapshot-changed-banner" not in content
        rows = resp.context["result_rows"]
        assert len(rows) == 2
        assert all(row["question_changed"] is False for row in rows)
        # Bank managers still get the contextual edit action on legacy rows.
        assert rows[0]["edit_url"] is not None
        assert "data-question-editor-url" in content

    def test_legacy_attempt_student_sees_no_edit_action(self):
        attempt = self._legacy_attempt()
        resp = self.view_as("ctx-student", attempt)
        self.assertEqual(resp.status_code, 200)
        assert all(row["edit_url"] is None for row in resp.context["result_rows"])
        assert "data-question-editor-url" not in resp.content.decode()


class EditorFragmentAssetTests(ContextualEditTestCase):
    """The editor fragment must carry the TinyMCE asset bundle.

    Regression guard: QuestionForm has a model field named ``media``
    (Question.media FileField), and template lookup resolves
    ``form.media`` to that *field* via ``__getitem__`` before the
    attribute — so ``{{ form.media }}`` in the fragment silently
    rendered a bare file input instead of the asset bundle, and the
    modal never loaded TinyMCE. The views pass the bundle as
    ``form_media`` instead.
    """

    def _assert_assets_present(self, content):
        assert "tinymce.min.js" in content, "TinyMCE core script missing"
        assert "init_tinymce" in content, "TinyMCE init script missing"
        assert "tinymce-youtube-fix.js" in content

    def test_create_fragment_includes_tinymce_assets(self):
        self.client.login(username="ctx-instructor", password="pass")
        resp = self.client.get(reverse("knowledgetest:question-create"))
        self.assertEqual(resp.status_code, 200)
        self._assert_assets_present(resp.content.decode())

    def test_edit_fragment_includes_tinymce_assets(self):
        self.client.login(username="ctx-instructor", password="pass")
        resp = self.client.get(reverse("knowledgetest:question-edit", args=[101]))
        self.assertEqual(resp.status_code, 200)
        self._assert_assets_present(resp.content.decode())
