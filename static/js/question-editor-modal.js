/**
 * Question editor modal (issue #1193).
 *
 * Drives the reusable question-bank editor modal:
 *   - templates/written_test/includes/question_edit_modal.html (shell)
 *   - templates/written_test/includes/question_edit_form.html  (fragment)
 *
 * Host pages include the shell plus this script, then add any element with
 * data-question-editor-url="<fragment URL>" (a link or button). Opening the
 * modal fetches the fragment via AJAX, injects it, loads the fragment's
 * TinyMCE script tags (scripts injected via innerHTML never execute, and
 * init_tinymce.js only initialises at DOM ready, so editors are
 * initialised manually here), and submits the form via fetch.
 *
 * Validation errors — including the 409 stale-edit conflict — render inline
 * in the same payload format as the logsheet maintenance-issue modal
 * ({field|__all__: [{message, code}]}). Success with
 * data-success-action="reload" reloads the page after a short delay.
 *
 * The retire/reactivate toggle in the fragment is a plain POST form and is
 * deliberately left to normal navigation.
 */
(function () {
    'use strict';

    var ERROR_CLASS = 'question-editor-error';
    var MODAL_ID = 'questionEditorModal';

    var modal = null;
    var content = null;
    var originalContentHTML = null;
    var bound = false;
    // Monotonic token identifying the current editor opening.  Fragment
    // fetches, their error paths, and the deferred script-initialisation
    // callback all check it, so a response that lands after the modal was
    // closed or reopened for a different question is ignored instead of
    // being injected into the wrong question's form.
    var openToken = 0;

    function getModal() {
        return document.getElementById(MODAL_ID);
    }

    // ------------------------------------------------------------------
    // Error rendering (same conventions as maintenance-issue-modal.js)
    // ------------------------------------------------------------------

    function errorMessage(entry) {
        if (typeof entry === 'string') {
            return entry;
        }
        if (entry && typeof entry.message === 'string') {
            return entry.message;
        }
        return String(entry);
    }

    function clearInlineErrors() {
        if (!content) {
            return;
        }
        content.querySelectorAll('.' + ERROR_CLASS).forEach(function (el) {
            el.remove();
        });
        content.querySelectorAll('.is-invalid').forEach(function (el) {
            el.classList.remove('is-invalid');
        });
    }

    function renderErrors(errors) {
        clearInlineErrors();
        var form = content.querySelector('form[data-question-form]');
        if (!form) {
            return;
        }
        var body = form.closest('.modal-body') || form;
        var allMessages = [];

        Object.keys(errors || {}).forEach(function (name) {
            var entries = errors[name] || [];
            if (name === '__all__') {
                entries.forEach(function (entry) {
                    allMessages.push({ message: errorMessage(entry), code: entry && entry.code });
                });
                return;
            }
            var control = form.querySelector('[name="' + name + '"]');
            if (control) {
                control.classList.add('is-invalid');
            }
            entries.forEach(function (entry) {
                var feedback = document.createElement('div');
                feedback.className = 'invalid-feedback d-block ' + ERROR_CLASS;
                feedback.textContent = errorMessage(entry);
                if (control && control.parentNode) {
                    control.parentNode.insertBefore(feedback, control.nextSibling);
                } else {
                    body.appendChild(feedback);
                }
            });
        });

        if (allMessages.length) {
            var alertDiv = document.createElement('div');
            alertDiv.className = 'alert alert-danger alert-dismissible py-2 px-3 ' + ERROR_CLASS;
            alertDiv.setAttribute('role', 'alert');
            allMessages.forEach(function (item) {
                var line = document.createElement('div');
                line.textContent = item.message;
                alertDiv.appendChild(line);
            });
            if (allMessages.some(function (item) { return item.code === 'stale-edit'; })) {
                var reloadBtn = document.createElement('button');
                reloadBtn.type = 'button';
                reloadBtn.className = 'btn btn-sm btn-outline-danger mt-2';
                reloadBtn.textContent = '🔄 Reload and re-apply';
                reloadBtn.addEventListener('click', function () {
                    window.location.reload();
                });
                alertDiv.appendChild(reloadBtn);
            }
            var dismissBtn = document.createElement('button');
            dismissBtn.type = 'button';
            dismissBtn.className = 'btn-close';
            dismissBtn.setAttribute('data-bs-dismiss', 'alert');
            dismissBtn.setAttribute('aria-label', 'Close');
            alertDiv.appendChild(dismissBtn);
            body.insertBefore(alertDiv, body.firstChild);
        }
    }

    // ------------------------------------------------------------------
    // TinyMCE handling for dynamically injected editors
    // ------------------------------------------------------------------

    function isScriptLoaded(src) {
        try {
            var resolved = new URL(src, window.location.href).pathname;
            return Array.prototype.some.call(document.querySelectorAll('script[src]'), function (el) {
                try {
                    return new URL(el.src, window.location.href).pathname === resolved;
                } catch (e) {
                    return false;
                }
            });
        } catch (e) {
            return false;
        }
    }

    function loadScriptsSequentially(scripts, done) {
        if (!scripts.length) {
            done();
            return;
        }
        var script = document.createElement('script');
        script.src = scripts[0];
        script.onload = function () {
            loadScriptsSequentially(scripts.slice(1), done);
        };
        script.onerror = function () {
            console.error('Question editor: failed to load script', scripts[0]);
            loadScriptsSequentially(scripts.slice(1), done);
        };
        document.body.appendChild(script);
    }

    // Replicates django_tinymce/init_tinymce.js for editors injected after
    // DOM ready: parse the widget's data-mce-conf, target the element, and
    // skip anything already initialised. TINYMCE_DEFAULT_CONFIG carries no
    // function-valued callbacks, so the parsed JSON is the whole config.
    function initEditorsIn(container) {
        if (!window.tinymce || typeof window.tinymce.init !== 'function') {
            console.error('Question editor: TinyMCE library unavailable; editors not initialised.');
            return;
        }
        container.querySelectorAll('textarea.tinymce').forEach(function (el) {
            if (window.tinymce.get(el.id)) {
                return;
            }
            var conf = {};
            try {
                conf = JSON.parse(el.dataset.mceConf || '{}');
            } catch (e) {
                console.error('Question editor: could not parse mce-conf for', el.id, e);
            }
            if (!('selector' in conf)) {
                conf.target = el;
            }
            window.tinymce.init(conf);
        });
    }

    function destroyEditorsIn(container) {
        if (!window.tinymce || typeof window.tinymce.remove !== 'function') {
            return;
        }
        container.querySelectorAll('textarea.tinymce').forEach(function (el) {
            var editor = window.tinymce.get(el.id);
            if (editor) {
                window.tinymce.remove(editor);
            }
        });
    }

    // ------------------------------------------------------------------
    // Fragment injection
    // ------------------------------------------------------------------

    function injectFragment(html, token) {
        var template = document.createElement('template');
        template.innerHTML = html;

        // Script tags injected via innerHTML never execute, so collect the
        // srcs and load them explicitly. init_tinymce.js is skipped: its
        // ready()-gated one-time init races our manual pass; we initialise
        // the injected editors ourselves instead.
        var scriptSrcs = [];
        template.content.querySelectorAll('script').forEach(function (el) {
            var src = el.getAttribute('src');
            el.remove();
            if (!src || /init_tinymce/.test(src)) {
                return;
            }
            if (!isScriptLoaded(src)) {
                scriptSrcs.push(src);
            }
        });

        content.innerHTML = '';
        content.appendChild(template.content.cloneNode(true));

        loadScriptsSequentially(scriptSrcs, function () {
            // Script loading is asynchronous: the modal may have been
            // closed or reopened for another question in the meantime.
            if (token !== openToken) {
                return;
            }
            initEditorsIn(content);
        });
    }

    // ------------------------------------------------------------------
    // Open / submit / close
    // ------------------------------------------------------------------

    function openEditor(url) {
        if (!modal || !content) {
            return;
        }
        // Claim this opening: any earlier in-flight fetch becomes stale.
        var token = ++openToken;
        content.innerHTML = originalContentHTML;
        var modalInstance = window.bootstrap.Modal.getOrCreateInstance(modal);
        modalInstance.show();
        fetch(url, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin'
        })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error('HTTP ' + response.status);
                }
                return response.text();
            })
            .then(function (html) {
                // Ignore stale responses: the modal was closed or reopened
                // for a different question while this fetch was in flight.
                if (token !== openToken) {
                    return;
                }
                injectFragment(html, token);
            })
            .catch(function (err) {
                if (token !== openToken) {
                    return;
                }
                console.error('Question editor: fragment load failed', err);
                content.innerHTML = '';
                var alertDiv = document.createElement('div');
                alertDiv.className = 'alert alert-danger m-3';
                alertDiv.textContent =
                    'Could not load the question editor. Please refresh the page and try again.';
                content.appendChild(alertDiv);
            });
    }

    function submitForm(form) {
        clearInlineErrors();

        // Capture the token for this editor opening.  If the modal is closed
        // or reopened for a different question while the save is in flight,
        // the response — success, field errors, or the deferred reload —
        // must not touch the new form; the token checks below drop it.
        var token = openToken;

        // TinyMCE only syncs editor content into its textarea on a regular
        // form submission; triggerSave() keeps the FormData current.
        if (window.tinymce && typeof window.tinymce.triggerSave === 'function') {
            window.tinymce.triggerSave();
        }

        var submitBtn = content.querySelector('#questionEditorSaveBtn') ||
            form.querySelector('button[type="submit"]');
        var originalLabel = submitBtn ? submitBtn.innerHTML : '';
        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.textContent = 'Saving…';
        }

        var body = form.closest('.modal-body') || form;
        fetch(form.action, {
            method: 'POST',
            body: new FormData(form),
            credentials: 'same-origin',
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
            .then(function (response) {
                return response
                    .json()
                    .catch(function () {
                        return {};
                    })
                    .then(function (data) {
                        return { ok: response.ok, status: response.status, data: data };
                    });
            })
            .then(function (result) {
                if (token !== openToken) {
                    return;
                }
                if (result.ok && result.data && result.data.success) {
                    var alertDiv = document.createElement('div');
                    alertDiv.className = 'alert alert-success alert-dismissible py-2 px-3';
                    alertDiv.setAttribute('role', 'alert');
                    alertDiv.textContent = result.data.message || 'Saved.';
                    var dismissBtn = document.createElement('button');
                    dismissBtn.type = 'button';
                    dismissBtn.className = 'btn-close';
                    dismissBtn.setAttribute('data-bs-dismiss', 'alert');
                    dismissBtn.setAttribute('aria-label', 'Close');
                    alertDiv.appendChild(dismissBtn);
                    body.insertBefore(alertDiv, body.firstChild);
                    if (form.dataset.successAction === 'reload') {
                        setTimeout(function () {
                            // The modal may have been closed or reopened in
                            // the meantime; reloading would then discard the
                            // wrong page's unsaved input.
                            if (token !== openToken) {
                                return;
                            }
                            window.location.reload();
                        }, 800);
                        return;
                    }
                } else {
                    var fieldErrors = (result.data && result.data.errors) || {};
                    if (Object.keys(fieldErrors).length) {
                        renderErrors(fieldErrors);
                    } else {
                        // Non-JSON failure body (e.g. an HTML CSRF 403 page
                        // parses to {}): show a generic failure instead of
                        // silently re-enabling Save with nothing displayed.
                        var failDiv = document.createElement('div');
                        failDiv.className = 'alert alert-danger py-2 px-3 ' + ERROR_CLASS;
                        failDiv.setAttribute('role', 'alert');
                        failDiv.textContent =
                            'Saving failed' +
                            (result.status ? ' (HTTP ' + result.status + ')' : '') +
                            '. The server returned an unexpected response. ' +
                            'Please reload the page and try again.';
                        body.insertBefore(failDiv, body.firstChild);
                    }
                }
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = originalLabel;
                }
            })
            .catch(function (err) {
                if (token !== openToken) {
                    return;
                }
                console.error('Question editor: save failed', err);
                var alertDiv = document.createElement('div');
                alertDiv.className = 'alert alert-danger py-2 px-3 ' + ERROR_CLASS;
                alertDiv.setAttribute('role', 'alert');
                alertDiv.textContent = 'Saving failed. Please check your connection and try again.';
                body.insertBefore(alertDiv, body.firstChild);
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = originalLabel;
                }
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
        content = modal.querySelector('[data-question-modal-content]');
        if (!content) {
            return;
        }
        originalContentHTML = content.innerHTML;
        bound = true;

        // Let TinyMCE dialogs work inside the Bootstrap modal.
        // Bootstrap's FocusTrap listens for focusin on `document` and pulls
        // focus back to the modal whenever the target falls outside it —
        // including TinyMCE's Link/Image/Media/Code dialogs, which mount
        // under `.tox-tinymce-aux` appended to document.body.  Stopping
        // propagation here (our listener is registered at page load, before
        // the trap's listener registers when the modal opens) is the
        // documented TinyMCE/Bootstrap integration:
        // https://www.tiny.cloud/docs/tinymce/latest/bootstrap-zip/
        document.addEventListener('focusin', function (event) {
            if (
                event.target.closest &&
                event.target.closest(
                    '.tox-tinymce, .tox-tinymce-aux, .moxman-window, .tam-assetmanager-root'
                ) !== null
            ) {
                event.stopImmediatePropagation();
            }
        });

        // Openers: any element with data-question-editor-url.
        document.addEventListener('click', function (event) {
            var trigger = event.target.closest('[data-question-editor-url]');
            if (!trigger) {
                return;
            }
            event.preventDefault();
            openEditor(trigger.dataset.questionEditorUrl);
        });

        // Submissions: delegated, because the form is injected dynamically.
        // Forms without data-question-form (the retire toggle) submit normally.
        modal.addEventListener('submit', function (event) {
            var form = event.target.closest('form[data-question-form]');
            if (!form) {
                return;
            }
            event.preventDefault();
            submitForm(form);
        });

        // Tear down editors and restore the loading shell for the next open.
        // Bump the open token so any in-flight fragment fetch (and its
        // deferred script callbacks) is ignored.
        modal.addEventListener('hidden.bs.modal', function () {
            openToken++;
            destroyEditorsIn(content);
            content.innerHTML = originalContentHTML;
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bind);
    } else {
        bind();
    }
})();
