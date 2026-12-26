"""Reader-view tests for the newsletter app (issue #1235, PR 2/5).

Covers the access matrix (public/private pages, ancestor chains, disabled
publications, draft gating), the privacy cache policy (``Cache-Control:
private, no-store`` on every response), PDF delivery policy (magic header,
security headers, no storage-path leakage), listing behaviour (drafts
excluded, edition ordering), URL validation, and issue-URL stability under
anchor-page renames.
"""

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse

from cms.models import Page, PageMemberPermission, PageRolePermission
from newsletters.models import NewsletterIssue, NewsletterPublication

pytestmark = pytest.mark.django_db

NO_STORE = "private, no-store"


def pdf_file(content=b"%PDF-1.7 test newsletter", name="issue.pdf"):
    return ContentFile(content, name=name)


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter", slug="newsletter-views")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )


@pytest.fixture
def make_issue(publication):
    """Factory creating issues with a valid PDF; returns saved instances."""

    def _make(
        year=2025,
        month=12,
        edition_order=1,
        status=NewsletterIssue.STATUS_PUBLISHED,
        **kwargs
    ):
        instance = NewsletterIssue(
            publication=publication,
            year=year,
            month=month,
            edition_order=edition_order,
            **kwargs,
        )
        instance.pdf.save("december.pdf", pdf_file())
        if status == NewsletterIssue.STATUS_PUBLISHED:
            instance.status = NewsletterIssue.STATUS_PUBLISHED
        instance.save()
        return instance

    return _make


def assert_no_store(response):
    assert response["Cache-Control"] == NO_STORE


