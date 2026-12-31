"""Authorization helpers for CMS page capabilities."""

from members.authorization import resolve_authorization
from members.role_definitions import LEGACY_SYNC_ROLES, OPERATIONAL_ACCESS_FLAGS

CMS_VIEW_PERMISSION = "cms.view_page"
CMS_EDIT_PERMISSION = "cms.change_page"

# Stored restriction values predate Groups. Resolve mapped values through
# stable metadata keys so renaming a Group does not change page access.
PAGE_ROLE_KEYS = {role.legacy_flag: role.key for role in LEGACY_SYNC_ROLES}
PAGE_ROLE_KEYS.update({flag: key for key, flag in OPERATIONAL_ACCESS_FLAGS.items()})


def matches_page_roles(user, required_roles):
    keys = {PAGE_ROLE_KEYS[role] for role in required_roles if role in PAGE_ROLE_KEYS}
    preview_key = getattr(user, "_role_preview_role_key", None)
    if preview_key is not None:
        return preview_key in keys
    return bool(keys and user.groups.filter(role_metadata__key__in=keys).exists())


def has_cms_view_access(user):
    """Return whether *user* has the global CMS page view capability."""
    return resolve_authorization(
        user, CMS_VIEW_PERMISSION, require_active_member=True
    ).allow


def has_cms_edit_access(user):
    """Return whether *user* has global CMS page edit capability."""
    return resolve_authorization(
        user, CMS_EDIT_PERMISSION, require_active_member=True
    ).allow


def can_create_in_directory(user, parent_page=None):
    """
    Check if user can create pages in a directory (uses parent page EDIT permissions).

    Note: Members with EDIT permission on a public parent page can create child pages
    under it. The is_public flag controls VIEW access, not EDIT/create access.
    """
    if user is None or not user.is_authenticated:
        return False

    # Top-level creation requires its own permission.
    if not parent_page:
        return user.has_perm("cms.can_create_root_page")

    # User needs EDIT permission on parent to create children
    # This checks member permissions for both public and private pages
    return parent_page.can_user_edit(user)


def can_move_page(user, source, destination):
    """Moving a page changes inherited restrictions for its entire subtree."""
    return can_create_in_directory(user, source) and can_create_in_directory(
        user, destination
    )
