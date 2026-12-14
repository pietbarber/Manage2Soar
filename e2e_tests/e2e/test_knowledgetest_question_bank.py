"""E2E tests for the instructor question bank and contextual editing
(issue #1193, PR 3).

Covers the acceptance flow from the plan:

* instructor nav link → question bank search/filter
* create a question through the AJAX modal (TinyMCE fields + student preview)
* validation-error round-trip inside the modal (no navigation)
* retire / reactivate from the bank table
* open a completed student report → edit the linked question via the modal →
  land back on the same report with the snapshot content, score and pass/fail
  unchanged, plus the changed-since-attempt banner and per-question marker
* negative: a student sees no edit action and gets 403 on the direct
  question-bank endpoints
* TinyMCE dialogs (mounted outside the modal under `.tox-tinymce-aux`)
  keep focus and accept real keyboard typing inside the Bootstrap modal
"""

from django.urls import reverse

from knowledgetest.models import (
    Question,
    QuestionCategory,
    WrittenTestAnswer,
    WrittenTestAssignment,
    WrittenTestAttempt,
    WrittenTestTemplate,
)
from knowledgetest.views import build_question_snapshot

from .conftest import DjangoPlaywrightTestCase

BANK_URL_PATH = reverse("knowledgetest:question-bank")
CREATE_URL_PATH = reverse("knowledgetest:question-create")


