"""Newsletter-specific authorization helpers (issue #1235).

Newsletter editorial access is deliberately NARROWER than general CMS edit
access. ``Page.can_user_edit()`` implicitly grants edit rights to directors,
secretaries, global ``cms.change_page`` holders, and other legacy officer
flags; none of those confer newsletter management rights here. The only
people who may manage a newsletter are:

- superusers,
- webmasters (``members.authorization.has_webmaster_compatibility_access``),
- users explicitly designated as editors via ``PageMemberPermission`` on the
  publication's anchor page.

Every newsletter write path (management views, upload, replacement,
publish/unpublish, reorder) must gate on ``can_manage_newsletters``; the
configuration UI additionally requires ``can_configure_newsletters``
(webmaster/superuser only -- designated editors cannot change publication
configuration or audience). Reader access reuses the CMS page access model
(``Page.can_user_access``) across the full ancestor chain.

Do not "simplify" these helpers to delegate to ``can_user_edit`` or
``has_legacy_cms_officer_access``; that would silently widen newsletter
access to club officers who were never granted it.
"""

from members.authorization import has_webmaster_compatibility_access
from members.utils import is_active_member


def can_manage_newsletters(user, publication) -> bool:
    """Return True if ``user`` may manage issues of ``publication``.

    Grants access only to superusers, webmasters, and explicit
    ``PageMemberPermission`` editors of the publication's anchor page.
    Directors, secretaries, and global CMS edit permission holders are
    intentionally excluded. Anonymous and inactive members are always
    denied (superusers are exempted from the membership check by
    ``is_active_member``).
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not is_active_member(user):
        return False
    if user.is_superuser:
        return True
    if has_webmaster_compatibility_access(user):
        return True
    # Explicit per-page editor designation is the only member-level grant.
    return publication.page.has_member_permission(user)


def can_configure_newsletters(user) -> bool:
    """Return True if ``user`` may change publication configuration.

    Restricted to superusers and webmasters: designated newsletter editors
    cannot change the anchor page, audience, enabled flag, or other
    configuration (issue #1235 revision decision).
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not is_active_member(user):
        return False
    return user.is_superuser or has_webmaster_compatibility_access(user)


def can_access_publication(user, request, publication) -> bool:
    """Return True if ``user`` may view the publication and its issues.

    Mirrors the ``cms_page`` view's ancestor-chain walk: the anchor page
    *and every ancestor* must grant view access, so a newsletter cannot be
    exposed under a private or role-restricted parent it would otherwise
    bypass. Editors retain editor-implied view access via
    ``Page.can_user_access``.
    """
    page = publication.page
    chain = []
    node = page
    while node is not None:
        chain.append(node)
        node = node.parent
    return all(ancestor.can_user_access(user, request) for ancestor in chain)
