"""Who may use billing, plus the shared check for required audit text.

``has_billing_access`` passes for an authenticated user who satisfies
``members.utils.membership.is_active_member`` and is a superuser or holds
``billing.can_manage_billing``. The view
decorators, the service layers (through
``require_manual_transaction_access``), ``billing.obligations`` and the
navigation flags in ``members.context_processors`` all rely on it.
"""

from django.core.exceptions import ValidationError

from members.authorization import resolve_authorization

BILLING_PERMISSION = "billing.can_manage_billing"


def has_billing_access(actor):
    """Return whether an active club member has the billing capability."""
    return resolve_authorization(
        actor, BILLING_PERMISSION, require_active_member=True
    ).allow


def require_manual_transaction_access(actor):
    """Require the registered billing capability for staff ledger mutations."""
    if not has_billing_access(actor):
        raise ValidationError(
            "Billing management permission is required to post or reverse manual transactions."
        )


def require_audit_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"A {label} is required.")
    return value.strip()
