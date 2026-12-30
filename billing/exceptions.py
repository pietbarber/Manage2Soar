"""Billing exceptions that callers may want to tell apart.

All subclass ``ValidationError``, so code that catches ``ValidationError``
around a billing call handles them too.
"""

from django.core.exceptions import ValidationError


class BillingDisabledError(ValidationError):
    """Raised when a disabled site attempts to mutate its billing ledger."""


class ClubAccountingDisabledError(ValidationError):
    """Raised when club books are posted to while club accounting is off."""


class OverdrawNotConfirmed(ValidationError):
    """Raised when a reimbursement would leave the member owing the club.

    ``post_member_reimbursement`` raises it, under the books lock, unless the
    treasurer confirmed this exact projected balance. ``balance_before`` and
    ``balance_after`` are the member's balances as read under that lock
    (positive means they owe the club), so a form can show a fresh warning.
    """

    def __init__(self, *, member, amount, balance_before, balance_after):
        self.member = member
        self.amount = amount
        self.balance_before = balance_before
        self.balance_after = balance_after
        super().__init__(
            "This reimbursement leaves the member owing the club; confirm it first."
        )
