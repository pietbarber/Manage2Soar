"""E2E tests for the read-only question preview modal (issue #1223).

Covers the browser-side acceptance criteria:

* keyboard activation of the question-text trigger (real ``<button>``, so
  Enter works natively) opens the modal, which loads the read-only
  fragment via AJAX — full text, all choices, the correct-answer marker,
  question number and status — while keeping the modal header (title +
  Close control) in place;
* Escape dismisses the modal and focus returns to the triggering button;
* a LATE SUCCESSFUL fragment response arriving after dismissal is never
  painted: the modal stays closed and its body is dropped (the fetch is
  aborted when dismissal starts, with the JS open-token check as the
  backstop for the race where the body was fully read before dismissal);
* the JS error paths each render the user-visible alert instead of failing
  silently — an HTTP 500 response body is never painted (and content from
  an earlier successful preview does not survive the failed load), an HTTP
  403 renders the access-changed alert pointing at the administrator (not
  a sign-in prompt), a followed redirect is treated as session expiry
  without inserting the redirected page's HTML, and a rejected fetch
  (network failure) shows the same alert as an HTTP error.
"""

import time

import pytest
from django.urls import reverse

from knowledgetest.models import Question, QuestionCategory

from .conftest import DjangoPlaywrightTestCase

pytestmark = [pytest.mark.e2e, pytest.mark.django_db]

BANK_URL_PATH = reverse("knowledgetest:question-bank")


