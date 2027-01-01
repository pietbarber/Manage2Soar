"""Reader-view tests for the newsletter app (issue #1235, PR 2/5).

Covers the access matrix (public/private pages, ancestor chains, disabled
publications, draft gating), the privacy cache policy (``Cache-Control:
private, no-store`` on every response the views return directly; the
raised 404s and ``require_GET`` 405s use Django's default error pages
without it), PDF delivery policy (magic header, security headers, storage
error handling, no storage-path leakage), listing behaviour (drafts
excluded, edition ordering), URL validation, and issue-URL stability under
anchor-page renames.
"""

from unittest import mock

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.shortcuts import resolve_url
from django.urls import reverse

from cms.models import Page, PageMemberPermission, PageRolePermission
from newsletters.models import NewsletterIssue, NewsletterPublication
from newsletters.views import _decades_for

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
        **kwargs,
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
        # Pin the exact login target rather than any URL containing
        # "login", and that the reader is sent back to the newsletter.
        login_url = resolve_url(settings.LOGIN_URL)
        assert response["Location"].startswith(login_url)
        assert "next=" in response["Location"]
        assert "newsletter" in response["Location"]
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
        director._sync_groups()
        client.force_login(director)
        assert client.get(url).status_code == 200

    def test_access_checked_before_enabled_flag(self, client, publication):
        # Disabled + no page access must redirect, not reveal the
        # "unavailable" page: the order in _publication_gate is deliberate
        # so disabling can never be read as an authorization change.
        publication.page.is_public = False
        publication.page.save()
        publication.enabled = False
        publication.save()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 302
        assert b"temporarily unavailable" not in response.content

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

    def test_landing_keeps_current_issue_viewer(self, client, publication, make_issue):
        # The embedded PDF viewer is a hard requirement (issue #1374):
        # presentation changes must not remove it.
        make_issue(headline="Holiday special")
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "newsletterCurrentViewer" in content

    def test_landing_does_not_leak_developer_comments(
        self, client, publication, make_issue
    ):
        # Issue #1409: multiline {# ... #} comments rendered into the page
        # because Django's inline comment syntax does not span newlines.
        # The template now uses {% comment %} blocks; pin that none of the
        # developer-comment markers reach the response, on the richest
        # landing-page branch (current issue with summary and PDF).
        make_issue(
            headline="December flying",
            summary="<p>Month in review</p>",
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        content = response.content
        # Positive controls: the populated current-issue card and its summary
        # branch really rendered, so the absence assertions below cannot pass
        # on an empty page or a page missing the summary branch.
        assert b"December flying" in content
        assert b"Month in review" in content
        for marker in (
            b"visual centerpiece",
            b"Sanitized-on-save",
            b"Viewer shown expanded",
            b"Decade-grouped",
        ):
            assert marker not in content

    def test_landing_current_summary_precedes_viewer(
        self, client, publication, make_issue
    ):
        # Issue #1374 review: the current issue's rich-text summary leads
        # the card, above the embedded viewer.
        make_issue(year=2025, month=11, headline="November")
        make_issue(
            year=2025,
            month=12,
            headline="December",
            summary="<h2>Distinctive current summary</h2><p>Details inside.</p>",
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "Distinctive current summary" in content
        assert "newsletter-current-summary" in content
        assert content.index("Distinctive current summary") < content.index(
            "newsletterCurrentViewer"
        )

    def test_landing_summary_ordering_not_substituted_by_other_issues(
        self, client, publication, make_issue
    ):
        # An older issue's summary and a newer *draft* issue's summary must
        # never stand in for the current issue's.
        make_issue(
            year=2025,
            month=10,
            headline="October",
            summary="<p>Older issue summary marker</p>",
        )
        make_issue(
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_DRAFT,
            headline="December draft",
            summary="<p>Newer draft summary marker</p>",
        )
        make_issue(
            year=2025,
            month=11,
            headline="November",
            summary="<p>Current issue summary marker</p>",
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "Current issue summary marker" in content
        assert "Older issue summary marker" not in content
        assert "Newer draft summary marker" not in content

    def test_landing_masthead_shows_name_and_hides_missing_logo(
        self, client, publication, make_issue
    ):
        make_issue()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "newsletter-masthead" in content
        assert "Skylines" in content
        # No logo uploaded: the masthead renders text-only.
        assert "newsletter-masthead-logo" not in content

    def test_landing_masthead_shows_logo_when_set(
        self, client, publication, make_issue
    ):
        make_issue()
        publication.logo.save(
            "logo.png", ContentFile(b"\x89PNG\r\n\x1a\nfake"), save=True
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "newsletter-masthead-logo" in content
        assert publication.logo.url in content

    def test_landing_renders_rich_intro_in_masthead(self, client, publication):
        publication.intro_content = "<h2>Welcome</h2><p>Club news.</p>"
        publication.save()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        # Headings survive the sanitizer (issue #1374) and render inside
        # the masthead intro block.
        assert "<h2>Welcome</h2>" in content
        assert "newsletter-masthead-intro" in content

    def test_interior_pages_omit_masthead_intro(self, client, publication, make_issue):
        """The masthead intro is opt-in (``show_intro``): the archive index,
        issue detail, and the unavailable page render the masthead as
        identity only and must not repeat the intro (issue #1374)."""
        publication.intro_content = "<p>Club news.</p>"
        publication.save()
        issue = make_issue(headline="December issue")
        landing = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert "newsletter-masthead-intro" in landing.content.decode()
        for url in (
            reverse("newsletters:archive_index", args=[publication.pk]),
            reverse("newsletters:issue_detail", args=[issue.pk]),
        ):
            response = client.get(url)
            assert response.status_code == 200
            assert "newsletter-masthead-intro" not in response.content.decode()
        # The disabled publication's unavailable page too.
        publication.enabled = False
        publication.save()
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        assert response.status_code == 200
        assert "newsletter-masthead-intro" not in response.content.decode()

    def test_landing_decade_tiles_group_newest_first(
        self, client, publication, make_issue
    ):
        make_issue(year=2016, month=6, headline="Sixteen")
        make_issue(year=2025, month=1, headline="Twenty-five")
        make_issue(year=2025, month=2, headline="February twenty-five")
        make_issue(year=2026, month=1, headline="Twenty-six")
        make_issue(
            year=2027,
            month=2,
            status=NewsletterIssue.STATUS_DRAFT,
            headline="Hidden draft",
        )
        response = client.get(
            reverse("newsletters:publication_landing", args=[publication.pk])
        )
        content = response.content.decode()
        assert "newsletter-year-tile" in content
        assert "2020s" in content and "2010s" in content
        assert content.index("2020s") < content.index("2010s")
        # Per-year counts appear on the tiles; drafts and draft-only
        # years never do.
        assert "2 issues" in content
        assert "Hidden draft" not in content
        assert (
            reverse("newsletters:archive_year", args=[publication.pk, 2027])
            not in content
        )
        # Tiles link straight to the year archive pages.
        assert (
            reverse("newsletters:archive_year", args=[publication.pk, 2025]) in content
        )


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

    def test_issue_detail_keeps_viewer(self, client, publication, make_issue):
        # The embedded PDF viewer stays on the issue page (issue #1374).
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert "newsletterIssueViewer" in response.content.decode()

    def test_issue_detail_does_not_leak_developer_comments(
        self, client, publication, make_issue
    ):
        # Issue #1409: the two converted multiline inline comments on this
        # page must not render into the response.
        issue = make_issue(headline="December flying")
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        content = response.content
        # Positive control: the issue page really rendered its headline.
        assert b"December flying" in content
        for marker in (b"Masthead-lite", b"access-controlled PDF"):
            assert marker not in content

    def test_masthead_renders_h2_on_issue_detail(self, client, publication, make_issue):
        # The issue page already carries its own h1, so the masthead
        # identity renders as an h2 there (issue #1374).
        issue = make_issue()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        content = response.content.decode()
        assert '<h2 class="newsletter-masthead-title' in content
        assert '<h1 class="newsletter-masthead-title' not in content

    def test_page_title_is_headline_first(self, client, publication, make_issue):
        # SEO page titles (issue #1374): headline before the publication
        # name, not a raw year-month.
        issue = make_issue(headline="Turbulence in the Budget")
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        content = response.content.decode()
        assert "Turbulence in the Budget — Skylines" in content

    def test_page_title_falls_back_to_month_year(self, client, publication, make_issue):
        issue = make_issue(year=2025, month=12)
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        content = response.content.decode()
        assert "December 2025 — Skylines" in content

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

    def test_disabled_publication_renders_unavailable_for_issue(
        self, client, publication, make_issue
    ):
        issue = make_issue(headline="Secret holiday edition")
        publication.enabled = False
        publication.save()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        assert b"temporarily unavailable" in response.content
        # Issue metadata must not leak through the unavailable page.
        assert b"Secret holiday edition" not in response.content
        assert_no_store(response)

    def test_issue_without_pdf_renders_fallback(self, client, publication):
        # A row written without an attachment (bypassing form validation)
        # must explain itself instead of rendering a viewer whose endpoint
        # 404s.
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_PUBLISHED,
        )
        issue.save()
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 200
        assert b"No PDF is attached" in response.content
        assert "data-pdf-url" not in response.content.decode()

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
        response = client.get(reverse("newsletters:issue_detail", args=[issue.pk]))
        assert response.status_code == 403
        assert_no_store(response)

    def test_editor_grants_do_not_cross_publications(self, client, make_member):
        # A designated editor of publication B is NOT a newsletter manager
        # of publication A: draft-preview gating (can_manage_newsletters)
        # is scoped to issue.publication.
        pub_a = NewsletterPublication.objects.create(
            page=Page.objects.create(title="Alpha", slug="nlv-alpha"),
            enabled=True,
            display_name="Alpha",
        )
        page_b = Page.objects.create(title="Beta", slug="nlv-beta")
        pub_b = NewsletterPublication.objects.create(
            page=page_b, enabled=True, display_name="Beta"
        )
        draft_a = NewsletterIssue(
            publication=pub_a, year=2025, month=12, edition_order=1
        )
        draft_a.pdf.save("draft-a.pdf", pdf_file())
        draft_a.save()
        draft_b = NewsletterIssue(
            publication=pub_b, year=2025, month=12, edition_order=1
        )
        draft_b.pdf.save("draft-b.pdf", pdf_file())
        draft_b.save()

        editor_b = make_member("nlv-cross")
        PageMemberPermission.objects.create(page=page_b, member=editor_b)
        client.force_login(editor_b)

        # A's draft stays closed to a non-manager of A...
        assert (
            client.get(
                reverse("newsletters:issue_detail", args=[draft_a.pk])
            ).status_code
            == 403
        )
        assert (
            client.get(reverse("newsletters:issue_pdf", args=[draft_a.pk])).status_code
            == 403
        )
        # ...while the same member previews their own publication's draft.
        assert (
            client.get(
                reverse("newsletters:issue_detail", args=[draft_b.pk])
            ).status_code
            == 200
        )

    def test_role_restricted_publication_denied_without_role(self, client, make_member):
        # Issue detail and the PDF endpoint follow the same
        # ancestor-chain page access rule as the landing page: a
        # role-restricted anchor page denies non-role members on every
        # issue route, not just the listing.
        # Role permissions require a non-public page (Page.clean guards this).
        page = Page.objects.create(
            title="Restricted", slug="nlv-restricted", is_public=False
        )
        PageRolePermission.objects.create(page=page, role_name="director")
        pub = NewsletterPublication.objects.create(
            page=page, enabled=True, display_name="Restricted pub"
        )
        issue = NewsletterIssue(
            publication=pub,
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_PUBLISHED,
        )
        issue.pdf.save("restr.pdf", pdf_file())
        issue.save()
        detail = reverse("newsletters:issue_detail", args=[issue.pk])
        pdf_url = reverse("newsletters:issue_pdf", args=[issue.pk])

        member = make_member("nlv-restr")
        client.force_login(member)
        assert client.get(detail).status_code == 302
        assert client.get(pdf_url).status_code == 302

        director = make_member("nlv-dir2")
        director.director = True
        director.save()
        director._sync_groups()
        client.force_login(director)
        assert client.get(detail).status_code == 200
        assert client.get(pdf_url).status_code == 200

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
        # The draft-preview banner links back to the editorial area so a
        # previewing editor can reach the approve/publish actions again.
        assert (
            reverse("newsletters:manage_issue_list", args=[publication.pk]).encode()
            in response.content
        )
        assert (
            reverse("newsletters:issue_edit", args=[issue.pk]).encode()
            in response.content
        )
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
        # The download filename is the basename only: the private storage
        # path must never appear in the headers.
        disposition = response["Content-Disposition"]
        basename = issue.pdf.name.rsplit("/", 1)[-1]
        assert f'filename="{basename}"' in disposition
        if "/" in issue.pdf.name:
            directory = issue.pdf.name.rsplit("/", 1)[0]
            assert directory not in disposition
        # Streaming starts with the magic header; content is the stored bytes.
        assert b"".join(response.streaming_content).startswith(b"%PDF-")

    def test_non_pdf_content_rejected(self, client, publication):
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_PUBLISHED,
        )
        issue.pdf.save("fake.pdf", pdf_file(content=b"PK\x03\x04not a pdf"))
        issue.save()
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 403
        # The 403 carries the same security and privacy headers as the
        # success stream: it must never become a sniffing/framing vector.
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["X-Frame-Options"] == "SAMEORIGIN"
        assert response["Content-Security-Policy"] == "frame-ancestors 'self'"
        assert_no_store(response)

    def test_missing_pdf_attachment_404s(self, client, publication):
        # A row written without an attachment name (bypassing form
        # validation) 404s instead of crashing or streaming nothing.
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_PUBLISHED,
        )
        issue.save()
        assert not issue.pdf
        response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 404

    def test_unreadable_storage_404s_and_logs(
        self, client, publication, make_issue, caplog
    ):
        issue = make_issue()
        with caplog.at_level("WARNING", logger="newsletters.views"):
            with mock.patch(
                "django.db.models.fields.files.FieldFile.open",
                side_effect=OSError("bucket offline"),
            ):
                response = client.get(reverse("newsletters:issue_pdf", args=[issue.pk]))
        assert response.status_code == 404
        # The storage failure is logged for diagnosis...
        assert "could not be opened" in caplog.text
        # ...but never surfaced to the requester.
        assert b"bucket offline" not in response.content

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
            # Link-only everywhere: no viewer include markup on any archive
            # page (embeds are created client-side by the include's script,
            # so the server-rendered markers are the container wiring).
            assert "data-pdf-url" not in content
            assert "pdf-viewer" not in content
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

    def test_archive_index_does_not_leak_developer_comments(
        self, client, publication, make_issue
    ):
        # Issue #1409: the converted multiline inline comment on the archive
        # index must not render into the response.
        make_issue()
        response = client.get(
            reverse("newsletters:archive_index", args=[publication.pk])
        )
        assert response.status_code == 200
        content = response.content
        # Positive control: the archive index template really rendered.
        assert b"Browse the archive by decade" in content
        for marker in (b"Link-only listing", b"Decade tiles replace"):
            assert marker not in content

    def test_archive_year_orders_latest_edition_first(
        self, client, publication, make_issue
    ):
        first = make_issue(year=2025, month=3, edition_order=1, headline="First")
        second = make_issue(year=2025, month=3, edition_order=2, headline="Second")
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, 2025])
        )
        content = response.content.decode()
        # Compare the issue URLs, not bare pks: str(pk) matches stray digits
        # anywhere in the page (e.g. "initial-scale=1" in the viewport meta),
        # which made this assertion depend on test-order pk luck.
        first_url = reverse("newsletters:issue_detail", args=[first.pk])
        second_url = reverse("newsletters:issue_detail", args=[second.pk])
        assert content.index(second_url) < content.index(first_url)
        assert_no_store(response)

    def test_archive_year_shows_summary_teaser(self, client, publication, make_issue):
        """Archive listings carry the summary so readers can preview an issue."""
        make_issue(
            year=2025,
            month=1,
            headline="Turbulence in the Budget",
            summary="<p>Ron Wagner earned his glider rating in four days.</p>",
        )
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, 2025])
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert "Turbulence in the Budget" in content
        assert "Ron Wagner earned his glider rating in four days." in content

    def test_archive_year_renders_editorial_cards_not_tables(
        self, client, publication, make_issue
    ):
        """Reader-facing year listings are editorial cards (issue #1374):
        stacked issue cards, always newest-first, with no tablesort table
        (the management tables keep it)."""
        make_issue(year=2025, month=1, edition_order=1, headline="January")
        make_issue(year=2025, month=3, edition_order=2, headline="March")
        response = client.get(
            reverse("newsletters:archive_year", args=[publication.pk, 2025])
        )
        content = response.content.decode()
        assert "<table" not in content
        assert "newsletter-issue-card" in content
        assert "January" in content and "March" in content
        # Cards stay in the queryset's newest-first order.
        assert content.index("March") < content.index("January")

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
        assert_no_store(response)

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


