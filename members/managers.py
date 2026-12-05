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
