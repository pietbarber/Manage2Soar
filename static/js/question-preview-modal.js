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
 *     dropped entirely and never paints into it. The in-flight fetch, if
 *     any, is also aborted when dismissal starts (the resulting
 *     AbortError is dropped by the same stale-token check, since the bump
 *     happens before the abort).
 *   - fetch() follows the login redirect and reports 200 when the session
 *     has expired; response.redirected is therefore treated as a session
 *     error instead of injecting the login page.
 *   - The fetch carries an AbortController timeout covering headers AND
 *     body streaming: a request that never settles shows a timeout alert
 *     instead of spinning forever.
 *   - HTTP failures are status-aware: 403 (access changed since the page
 *     loaded) and 404 (question deleted) get specific alerts; anything
 *     else (network error, 5xx) gets the generic load-failed alert.
 *   - Focus is explicitly restored to the triggering control on
 *     hidden.bs.modal (Bootstrap's focus trap is not relied on for this),
 *     and the loading shell is restored for the next open.
 */
(function () {
    'use strict';

    var MODAL_ID = 'questionPreviewModal';
    // Fragment-fetch timeout. A hung request (dead network, stalled server)
    // would otherwise leave the spinner up indefinitely.
    var FETCH_TIMEOUT_MS = 30000;

    var modal = null;
    var content = null;
    var originalContentHTML = null;
    var bound = false;
    var lastTrigger = null;
    // Monotonic token identifying the current modal opening. Bumped on
    // every open and when dismissal starts; responses (success and error
    // alike) check it after reading the body and before touching the DOM.
    var openToken = 0;
    // The current opening's fetch AbortController (null when unsupported
    // or between opens). Aborted when dismissal starts so a fetch still
    // in flight during the closing animation is cancelled, not just
    // dropped by the stale-token check.
    var activeController = null;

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
            // Defensive: bind() only wires the click handler when both
            // exist. Log so a misconfigured host page is diagnosable rather
            // than a dead button.
            console.error(
                'Question preview: modal shell unavailable; cannot open ' + url
            );
            return;
        }
        if (!window.bootstrap || !window.bootstrap.Modal) {
            console.error(
                'Question preview: Bootstrap JS is not loaded; cannot show the modal.'
            );
            return;
        }
        // Claim this opening: any earlier in-flight fetch becomes stale.
        var token = ++openToken;
        lastTrigger = trigger;
        content.innerHTML = originalContentHTML;
        var modalInstance = window.bootstrap.Modal.getOrCreateInstance(modal);
        modalInstance.show();
        // Abort the fetch if it never settles within the timeout.
        var controller =
            typeof AbortController === 'function' ? new AbortController() : null;
        activeController = controller;
        var timeoutId = window.setTimeout(function () {
            if (controller) {
                controller.abort();
            }
        }, FETCH_TIMEOUT_MS);
        fetch(url, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            signal: controller ? controller.signal : undefined
        })
            .then(function (response) {
                // fetch() follows the login redirect and reports 200 when
                // the session expired: treat that as an error, not content.
                if (response.redirected) {
                    return { sessionExpired: true, html: '' };
                }
                if (!response.ok) {
                    var err = new Error('HTTP ' + response.status);
                    err.status = response.status;
                    throw err;
                }
                return response.text().then(function (html) {
                    return { sessionExpired: false, html: html };
                });
            })
            .then(function (result) {
                // Disarm the timeout only now, once the body has been read:
                // clearing it when the headers arrived would let a response
                // whose body stalls mid-stream spin forever. Every error
                // path clears it in the catch below.
                window.clearTimeout(timeoutId);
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
                if (!result.html || !result.html.trim()) {
                    // A 200 with an empty body would blank the modal with
                    // no explanation; say so instead.
                    renderAlert(
                        'Received an empty response from the server. Please try again.'
                    );
                    return;
                }
                content.innerHTML = result.html;
            })
            .catch(function (err) {
                window.clearTimeout(timeoutId);
                if (token !== openToken) {
                    return;
                }
                console.error('Question preview: fragment load failed', err);
                if (err && err.name === 'AbortError') {
                    // The timeout fired while the modal was still open.
                    renderAlert(
                        'The question bank took too long to respond. Please try again.'
                    );
                } else if (err && err.status === 403) {
                    // The access gate rejected us: access changed since the
                    // page was loaded. Re-signing in will not restore it
                    // (this is a capability loss, not an expired session —
                    // that is the separate redirect branch above), so point
                    // at the administrator instead.
                    renderAlert(
                        'Your access to the question bank has changed. Please contact your administrator if you believe this is an error.'
                    );
                } else if (err && err.status === 404) {
                    renderAlert(
                        'This question no longer exists. The list may be out of date - please reload the page.'
                    );
                } else {
                    renderAlert(
                        'Could not load the question preview. Please refresh the page and try again.'
                    );
                }
            });
    }

    function bind() {
        if (bound) {
            return;
        }
        modal = getModal();
        if (!modal) {
            console.error(
                'Question preview: #' +
                    MODAL_ID +
                    ' not found on this page; previews are disabled.'
            );
            return;
        }
        content = modal.querySelector('[data-question-preview-content]');
        if (!content) {
            console.error(
                'Question preview: modal is missing its [data-question-preview-content] element; previews are disabled.'
            );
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
            if (activeController) {
                activeController.abort();
            }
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
