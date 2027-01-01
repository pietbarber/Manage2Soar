"""Tests for the "Manage newsletters" entry on the CMS page edit screen.

The link appears only when the edited page anchors a newsletter publication
AND the user passes the narrow ``can_manage_newsletters`` check. General CMS
edit rights grant nothing: directors and secretaries editing the page through
legacy officer access must not see it (issue #1235, PR 3/5).

Fixtures are defined locally (not in a conftest) so the newsletters-app
membership plumbing does not leak into the rest of the CMS suite.
"""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from cms.models import Page, PageMemberPermission
from members.utils.membership import clear_active_membership_statuses_cache
from newsletters.models import NewsletterPublication
from siteconfig.models import MembershipStatus

pytestmark = pytest.mark.django_db

User = get_user_model()
ACTIVE_MEMBERSHIP_STATUS = "CMS NL Link Test Member"
MANAGE_LINK_TEXT = "Manage newsletters"


@pytest.fixture(autouse=True)
def active_membership(db):
    """Active membership status + cache reset (see newsletters/tests/conftest.py)."""
    MembershipStatus.objects.update_or_create(
        name=ACTIVE_MEMBERSHIP_STATUS, defaults={"is_active": True}
    )
    clear_active_membership_statuses_cache()
    yield ACTIVE_MEMBERSHIP_STATUS
    clear_active_membership_statuses_cache()


@pytest.fixture
def make_member(active_membership):
    """Factory creating active members; officer flags pass through as kwargs."""

    def _make(username, **kwargs):
        kwargs.setdefault("membership_status", active_membership)
        user = User.objects.create_user(username=username, **kwargs)
        user.refresh_from_db()
        return user

    return _make


@pytest.fixture
def anchored(db):
    """A CMS page with an enabled newsletter publication anchored to it."""
    page = Page.objects.create(title="Newsletter HQ", slug="nl-edit-link")
    publication = NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )
    return page, publication


class TestNewsletterManageLink:
    def test_designated_editor_sees_the_link(self, client, make_member, anchored):
        page, publication = anchored
        editor = make_member("nl-link-editor")
        PageMemberPermission.objects.create(page=page, member=editor)
        client.force_login(editor)

        response = client.get(reverse("cms:edit_page", args=[page.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert MANAGE_LINK_TEXT in content
        assert (
            reverse("newsletters:manage_issue_list", args=[publication.pk]) in content
        )

    @pytest.mark.parametrize("flag", ["director", "secretary"])
    def test_officers_editing_the_page_do_not_see_the_link(
        self, client, make_member, anchored, flag
    ):
        # The deliberate divergence: the officer can edit the anchor page
        # through legacy CMS rights but gains no newsletter management entry.
        page, _publication = anchored
        officer = make_member(f"nl-link-{flag}")
        setattr(officer, flag, True)
        officer.save()
        officer._sync_groups()
        client.force_login(officer)

        response = client.get(reverse("cms:edit_page", args=[page.pk]))
        assert response.status_code == 200
        assert page.can_user_edit(officer)
        assert MANAGE_LINK_TEXT not in response.content.decode()

    def test_webmaster_on_unanchored_page_sees_no_link(self, client, make_member):
        page = Page.objects.create(title="Club Info", slug="nl-no-anchor")
        webmaster = make_member("nl-link-webmaster")
        webmaster.webmaster = True
        webmaster.save()
        webmaster._sync_groups()
        client.force_login(webmaster)

        response = client.get(reverse("cms:edit_page", args=[page.pk]))
        assert response.status_code == 200
        assert MANAGE_LINK_TEXT not in response.content.decode()

    def test_ordinary_member_cannot_reach_the_edit_screen(
        self, client, make_member, anchored
    ):
        page, _publication = anchored
        member = make_member("nl-link-regular")
        client.force_login(member)

        response = client.get(reverse("cms:edit_page", args=[page.pk]))
        assert response.status_code == 403
