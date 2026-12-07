/**
 * Shared AJAX handler for the "Report New Maintenance Issue" modal
 * (logsheet/templates/logsheet/includes/add_maintenance_issue_modal.html).
 *
 * Binds to every form[data-maintenance-issue-form] and:
 *  - submits via fetch with the X-Requested-With header, so the view
 *    answers with JSON instead of redirecting (a redirect would discard
 *    the user's entered report),
 *  - on validation failure, renders the server's error messages inline in
 *    the modal and keeps the entered report so it can be corrected
 *    without retyping it,
 *  - on success, resets and closes the modal, then either reloads the page
 *    (form with data-success-action="reload"; used by the main logsheet
 *    view so its Closeout Summary card re-renders server-side) or shows a
 *    success alert and dispatches a "m2s:maintenance-issue-submitted"
 *    event with the issue payload so the page can update its own issue
 *    list (used by the closeout page, whose main form must not reload).
 */
(function () {
    'use strict';

    function escapeHtml(value) {
        return String(value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function clearInlineErrors(form) {
        form
            .querySelectorAll('.maintenance-form-error-alert')
            .forEach(function (el) { el.remove(); });
        form
            .querySelectorAll('.invalid-feedback.maintenance-form-error')
            .forEach(function (el) { el.remove(); });
        form
            .querySelectorAll('.is-invalid.maintenance-form-error')
            .forEach(function (el) { el.classList.remove('is-invalid'); });
    }

    // Django's form.errors.get_json_data() entries are {message, code}
    // objects, not strings; tolerate plain strings too so the messages
    // render instead of showing "[object Object]".
    function errorMessage(entry) {
        if (entry && typeof entry === 'object') {
            return entry.message != null
                ? String(entry.message)
                : JSON.stringify(entry);
        }
        return String(entry);
    }

    // Render the server's validation payload (form.errors.get_json_data()):
    // { "__all__": [{"message": "...", "code": "..."}], "<field>": [...], ... }
    function renderErrors(form, errors) {
        clearInlineErrors(form);
        const nonField = [];
        const byField = {};
        Object.keys(errors || {}).forEach(function (key) {
            (errors[key] || []).forEach(function (entry) {
                const msg = errorMessage(entry);
                if (key === '__all__') {
                    nonField.push(msg);
                } else {
                    byField[key] = (byField[key] || []).concat(msg);
                }
            });
        });

        if (nonField.length) {
            const alertDiv = document.createElement('div');
            alertDiv.className = 'alert alert-danger maintenance-form-error-alert mb-3';
            alertDiv.setAttribute('role', 'alert');
            nonField.forEach(function (msg) {
                const line = document.createElement('div');
                line.textContent = msg;
                alertDiv.appendChild(line);
            });
            const body = form.closest('.modal-body');
            if (body) {
                body.insertBefore(alertDiv, body.firstChild);
            } else {
                form.insertBefore(alertDiv, form.firstChild);
            }
        }

        Object.keys(byField).forEach(function (name) {
            const control = form.querySelector('[name="' + name + '"]');
            if (!control) return;
            control.classList.add('is-invalid', 'maintenance-form-error');
            const err = document.createElement('div');
            err.className = 'invalid-feedback d-block maintenance-form-error';
            err.textContent = byField[name].join(' ');
            control.insertAdjacentElement('afterend', err);
        });
    }

    function showSuccessAlert(message) {
        const alertDiv = document.createElement('div');
        alertDiv.className = 'alert alert-success alert-dismissible fade show';
        alertDiv.setAttribute('role', 'alert');
        const icon = document.createElement('i');
        icon.className = 'bi bi-check-circle me-2';
        alertDiv.appendChild(icon);
        alertDiv.appendChild(
            document.createTextNode(message || 'Maintenance issue submitted successfully.')
        );
        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'btn-close';
        closeBtn.setAttribute('data-bs-dismiss', 'alert');
        closeBtn.setAttribute('aria-label', 'Close');
        alertDiv.appendChild(closeBtn);
        const container = document.querySelector('.container');
        if (container) {
            container.insertBefore(alertDiv, container.firstChild);
        } else {
            document.body.insertBefore(alertDiv, document.body.firstChild);
        }
    }

    function closeModal(modal) {
        if (window.bootstrap && window.bootstrap.Modal) {
            (window.bootstrap.Modal.getInstance(modal) ||
                new window.bootstrap.Modal(modal)).hide();
        }
    }

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('form[data-maintenance-issue-form]').forEach(function (form) {
            if (form.dataset.maintenanceIssueBound) return;
            form.dataset.maintenanceIssueBound = '1';

            const modal = form.closest('.modal');
            const submitBtn = form.querySelector('button[type="submit"]');
            const originalBtnText = submitBtn ? submitBtn.innerHTML : '';

            form.addEventListener('submit', function (e) {
                e.preventDefault();
                renderErrors(form, {});

                const formData = new FormData(form);
                if (submitBtn) {
                    submitBtn.disabled = true;
                    submitBtn.innerHTML =
                        '<span class="spinner-border spinner-border-sm me-2"></span>Submitting...';
                }

                fetch(form.action, {
                    method: 'POST',
                    body: formData,
                    // Don't set Content-Type - let the browser set it for FormData with boundary
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    credentials: 'same-origin' // Include cookies
                })
                    .then(function (response) {
                        return Promise.all([
                            response.ok,
                            response.json().catch(function () { return null; })
                        ]).then(function (parts) {
                            return { ok: parts[0], data: parts[1] };
                        });
                    })
                    .then(function (result) {
                        if (result.ok && result.data && result.data.success) {
                            form.reset();
                            renderErrors(form, {});
                            if (form.getAttribute('data-success-action') === 'reload') {
                                // Show the confirmation, then reload so the
                                // server-rendered issue list picks up the
                                // new entry.
                                showSuccessAlert(result.data.message);
                                closeModal(modal);
                                window.setTimeout(
                                    function () { window.location.reload(); },
                                    800
                                );
                                return;
                            }
                            showSuccessAlert(result.data.message);
                            closeModal(modal);
                            window.scrollTo({ top: 0, behavior: 'smooth' });
                            document.dispatchEvent(
                                new CustomEvent('m2s:maintenance-issue-submitted', {
                                    detail: result.data.issue || null
                                })
                            );
                        } else if (result.data && result.data.errors) {
                            // Validation failed: show the server's messages and
                            // keep the report so the user can correct it.
                            renderErrors(form, result.data.errors);
                            const first = form.querySelector(
                                '.maintenance-form-error-alert, .invalid-feedback.maintenance-form-error'
                            );
                            if (first) {
                                first.scrollIntoView({ behavior: 'smooth', block: 'center' });
                            }
                        } else {
                            throw new Error(
                                (result.data && result.data.error) ||
                                'Unknown server error'
                            );
                        }
                    })
                    .catch(function (error) {
                        console.error('Error submitting maintenance issue:', error);
                        alert('Failed to submit maintenance issue: ' +
                            (error.message || escapeHtml(String(error))));
                    })
                    .finally(function () {
                        if (submitBtn) {
                            submitBtn.disabled = false;
                            submitBtn.innerHTML = originalBtnText;
                        }
                    });
            });
        });
    });
})();