class TestDecadeGrouping:
    """Boundary behaviour of the shared decade navigation (issue #1374)."""

    def test_boundary_years_land_in_their_own_decades(self, publication, make_issue):
        make_issue(year=2019, month=1, headline="A")
        make_issue(year=2020, month=2, headline="B")
        make_issue(year=2029, month=3, headline="C")
        make_issue(year=2030, month=4, headline="D")
        decades = _decades_for(publication)
        # Newest decade first; 2019 sits in the 2010s, 2020 and 2029 in
        # the 2020s, 2030 starts the 2030s. Years within a decade are
        # newest-first.
        assert [d["decade"] for d in decades] == [2030, 2020, 2010]
        assert decades[0]["years"] == [{"year": 2030, "count": 1}]
        assert decades[1]["years"] == [
            {"year": 2029, "count": 1},
            {"year": 2020, "count": 1},
        ]
        assert decades[2]["years"] == [{"year": 2019, "count": 1}]

    def test_drafts_do_not_open_a_decade(self, publication, make_issue):
        make_issue(year=2025, month=1, headline="Published")
        make_issue(
            year=2030,
            month=2,
            status=NewsletterIssue.STATUS_DRAFT,
            headline="Draft only",
        )
        decades = _decades_for(publication)
        # A decade whose only issue is a draft never appears.
        assert [d["decade"] for d in decades] == [2020]


class TestUnknownPublication:
    def test_landing_404_for_unknown_pk(self, client):
        response = client.get(reverse("newsletters:publication_landing", args=[99999]))
        assert response.status_code == 404


class TestMethodPolicy:
    def test_post_is_rejected_with_405(self, client, publication, make_issue):
        # Every reader route is @require_GET: a POST must be answered with
        # 405 (and Allow), never executed or treated as a cacheable page.
        issue = make_issue()
        urls = (
            reverse("newsletters:publication_landing", args=[publication.pk]),
            reverse("newsletters:issue_detail", args=[issue.pk]),
            reverse("newsletters:issue_pdf", args=[issue.pk]),
            reverse("newsletters:archive_index", args=[publication.pk]),
            reverse("newsletters:archive_year", args=[publication.pk, 2025]),
            reverse("newsletters:archive_decade", args=[publication.pk, 2020]),
        )
        for url in urls:
            response = client.post(url)
            assert response.status_code == 405, url
            assert response["Allow"] == "GET"