class TestQuestionPreviewE2E(DjangoPlaywrightTestCase):
    """Seeds one bank question and a bank-manager instructor."""

    QNUM = 3101

    def setUp(self):
        super().setUp()
        category = QuestionCategory.objects.create(
            code="QPV", description="E2E preview category"
        )
        Question.objects.create(
            qnum=self.QNUM,
            category=category,
            question_text="Preview modal keyboard question?",
            option_a="Preview A",
            option_b="Preview B",
            option_c="Preview C",
            option_d="Preview D",
            correct_answer="B",
        )
        self.instructor = self.create_test_member(
            username="previewinstructor", is_superuser=True, instructor=True
        )

    def open_bank(self):
        self.page.goto(f"{self.live_server_url}{BANK_URL_PATH}")
        self.page.wait_for_load_state("networkidle")

    def preview_trigger(self):
        return self.page.locator(
            f'button[data-question-preview-url*="{self.QNUM}/preview"]'
        )

    def modal_is_shown(self):
        return self.page.evaluate(
            "() => document.getElementById('questionPreviewModal')"
            ".classList.contains('show')"
        )

    def wait_modal_shown(self):
        self.page.wait_for_function(
            "() => document.getElementById('questionPreviewModal')"
            ".classList.contains('show')",
            timeout=10000,
        )

    def wait_focus_in_modal(self):
        # Bootstrap moves focus into the modal only after the fade-in
        # transition completes (the shown callback), and its Escape handler
        # listens on the modal element — so a keypress before the trap is
        # active would land outside the modal and be ignored.
        self.page.wait_for_function(
            "() => document.getElementById('questionPreviewModal')"
            ".contains(document.activeElement)",
            timeout=10000,
        )

    def wait_modal_hidden(self):
        self.page.wait_for_function(
            "() => !document.getElementById('questionPreviewModal')"
            ".classList.contains('show')",
            timeout=10000,
        )

    def recreate_context_without_service_worker(self):
        # The app registers a service worker that answers fetch events;
        # while it is active, page.route() cannot intercept the page's
        # requests. Recreate the context with the service worker blocked so
        # route interception is deterministic (same approach as
        # test_billing_flight_modal.py).
        self.page.close()
        self.context.close()
        self.context = self.browser.new_context(service_workers="block")
        self.page = self.context.new_page()

    def test_keyboard_open_escape_closes_and_focus_returns(self):
        self.login(username="previewinstructor")
        self.open_bank()

        trigger = self.preview_trigger()
        # Keyboard activation: focus the question-text button, press Enter.
        trigger.focus()
        self.page.keyboard.press("Enter")
        self.wait_modal_shown()

        # The read-only fragment loads into the body; the header (title +
        # Close control) stays in place around it.
        body = self.page.locator("#questionPreviewModal .modal-body")
        body.wait_for(state="visible", timeout=10000)
        self.page.wait_for_function(
            """() => document.querySelector('#questionPreviewModal .modal-body')
                    .textContent.includes('Preview modal keyboard question?')""",
            timeout=10000,
        )
        modal_text = self.page.locator("#questionPreviewModal").text_content() or ""
        assert f"Q{self.QNUM}" in modal_text
        assert "QPV (E2E preview category)" in modal_text
        assert "Preview A" in modal_text and "Preview D" in modal_text
        assert "✓ correct" in modal_text
        # Read-only: the modal contains no form, editable field or Save.
        assert self.page.locator("#questionPreviewModal form").count() == 0
        assert self.page.locator("#questionPreviewModal input").count() == 0
        # Header survives the fragment injection (Close control present).
        assert self.page.locator("#questionPreviewModal .modal-header").is_visible()

        # Escape dismisses; focus returns to the triggering button. The
        # focus restoration runs in hidden.bs.modal — after the fade-out,
        # once the show class is already gone — so wait for the restored
        # loading shell (written by the same handler, just before the
        # .focus() call) rather than the class change.
        self.wait_focus_in_modal()
        self.page.keyboard.press("Escape")
        self.page.wait_for_selector(
            "#questionPreviewModal [data-question-preview-loading]",
            state="attached",
            timeout=10000,
        )
        assert trigger.evaluate("el => el === document.activeElement")

    def test_late_successful_response_after_dismissal_is_dropped(self):
        self.recreate_context_without_service_worker()

        self.login(username="previewinstructor")
        self.open_bank()

        preview_path = reverse("knowledgetest:question-preview", args=[self.QNUM])
        held = []

        def hold_response(route):
            # Capture the request WITHOUT responding yet, so the fulfilment
            # below lands after the modal has been dismissed.
            held.append(route)

        self.page.route(f"{self.live_server_url}{preview_path}", hold_response)

        trigger = self.preview_trigger()
        trigger.click()
        self.wait_modal_shown()
        # Poll instead of blocking on an event: the sync Playwright API
        # dispatches route handlers through the main thread, so blocking it
        # here would deadlock the very request we are waiting for.
        deadline = time.monotonic() + 10
        while not held and time.monotonic() < deadline:
            self.page.wait_for_timeout(100)
        assert held, "preview fetch never fired"

        # Dismiss the modal while the response is still in flight.
        self.wait_focus_in_modal()
        self.page.keyboard.press("Escape")
        self.wait_modal_hidden()

        # NOW deliver a real, successful fragment body. With abort-on-hide
        # (hide.bs.modal) the fetch above is already aborted, so this
        # fulfilment lands on a cancelled request — the test verifies the
        # end-to-end contract that a late 200 body is never painted. The
        # JS open-token check remains as the backstop for the narrow race
        # where the body was fully read before dismissal began.
        held[0].fulfill(
            status=200,
            content_type="text/html",
            body="<div>LATE RESPONSE MARKER</div>",
        )

        # Give the fetch promise chain time to settle.
        self.page.wait_for_timeout(750)

        # The modal stayed closed and nothing was painted into it.
        assert not self.modal_is_shown()
        assert "LATE RESPONSE MARKER" not in self.page.content()
        # The loading shell was restored for the next open.
        assert (
            self.page.locator(
                "#questionPreviewModal [data-question-preview-loading]"
            ).count()
            == 1
        )

    def test_http_error_renders_alert_and_no_question_content(self):
        # An HTTP 500 from the fragment endpoint must surface the error
        # alert — the response body is never painted, and question content
        # from an earlier successful preview does not survive the failed
        # load. (This exercises the !response.ok -> throw -> catch branch;
        # the redirect and network-failure branches have their own tests.)
        self.recreate_context_without_service_worker()
        self.login(username="previewinstructor")
        self.open_bank()

        preview_path = reverse("knowledgetest:question-preview", args=[self.QNUM])

        # First a successful open, so the modal body holds real question
        # content that the later failed load must not leave behind.
        self.preview_trigger().click()
        self.wait_modal_shown()
        self.page.wait_for_function(
            """() => document.querySelector('#questionPreviewModal .modal-body')
                    .textContent.includes('Preview modal keyboard question?')""",
            timeout=10000,
        )
        self.wait_focus_in_modal()
        self.page.keyboard.press("Escape")
        self.wait_modal_hidden()

        # Now fail the next load with an HTTP 500 whose body must never be
        # rendered, even though the request succeeds at network level.
        self.page.route(
            f"{self.live_server_url}{preview_path}",
            lambda route: route.fulfill(
                status=500,
                content_type="text/html",
                body="<div>ERROR BODY MARKER</div>",
            ),
        )

        self.preview_trigger().click()
        self.wait_modal_shown()

        alert = self.page.locator("#questionPreviewModal .alert-danger")
        alert.wait_for(state="visible", timeout=10000)
        assert "Could not load the question preview" in (alert.text_content() or "")

        body_text = (
            self.page.locator("#questionPreviewModal .modal-body").text_content() or ""
        )
        assert "ERROR BODY MARKER" not in body_text
        # No question content at all: neither the error body nor the text
        # and choices from the earlier successful preview.
        assert "Preview modal keyboard question?" not in body_text
        assert "Preview A" not in body_text
        assert "✓ correct" not in body_text

    def test_http_403_renders_access_changed_alert(self):
        # A 403 from the fragment endpoint means the capability gate
        # rejected the request (access changed since the page loaded).
        # Re-signing in would not restore access — this is a capability
        # loss, not an expired session — so the alert must point at the
        # administrator, and the 403 response body is never painted.
        self.recreate_context_without_service_worker()
        self.login(username="previewinstructor")
        self.open_bank()

        preview_path = reverse("knowledgetest:question-preview", args=[self.QNUM])
        self.page.route(
            f"{self.live_server_url}{preview_path}",
            lambda route: route.fulfill(
                status=403,
                content_type="text/html",
                body="<div>FORBIDDEN BODY MARKER</div>",
            ),
        )

        self.preview_trigger().click()
        self.wait_modal_shown()

        alert = self.page.locator("#questionPreviewModal .alert-danger")
        alert.wait_for(state="visible", timeout=10000)
        alert_text = alert.text_content() or ""
        assert "access to the question bank has changed" in alert_text
        # The old copy ("Please reload and sign in again") must be gone:
        # signing in again does not restore a lost capability.
        assert "sign in again" not in alert_text

        body_text = (
            self.page.locator("#questionPreviewModal .modal-body").text_content() or ""
        )
        assert "FORBIDDEN BODY MARKER" not in body_text
        assert "Preview modal keyboard question?" not in body_text

    def test_redirect_is_treated_as_session_expiry(self):
        # fetch() follows redirects and reports 200, so a redirect to the
        # login page (expired session) must be detected via
        # response.redirected and shown as the sign-in alert — the
        # redirected page's HTML must never be inserted as question
        # content. Uses a controlled stand-in for the login page so the
        # marker assertion is deterministic.
        self.recreate_context_without_service_worker()
        self.login(username="previewinstructor")
        self.open_bank()

        preview_path = reverse("knowledgetest:question-preview", args=[self.QNUM])
        signin_url = f"{self.live_server_url}/preview-e2e-signin-stand-in/"
        self.page.route(
            f"{self.live_server_url}{preview_path}",
            lambda route: route.fulfill(status=302, headers={"Location": signin_url}),
        )
        self.page.route(
            signin_url,
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body="<html><body>SIGNIN PAGE MARKER</body></html>",
            ),
        )

        self.preview_trigger().click()
        self.wait_modal_shown()

        alert = self.page.locator("#questionPreviewModal .alert-danger")
        alert.wait_for(state="visible", timeout=10000)
        assert "session expired" in (alert.text_content() or "")

        # The login-page HTML followed by the redirect is not question
        # content and must not be painted anywhere in the modal.
        modal_text = self.page.locator("#questionPreviewModal").text_content() or ""
        assert "SIGNIN PAGE MARKER" not in modal_text

    def test_network_failure_renders_alert(self):
        # A rejected fetch (server unreachable) hits the catch branch
        # directly — distinct from the HTTP 500 test, where fetch resolves
        # and the !response.ok check throws. The alert must replace the
        # spinner instead of leaving it spinning forever.
        self.recreate_context_without_service_worker()
        self.login(username="previewinstructor")
        self.open_bank()

        preview_path = reverse("knowledgetest:question-preview", args=[self.QNUM])
        self.page.route(
            f"{self.live_server_url}{preview_path}",
            lambda route: route.abort("connectionfailed"),
        )

        self.preview_trigger().click()
        self.wait_modal_shown()

        alert = self.page.locator("#questionPreviewModal .alert-danger")
        alert.wait_for(state="visible", timeout=10000)
        assert "Could not load the question preview" in (alert.text_content() or "")
        # The loading spinner was replaced by the alert.
        assert (
            self.page.locator(
                "#questionPreviewModal [data-question-preview-loading]"
            ).count()
            == 0
        )
