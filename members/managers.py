"""Manager for the ``Member`` model.

``normalize_email`` on ``MemberManager`` delegates to the function of the same
name in ``members.email_identity``, which strips surrounding whitespace and
otherwise keeps the address as typed, in place of Django's default. A migration
refers to this class by import path, so keep the module and class names stable.
"""

from django.contrib.auth.models import UserManager

from .email_identity import normalize_email


class MemberManager(UserManager):
    """Preserve email spelling; the database defines case-insensitive identity.

    Python lower() can disagree with PostgreSQL for Unicode domains. Keep this
    manager available for historical migrations.
    """

    @classmethod
    def normalize_email(cls, email):
        return normalize_email(email)