class TestPublicationLanding:
    def test_public_landing_visible_to_anonymous(self, client, publication, make_issue):
        make_issue()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert b"Skylines" in response.content
        assert_no_store(response)

    def test_private_landing_redirects_anonymous_to_login(self, client, publication):
        publication.page.is_public = False
        publication.page.save()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 302
        assert (
            response["Location"].startswith("/login/")
            or "login" in response["Location"]
        )
        assert_no_store(response)

    def test_private_landing_visible_to_member(self, client, make_member, publication):
        publication.page.is_public = False
        publication.page.save()
        member = make_member("nl-viewer")
        client.force_login(member)
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert_no_store(response)

    def test_ancestor_chain_denial(self, client, make_member):
        # A public anchor page under a private, director-restricted parent
        # must not expose the newsletter (full ancestor chain is checked).
        parent = Page.objects.create(title="Parent", slug="nlv-parent", is_public=False)
        PageRolePermission.objects.create(page=parent, role_name="director")
        child = Page.objects.create(title="Child", slug="nlv-child", parent=parent)
        pub = NewsletterPublication.objects.create(
            page=child, enabled=True, display_name="Chain"
        )
        url = reverse("newsletters:publication_landing", args=[pub.pk])

        assert client.get(url).status_code == 302

        member = make_member("nlv-regular")
        client.force_login(member)
        assert client.get(url).status_code == 302

        director = make_member("nlv-director")
        director.director = True
        director.save()
        client.force_login(director)
        assert client.get(url).status_code == 200

    def test_disabled_publication_renders_unavailable(
        self, client, publication, make_issue
    ):
        make_issue()
        publication.enabled = False
        publication.save()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert b"temporarily unavailable" in response.content
        # The unavailable state must not leak issue data.
        assert b"december.pdf" not in response.content
        assert_no_store(response)

    def test_current_issue_is_newest_published(self, client, publication, make_issue):
        make_issue(year=2025, month=11)
        current = make_issue(year=2025, month=12, headline="Holiday special")
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert str(current.pk).encode() in response.content
        assert b"Holiday special" in response.content
        # The viewer embed points at the access-controlled endpoint only.
        pdf_url = reverse("newsletters:issue_pdf", args=[current.pk])
        assert pdf_url.encode() in response.content

    def test_drafts_excluded_from_current_issue(self, client, publication, make_issue):
        published = make_issue(year=2025, month=11, headline="Published one")
        make_issue(
            year=2025,
            month=12,
            status=NewsletterIssue.STATUS_DRAFT,
            headline="Draft headline",
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert b"Published one" in response.content
        assert b"Draft headline" not in response.content
        assert str(published.pk).encode() in response.content

    def test_empty_state_without_issues(self, client, publication):
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert b"No issues have been published yet" in response.content


class TestIssueDetail:
    def test_published_issue_visible_to_anonymous(
        self, client, publication, make_issue
    ):
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        pdf_url = reverse("newsletters:issue_pdf", args=[issue.pk])
        assert pdf_url.encode() in response.content
        assert_no_store(response)

    def test_issue_url_survives_anchor_slug_rename(
        self, client, publication, make_issue
    ):
        # Issue URLs are pk-keyed and resolve the anchor through the FK, so
        # renaming the CMS page cannot break them (issue #1235 rev decision).
        issue = make_issue()
        url = reverse("newsletters:issue_detail", args=[issue.pk])
        publication.page.slug = "newsletter-renamed"
        publication.page.save()
        response = client.get(url)
        assert response.status_code == 200

    def test_missing_issue_404s(self, client, publication):
        response = client.get(reverse("newsletters:issue_detail", args=[99999]))
        assert response.status_code == 404

    def test_private_issue_denied_to_anonymous(
        self, client, make_member, publication, make_issue
    ):
        publication.page.is_public = False
        publication.page.save()
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 302

        member = make_member("nlv-priv")
        client.force_login(member)
        assert (
            client.get(reverse("newsletters:issue_detail", args=[issue.pk])).status_code
            == 200
        )

    def test_draft_403_for_regular_reader(self, client, make_member, publication):
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("draft.pdf", pdf_file())
        issue.save()
        reader = make_member("nlv-reader")
        client.force_login(reader)
        assert (
            client.get(reverse("newsletters:issue_detail", args=[issue.pk])).status_code
            == 403
        )

    def test_draft_preview_for_designated_editor(
        self, client, publication, make_member
    ):
        editor = make_member("nlv-editor")
        PageMemberPermission.objects.create(page=publication.page, member=editor)
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("draft.pdf", pdf_file())
        issue.save()
        client.force_login(editor)
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        assert b"Draft preview" in response.content
        assert_no_store(response)

    def test_draft_preview_revocation_is_immediate(
        self, client, publication, make_member
    ):
        editor = make_member("nlv-editor2")
        permission = PageMemberPermission.objects.create(
            page=publication.page, member=editor
        )
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("draft.pdf", pdf_file())
        issue.save()
        client.force_login(editor)
        url = reverse("newsletters:issue_detail", args=[issue.pk])
        assert client.get(url).status_code == 200

        permission.delete()
        assert client.get(url).status_code == 403

    def test_no_storage_path_leakage_in_html(self, client, publication, make_issue):
        # The issue page may render links to the PDF endpoint but must never
        # expose the private storage object name (issue #1235 rev decision).
        issue = make_issue()
        storage_name = issue.pdf.name
        assert storage_name  # fixture always attaches a file
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        assert storage_name.encode() not in response.content
        landing = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert storage_name.encode() not in landing.content


class TestIssuePdf:
    def test_published_pdf_streams_with_policy_headers(
        self, client, publication, make_issue
    ):
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 200
        assert response["Content-Type"] == "application/pdf"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["X-Frame-Options"] == "SAMEORIGIN"
        assert response["Content-Security-Policy"] == "frame-ancestors 'self'"
        assert_no_store(response)
        # Streaming starts with the magic header; content is the stored bytes.
        assert b"".join(response.streaming_content).startswith(b"%PDF-")

    def test_non_pdf_content_rejected(self, client, publication):
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("fake.pdf", pdf_file(content=b"PK\x03\x04not a pdf"))
        issue.save()
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 403

    def test_draft_pdf_403_for_regular_reader(self, client, make_member, publication):
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("draft.pdf", pdf_file())
        issue.save()
        reader = make_member("nlv-reader2")
        client.force_login(reader)
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 403
        assert_no_store(response)

    def test_draft_pdf_streams_for_editor(self, client, publication, make_member):
        editor = make_member("nlv-editor3")
        PageMemberPermission.objects.create(page=publication.page, member=editor)
        issue = NewsletterIssue(
            publication=publication, year=2025, month=12, edition_order=1
        )
        issue.pdf.save("draft.pdf", pdf_file())
        issue.save()
        client.force_login(editor)
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 200
        assert response["Content-Type"] == "application/pdf"

    def test_disabled_publication_404s(self, client, publication, make_issue):
        issue = make_issue()
        publication.enabled = False
        publication.save()
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 404

    def test_private_issue_denied_to_anonymous(self, client, publication, make_issue):
        publication.page.is_public = False
        publication.page.save()
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 302
        assert_no_store(response)


class TestArchives:
    def test_archive_index_groups_by_decade_newest_first(
        self, client, publication, make_issue
    ):
        make_issue(year=1994, month=6)
        make_issue(year=2025, month=1)
        make_issue(year=2026, month=1)
        response = client.get(
            reverse("newsletters:archive_index", args=[publication.pk])
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert content.index("2020s") < content.index("1990s")
        assert "2025" in content and "1994" in content
        assert_no_store(response)

    def test_archives_never_embed_viewers(self, client, publication, make_issue):
        issue = make_issue()
        issue_url = reverse("newsletters:issue_detail", args=[issue.pk])
        for url in (
            reverse("newsletters:archive_index", args=[publication.pk]),
            reverse("newsletters:archive_year", args=[publication.pk, 2025]),
            reverse("newsletters:archive_decade", args=[publication.pk, 2020]),
        ):
            response = client.get(url)
            assert response.status_code == 200
            content = response.content.decode()
            # Link-only everywhere: no viewer container or embed on any
            # archive page.
            assert "data-pdf-url" not in content
            assert "<embed" not in content
        # The index links to years, the listings link to the issues.
        index = client.get(
            reverse("newsletters:archive_index", args=[publication.pk])
        ).content.decode()
        assert reverse("newsletters:archive_year", args=[publication.pk, 2025]) in index
        for url in (
            reverse("newsletters:archive_year", args=[publication.pk, 2025]),
            reverse("newsletters:archive_decade", args=[publication.pk, 2020]),
        ):
            assert issue_url in client.get(url).content.decode()

    def test_archive_year_orders_latest_edition_first(
        self, client, publication, make_issue
    ):
        first = make_issue(year=2025, month=3, edition_order=1, headline="First")
        second = make_issue(year=2025, month=3, edition_order=2, headline="Second")
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, 2025])
        )
        content = response.content.decode()
        assert content.index(str(second.pk)) < content.index(str(first.pk))

    def test_archive_year_excludes_drafts(self, client, publication, make_issue):
        make_issue(year=2025, month=1, headline="Visible")
        make_issue(
            year=2025,
            month=2,
            status=NewsletterIssue.STATUS_DRAFT,
            headline="Hidden draft",
        )
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, 2025])
        )
        assert response.status_code == 200
        assert b"Visible" in response.content
        assert b"Hidden draft" not in response.content

    def test_archive_decade_bounds(self, client, publication, make_issue):
        make_issue(year=1991, month=5)
        make_issue(year=1999, month=12)
        response = client.get(
            reverse("newsletters:archive_decade", args=[publication.pk, 1990])
        )
        content = response.content.decode()
        assert "1991" in content and "1999" in content
        # The neighbouring decade must not leak in.
        assert "2000" not in content

    @pytest.mark.parametrize("year", [1899, 2101, 0])
    def test_archive_year_out_of_range_404s(self, client, publication, year):
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, year])
        )
        assert response.status_code == 404

    @pytest.mark.parametrize("decade", [2025, 1890, 2110])
    def test_archive_decade_invalid_404s(self, client, publication, decade):
        # Non-multiples of ten and out-of-range decades are rejected.
        response = client.get(
            reverse("newsletters:archive_decade", args=[publication.pk, decade])
        )
        assert response.status_code == 404

    def test_archives_require_page_access(self, client, publication):
        publication.page.is_public = False
        publication.page.save()
        for url in (
            reverse("newsletters:archive_index", args=[publication.pk]),
            reverse("newsletters:archive_year", args=[publication.pk, 2025]),
        ):
            assert client.get(url).status_code == 302

    def test_archives_show_unavailable_when_disabled(self, client, publication):
        publication.enabled = False
        publication.save()
        response = client.get(
            reverse("newsletters:archive_index", args=[publication.pk])
        )
        assert response.status_code == 200
        assert b"temporarily unavailable" in response.content


class TestUnknownPublication:
    def test_landing_404_for_unknown_pk(self, client):
        response = client.get(reverse("newsletters:publication_landing", args=[99999]))
        assert response.status_code == 404