class TestQuestionBankE2E(DjangoPlaywrightTestCase):
    """Shared fixtures: a category, two bank questions, and helpers."""

    def setUp(self):
        super().setUp()
        self.category = QuestionCategory.objects.create(
            code="QBK", description="E2E bank category"
        )
        Question.objects.create(
            qnum=3001,
            category=self.category,
            question_text="Alpha bank question?",
            option_a="Alpha A",
            option_b="Alpha B",
            option_c="Alpha C",
            option_d="Alpha D",
            correct_answer="A",
            explanation="Because alpha.",
        )
        Question.objects.create(
            qnum=3002,
            category=self.category,
            question_text="Beta bank question?",
            option_a="Beta A",
            option_b="Beta B",
            option_c="Beta C",
            option_d="Beta D",
            correct_answer="B",
        )
        self.instructor = self.create_test_member(
            username="bankinstructor", is_superuser=True, instructor=True
        )
        self.student = self.create_test_member(username="bankstudent")

    # -- helpers ----------------------------------------------------------

    def open_bank(self):
        self.page.goto(f"{self.live_server_url}{BANK_URL_PATH}")
        self.page.wait_for_load_state("networkidle")

    def wait_editor(self, name):
        """Wait until the TinyMCE editor backing ``name`` is initialised and
        visible.  Times out (failing the test) rather than silently falling
        back to the raw textarea: a broken editor or script loader must not
        let the browser tests pass.  The modal's save path calls
        ``tinymce.triggerSave()`` before serialising, so editor content is
        what the server receives."""
        self.page.wait_for_function(
            """(name) => {
                const el = document.querySelector(`form[data-question-form] [name="${name}"]`);
                if (!el || !window.tinymce) return false;
                const editor = window.tinymce.get(el.id);
                if (!editor) return false;
                // Use the public getContainer() API: the old editor.container
                // property is unreliable under TinyMCE 7 (undefined until a
                // later re-render), which would time out spuriously.
                if (typeof editor.getContainer !== 'function') return false;
                const container = editor.getContainer();
                return !!(container && container.offsetParent !== null);
            }""",
            arg=name,
            timeout=10000,
        )

    def set_html_field(self, name, value):
        """Fill a TinyMCE-backed field via the live editor."""
        self.wait_editor(name)
        self.page.evaluate(
            """([name, value]) => {
                const el = document.querySelector(`form[data-question-form] [name="${name}"]`);
                window.tinymce.get(el.id).setContent(value);
            }""",
            [name, value],
        )

    def get_html_field(self, name):
        """Read a TinyMCE-backed field's content via the live editor."""
        self.wait_editor(name)
        return self.page.evaluate(
            """(name) => {
                const el = document.querySelector(`form[data-question-form] [name="${name}"]`);
                return window.tinymce.get(el.id).getContent();
            }""",
            name,
        )

    def fill_question_form(self, *, text, answer="A"):
        self.page.select_option(
            'form[data-question-form] select[name="category"]', "QBK"
        )
        self.set_html_field("question_text", text)
        self.set_html_field("option_a", "Option one")
        self.set_html_field("option_b", "Option two")
        self.set_html_field("option_c", "Option three")
        self.set_html_field("option_d", "Option four")
        self.page.select_option(
            'form[data-question-form] select[name="correct_answer"]', answer
        )

    def wait_modal_open(self):
        self.page.wait_for_selector(
            "#questionEditorModal form[data-question-form]", timeout=10000
        )

    # -- 1. nav → bank → search/filter ------------------------------------

    def test_nav_link_opens_bank_and_search_filters_rows(self):
        self.login(username="bankinstructor")

        # The nav link is only rendered for bank managers; superusers get it.
        self.page.goto(self.live_server_url)
        self.page.wait_for_load_state("networkidle")
        self.page.click("#instructorDropdown")
        bank_link = self.page.locator(f'a.dropdown-item[href="{BANK_URL_PATH}"]')
        assert bank_link.count() >= 1
        # Wait for the Bootstrap dropdown animation to finish before clicking.
        bank_link.first.wait_for(state="visible", timeout=10000)
        bank_link.first.click()
        self.page.wait_for_load_state("networkidle")
        assert self.page.url.endswith(BANK_URL_PATH)

        # Both questions are listed.
        assert self.page.locator("td", has_text="Q3001").count() == 1
        assert self.page.locator("td", has_text="Q3002").count() == 1

        # Search by text narrows to one row. (Scoped to the filter button —
        # the per-row retire buttons are also type="submit".)
        self.page.fill("#questionBankSearch", "Alpha bank question")
        self.page.locator('button[type="submit"]', has_text="Filter").click()
        self.page.wait_for_load_state("networkidle")
        assert self.page.locator("td", has_text="Q3001").count() == 1
        assert self.page.locator("td", has_text="Q3002").count() == 0

        # Category filter + retired status filter behave together.
        self.page.goto(f"{self.live_server_url}{BANK_URL_PATH}?status=retired")
        self.page.wait_for_load_state("networkidle")
        assert "No questions match" in self.page.content()

    # -- 2. create via modal, with validation round-trip -------------------

    def test_create_question_via_modal_with_validation_roundtrip(self):
        self.login(username="bankinstructor")
        self.open_bank()

        # Open the create modal.
        self.page.click(f'a[data-question-editor-url="{CREATE_URL_PATH}"]')
        self.wait_modal_open()
        assert (
            "New Question" in self.page.locator("#questionEditorModal").text_content()
        )

        # Validation round-trip: submit without question text — the modal
        # shows the error and the page does NOT navigate.
        self.page.select_option(
            'form[data-question-form] select[name="category"]', "QBK"
        )
        self.page.click("#questionEditorSaveBtn")
        self.page.wait_for_selector(
            "#questionEditorModal .question-editor-error", timeout=10000
        )
        modal_text = self.page.locator("#questionEditorModal").text_content()
        assert "Question text is required" in modal_text
        # The modal stays open on the bank page — no navigation happened.
        assert self.page.url.endswith(BANK_URL_PATH)

        # Now fill the form and save; success triggers an in-place reload.
        self.fill_question_form(text="Created through the browser?")
        with self.page.expect_navigation(timeout=15000):
            self.page.click("#questionEditorSaveBtn")
        self.page.wait_for_load_state("networkidle")

        assert self.page.url.endswith(BANK_URL_PATH)
        self.page.wait_for_selector('td:has-text("Created through the browser?")')
        # The new question got a fresh qnum (insert-only allocation).
        new_row = self.page.locator("tr", has_text="Created through the browser?")
        qnum = new_row.locator("td").first.text_content()
        assert int(qnum.strip().lstrip("Q")) > 3002
        assert Question.objects.filter(question_text__contains="browser").exists()

    # -- 3. retire / reactivate --------------------------------------------

    def test_retire_and_reactivate_from_bank(self):
        self.login(username="bankinstructor")
        self.open_bank()

        row = self.page.locator("tr", has_text="Q3001")
        assert "Active" in row.text_content()

        self.page.once("dialog", lambda dialog: dialog.accept())
        row.locator('button[title="Retire question"]').click()
        self.page.wait_for_load_state("networkidle")
        assert Question.objects.get(qnum=3001).is_retired is True
        # The default bank view is active-only: the retired question leaves
        # the table entirely.
        assert self.page.locator("tr", has_text="Q3001").count() == 0

        # It is listed under the retired status filter, with its badge.
        self.page.goto(f"{self.live_server_url}{BANK_URL_PATH}?status=retired")
        self.page.wait_for_load_state("networkidle")
        retired_row = self.page.locator("tr", has_text="Q3001")
        assert retired_row.count() == 1
        assert "Retired" in retired_row.text_content()

        self.page.once("dialog", lambda dialog: dialog.accept())
        retired_row.locator('button[title="Reactivate question"]').click()
        self.page.wait_for_load_state("networkidle")
        assert Question.objects.get(qnum=3001).is_retired is False
        # Back in the default view, it is active again.
        self.page.goto(f"{self.live_server_url}{BANK_URL_PATH}")
        self.page.wait_for_load_state("networkidle")
        assert "Active" in self.page.locator("tr", has_text="Q3001").text_content()

    # -- 4. contextual edit on a completed report --------------------------

    def _seed_completed_attempt(self):
        """A completed attempt whose snapshot holds the ORIGINAL question
        text (as if the test was taken before any edit)."""
        tmpl = WrittenTestTemplate.objects.create(
            name="E2E Context Test", pass_percentage=50
        )
        q1 = Question.objects.get(qnum=3001)
        q2 = Question.objects.get(qnum=3002)
        tmpl.questions.add(q1, through_defaults={"order": 1})
        tmpl.questions.add(q2, through_defaults={"order": 2})
        WrittenTestAssignment.objects.create(
            template=tmpl,
            student=self.student,
            instructor=self.instructor,
            completed=True,
        )
        snapshot = build_question_snapshot(tmpl)
        attempt = WrittenTestAttempt.objects.create(
            template=tmpl,
            student=self.student,
            instructor=self.instructor,
            status=WrittenTestAttempt.STATUS_COMPLETED,
            score_percentage=100.0,
            passed=True,
            question_snapshot=snapshot,
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=q1, selected_answer="A", is_correct=True
        )
        WrittenTestAnswer.objects.create(
            attempt=attempt, question=q2, selected_answer="B", is_correct=True
        )
        return attempt

    def test_edit_linked_question_from_report_keeps_history_intact(self):
        attempt = self._seed_completed_attempt()
        report_path = reverse("knowledgetest:quiz-result", args=[attempt.pk])
        self.login(username="bankinstructor")

        self.page.goto(f"{self.live_server_url}{report_path}")
        self.page.wait_for_load_state("networkidle")
        # Clean report: no change banner yet.
        assert self.page.locator("[data-snapshot-changed-banner]").count() == 0
        assert "Alpha bank question?" in self.page.content()

        # Open the contextual editor for Q3001 and revise its text.
        self.page.click('button[data-question-editor-url*="3001/edit"]')
        self.wait_modal_open()
        # The modal shows the CURRENT bank version (textarea/TinyMCE content,
        # which text_content() would not include).
        modal_field = self.get_html_field("question_text")
        assert modal_field is not None
        assert "Alpha bank question?" in modal_field
        self.set_html_field("question_text", "Alpha bank question — REVISED?")
        with self.page.expect_navigation(timeout=15000):
            self.page.click("#questionEditorSaveBtn")
        self.page.wait_for_load_state("networkidle")

        # Back on the SAME report URL (in-place reload, no navigation away).
        assert self.page.url.endswith(report_path)

        # The historical report still shows the SNAPSHOT wording, not the
        # revision; the banner and per-question marker now appear.
        content = self.page.content()
        assert "Alpha bank question?" in content
        assert "Alpha bank question — REVISED?" not in content
        assert self.page.locator("[data-snapshot-changed-banner]").count() == 1
        assert self.page.locator('[data-question-changed="true"]').count() == 1
        # Only Q3001 is marked; Q3002's row is untouched.
        assert "Beta bank question?" in content

        # Snapshot, score and pass/fail in the database are unchanged.
        attempt.refresh_from_db()
        assert attempt.status == WrittenTestAttempt.STATUS_COMPLETED
        assert float(attempt.score_percentage) == 100.0
        assert attempt.passed is True
        snap_q1 = next(
            q for q in attempt.question_snapshot["questions"] if q["qnum"] == 3001
        )
        assert snap_q1["question_text"] == "Alpha bank question?"

    # -- 5. negative: students get nothing ---------------------------------

    def test_student_sees_no_edit_action_and_is_forbidden(self):
        attempt = self._seed_completed_attempt()
        report_path = reverse("knowledgetest:quiz-result", args=[attempt.pk])

        self.login(username="bankstudent")
        self.page.goto(f"{self.live_server_url}{report_path}")
        self.page.wait_for_load_state("networkidle")

        content = self.page.content()
        assert "Edit Question" not in content
        assert "data-question-editor-url" not in content

        # Direct hits on the bank endpoints are rejected.
        edit_resp = self.context.request.get(
            f"{self.live_server_url}{reverse('knowledgetest:question-edit', args=[3001])}"
        )
        assert edit_resp.status == 403
        bank_resp = self.context.request.get(f"{self.live_server_url}{BANK_URL_PATH}")
        assert bank_resp.status == 403

    # -- 6. TinyMCE dialogs inside the Bootstrap modal ----------------------

    def test_link_dialog_input_keeps_focus_and_accepts_typing(self):
        self.login(username="bankinstructor")
        self.open_bank()
        self.page.click(f'a[data-question-editor-url="{CREATE_URL_PATH}"]')
        self.wait_modal_open()
        self.wait_editor("question_text")

        # Open the Link dialog through the editor API — the same command the
        # toolbar button fires (TinyMCE 7 renamed it from mceInsertLink to
        # mceLink; the legacy name resolves to a core command stub that no
        # longer opens a dialog).  TinyMCE mounts dialogs under
        # ``.tox-tinymce-aux`` appended to document.body, OUTSIDE the
        # Bootstrap modal, so Bootstrap's focus trap must not fight them
        # (see the focusin exception in question-editor-modal.js).
        self.page.evaluate(
            """() => {
                const el = document.querySelector(
                    'form[data-question-form] [name="question_text"]');
                const editor = window.tinymce.get(el.id);
                editor.focus();
                editor.execCommand('mceLink');
            }"""
        )
        url_input = self.page.locator(".tox-dialog input.tox-textfield").first
        url_input.wait_for(state="visible", timeout=10000)

        # Real keyboard input: without the focusin exception, Bootstrap's
        # trap drags focus back to the modal on the first keystroke and the
        # dialog input never receives any of it.
        url_input.click()
        self.page.keyboard.type("https://example.com")
        assert url_input.input_value() == "https://example.com"
        # Focus is still inside the dialog, not pulled back to the modal.
        assert self.page.evaluate(
            """() => {
                const dialog = document.querySelector(".tox-dialog");
                return !!(dialog && dialog.contains(document.activeElement));
            }"""
        )
