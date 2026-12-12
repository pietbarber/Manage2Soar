"""Authorization helpers for written-test administration."""

from members.authorization import has_webmaster_compatibility_access
from members.role_preview import has_preview_group
from members.utils.membership import is_active_member


def has_written_test_admin_access(user, *, allow_cfi=True):
    """Return whether *user* may administer written-test presets."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not is_active_member(user):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm("knowledgetest.can_manage_test_presets")
        or has_webmaster_compatibility_access(user)
        or (allow_cfi and has_preview_group(user, "Chief Flight Instructor"))
    )


def has_written_test_delete_access(user):
    """Return whether *user* may delete written-test presets."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not is_active_member(user):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm("knowledgetest.can_delete_test_presets")
        or has_webmaster_compatibility_access(user)
    )


def has_question_bank_management_access(user):
    """Return whether *user* may manage the question bank (issue #1193).

    Deliberately stricter than :func:`has_written_test_admin_access`:

    - ``is_staff`` alone does **not** confer access (unlike the transitional
      ``_has_written_test_capability`` path in views); the question bank is a
      member-facing interface gated on the explicit
      ``knowledgetest.can_manage_question_bank`` capability.
    - The Chief Flight Instructor role-preview group does **not** confer
      access either — previews are read-only.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not is_active_member(user):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm("knowledgetest.can_manage_question_bank")
        or has_webmaster_compatibility_access(user)
    )
