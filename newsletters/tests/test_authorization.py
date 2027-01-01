"""Authorization tests for the newsletter helpers (issue #1235).

The access matrix is the security contract of the feature: newsletter
management is available ONLY to superusers, webmasters, and explicit
``PageMemberPermission`` editors. Directors, secretaries, and global
``cms.change_page`` holders must be denied even though they can edit other
CMS pages.
"""

import pytest
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType

from cms.models import Page, PageMemberPermission, PageRolePermission
from newsletters.authorization import (
    can_access_publication,
    can_configure_newsletters,
    can_manage_newsletters,
)
from newsletters.models import NewsletterPublication

pytestmark = pytest.mark.django_db


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter", slug="newsletter-auth")
    return NewsletterPublication.objects.create(page=page, enabled=True)


@pytest.fixture
def users(make_member, publication):
    """Build the full cast: editor, director, secretary, global-CMS member."""
    result = {
        "editor": make_member("nl-editor"),
        "director": make_member("nl-director"),
        "secretary": make_member("nl-secretary"),
        "global_cms": make_member("nl-global-cms"),
        "regular": make_member("nl-regular"),
        "webmaster": make_member("nl-webmaster"),
        "superuser": make_member("nl-super", is_superuser=True),
    }
    result["director"].director = True
    result["director"].save()
    result["secretary"].secretary = True
    result["secretary"].save()
    result["webmaster"].webmaster = True
    result["webmaster"].save()

    # Per-page newsletter editor designation (the only member-level grant).
    PageMemberPermission.objects.create(page=publication.page, member=result["editor"])

    # Global cms.change_page holder: can edit every CMS page, gains nothing here.
    result["global_cms"].user_permissions.add(
        Permission.objects.get(
            content_type=ContentType.objects.get_for_model(Page),
            codename="change_page",
        )
    )
    return result


class TestCanManageNewsletters:
    @pytest.mark.parametrize("role", ["superuser", "webmaster", "editor"])
    def test_granted_to_explicit_grantees(self, users, publication, role):
        assert can_manage_newsletters(users[role], publication)

    @pytest.mark.parametrize("role", ["director", "secretary", "global_cms", "regular"])
    def test_denied_for_officers_and_members_without_designation(
        self, users, publication, role
    ):
        assert not can_manage_newsletters(users[role], publication)

    def test_denied_for_anonymous(self, publication):
        assert not can_manage_newsletters(AnonymousUser(), publication)

    def test_denied_for_none(self, publication):
        assert not can_manage_newsletters(None, publication)

    def test_denied_for_inactive_member(self, users, publication):
        users["editor"].is_active = False
        assert not can_manage_newsletters(users["editor"], publication)

    def test_designation_revocation_takes_effect_immediately(self, users, publication):
        PageMemberPermission.objects.filter(page=publication.page).delete()
        assert not can_manage_newsletters(users["editor"], publication)

    def test_director_restricted_page_grants_nothing(self, users, db):
        # A director restricted-page grant (role permission) must not leak
        # into newsletter management, which never consults can_user_edit --
        # even though the director can view the restricted page itself.
        page = Page.objects.create(title="Board NL", slug="board-nl", is_public=False)
        PageRolePermission.objects.create(page=page, role_name="director")
        pub = NewsletterPublication.objects.create(page=page)
        assert not can_manage_newsletters(users["director"], pub)


class TestCanConfigureNewsletters:
    @pytest.mark.parametrize("role", ["superuser", "webmaster"])
    def test_granted_to_webmaster_level(self, users, role):
        assert can_configure_newsletters(users[role])

    @pytest.mark.parametrize(
        "role", ["editor", "director", "secretary", "global_cms", "regular"]
    )
    def test_denied_for_editors_and_officers(self, users, role):
        assert not can_configure_newsletters(users[role])

    def test_denied_for_anonymous(self):
        assert not can_configure_newsletters(AnonymousUser())

    def test_denied_for_inactive_member(self, users):
        users["webmaster"].is_active = False
        assert not can_configure_newsletters(users["webmaster"])


class TestCanAccessPublication:
    def test_public_publication_visible_to_anonymous(self, publication):
        # request=None: can_user_access treats a missing request as non-kiosk.
        assert can_access_publication(AnonymousUser(), None, publication)

    def test_restricted_publication_denied_to_anonymous(self, make_member):
        page = Page.objects.create(title="Secret NL", slug="secret-nl", is_public=False)
        pub = NewsletterPublication.objects.create(page=page)
        assert not can_access_publication(AnonymousUser(), None, pub)
        assert can_access_publication(make_member("viewer"), None, pub)

    def test_ancestor_chain_denial(self, make_member):
        # A public child page under a director-restricted parent must not
        # expose its newsletter: the ancestor chain is checked in full.
        parent = Page.objects.create(title="Parent", slug="nl-parent", is_public=False)
        PageRolePermission.objects.create(page=parent, role_name="director")
        child = Page.objects.create(title="Child", slug="nl-child", parent=parent)
        pub = NewsletterPublication.objects.create(page=child)

        assert not can_access_publication(make_member("viewer"), None, pub)
        director = make_member("nl-dir2")
        director.director = True
        director.save()
        director._sync_groups()
        assert can_access_publication(director, None, pub)

    def test_editor_retains_view_access(self, users, make_member, publication):
        # Private page restricted to instructors: the designated newsletter
        # editor keeps editor-implied view access, an ordinary member does not.
        page = publication.page
        page.is_public = False
        page.save()
        PageRolePermission.objects.create(page=page, role_name="instructor")
        assert can_access_publication(users["editor"], None, publication)
        assert not can_access_publication(make_member("regular2"), None, publication)
