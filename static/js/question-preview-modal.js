/**
 * Read-only question preview modal (issue #1223).
 *
 * Drives the question-bank preview modal:
 *   - templates/written_test/includes/question_preview_modal.html     (shell)
 *   - templates/written_test/includes/question_preview_fragment.html  (fragment)
 *
 * Host pages include the shell plus this script, then add any element with
 * data-question-preview-url="<fragment URL>" (a real <button>, so Enter and
 * Space activation is native and nothing opens on hover). Opening the modal
 * fetches the read-only fragment via AJAX and renders it in place of the
 * loading spinner.
 *
 * The modal is strictly read-only: it contains no form and offers no Save,
 * and the endpoint it fetches is GET-only, so opening or closing a preview
 * can never modify a question or its editor metadata.
 *
 * Behaviour details (per issue #1223 review):
 *   - The modal opens immediately showing a spinner; the fragment replaces
 *     it when it arrives.
 *   - A monotonic open token drops stale responses. The token is bumped on
 *     every open AND on hide.bs.modal (when dismissal *starts*), and the
 *     check happens after response.text(), immediately before any DOM
 *     insertion — success or error. A late response for a closed modal is
 *     dropped entirely and never paints into it.
 *   - fetch() follows the login redirect and reports 200 when the session
 *     has expired; response.redirected is therefore treated as a session
 *     error instead of injecting the login page.
 *   - Focus is explicitly restored to the triggering control on
 *     hidden.bs.modal (Bootstrap's focus trap is not relied on for this),
 *     and the loading shell is restored for the next open.
 */
(function () {
    'use strict';

    var MODAL_ID = 'questionPreviewModal';

    var modal = null;
    var content = null;
    var originalContentHTML = null;
    var bound = false;
    var lastTrigger = null;
    // Monotonic token identifying the current modal opening. Bumped on
    // every open and when dismissal starts; responses (success and error
    // alike) check it after reading the body and before touching the DOM.
    var openToken = 0;

    function getModal() {
        return document.getElementById(MODAL_ID);
    }

    function renderAlert(message) {
        content.innerHTML = '';
        var alertDiv = document.createElement('div');
        alertDiv.className = 'alert alert-danger m-3';
        alertDiv.setAttribute('role', 'alert');
        alertDiv.textContent = message;
        content.appendChild(alertDiv);
    }

    function openPreview(url, trigger) {
        if (!modal || !content) {
            return;
        }
        // Claim this opening: any earlier in-flight fetch becomes stale.
        var token = ++openToken;
        lastTrigger = trigger;
        content.innerHTML = originalContentHTML;
        var modalInstance = window.bootstrap.Modal.getOrCreateInstance(modal);
        modalInstance.show();
        fetch(url, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin'
        })
            .then(function (response) {
                // fetch() follows the login redirect and reports 200 when
                // the session expired: treat that as an error, not content.
                if (response.redirected) {
                    return { sessionExpired: true, html: '' };
                }
                if (!response.ok) {
                    throw new Error('HTTP ' + response.status);
                }
                return response.text().then(function (html) {
                    return { sessionExpired: false, html: html };
                });
            })
            .then(function (result) {
                // Stale-response check happens after the body has been read
                // and immediately before any insertion.
                if (token !== openToken) {
                    return;
                }
                if (result.sessionExpired) {
                    renderAlert(
                        'Your session expired. Please reload and sign in again.'
                    );
                    return;
                }
                content.innerHTML = result.html;
            })
            .catch(function (err) {
                if (token !== openToken) {
                    return;
                }
                console.error('Question preview: fragment load failed', err);
                renderAlert(
                    'Could not load the question preview. Please refresh the page and try again.'
                );
            });
    }

    function bind() {
        if (bound) {
            return;
        }
        modal = getModal();
        if (!modal) {
            return;
        }
        content = modal.querySelector('[data-question-preview-content]');
        if (!content) {
            return;
        }
        originalContentHTML = content.innerHTML;
        bound = true;

        // Openers: any element with data-question-preview-url. Click-only —
        // the trigger is a real <button>, so keyboard activation arrives
        // here as a click and nothing opens on hover.
        document.addEventListener('click', function (event) {
            var trigger = event.target.closest('[data-question-preview-url]');
            if (!trigger) {
                return;
            }
            event.preventDefault();
            openPreview(trigger.dataset.questionPreviewUrl, trigger);
        });

        // Dismissal has *started*: invalidate any in-flight fetch now so a
        // response landing during the closing animation is stale and never
        // paints into the modal.
        modal.addEventListener('hide.bs.modal', function () {
            openToken++;
        });

        // Dismissal has *completed*: restore the loading shell for the next
        // open and return focus to the control that opened the modal (do
        // not rely on the focus trap to do this).
        modal.addEventListener('hidden.bs.modal', function () {
            content.innerHTML = originalContentHTML;
            var trigger = lastTrigger;
            lastTrigger = null;
            if (trigger && document.contains(trigger)) {
                trigger.focus();
            }
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bind);
    } else {
        bind();
    }
})();
