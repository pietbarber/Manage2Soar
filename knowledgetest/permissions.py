"""Authorization helpers for written-test administration."""

from members.utils.membership import is_active_member


def has_written_test_admin_access(user):
    """Return whether *user* may administer written-test presets."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not is_active_member(user):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm("knowledgetest.can_manage_test_presets")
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
    )


def has_question_bank_management_access(user):
    """Return whether *user* may manage the question bank (issue #1193)."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not is_active_member(user):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm("knowledgetest.can_manage_question_bank")
    )
