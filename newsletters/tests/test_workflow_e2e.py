"""End-to-end newsletter workflow tests (issue #1235, PR 5/5).

One narrative pass through the whole feature with Django's test client:
a webmaster creates a publication, a designated editor uploads a draft
issue, previews it (members see 403 while it is a draft), publishes it,
members read the landing page, the issue page and the private PDF, see
it in the archive year listing and decade navigation, an editor fixes
the summary with markup that must be sanitized, a director -- who has
no newsletter rights -- is refused, the issue is unpublished again, and
the cutover redirect toggles with the publication's enabled flag.
Individual behaviours are covered in detail by
``test_authorization``/``test_views``/``test_manage_views``; this module
pins the journey itself, plus the navbar entry's appearance and absence
and the documented revocation limitation of the retained legacy copies.
"""

from types import SimpleNamespace

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from cms.models import Document, Page, PageMemberPermission, PageRolePermission
from newsletters.models import NewsletterIssue, NewsletterPublication

pytestmark = pytest.mark.django_db

NO_STORE = "private, no-store"
PDF_BYTES = b"%PDF-1.7 e2e newsletter"
LEGACY_SLUG = "legacy-newsletter-page"


def pdf_upload(name="newsletter.pdf"):
    return SimpleUploadedFile(name, PDF_BYTES, content_type="application/pdf")


@pytest.fixture
def crew(make_member, db):
    """The three actors the journey needs, with their rights."""
    webmaster = make_member("e2e-webmaster")
    webmaster.webmaster = True
    webmaster.save()
    editor = make_member("e2e-editor")
    director = make_member("e2e-director")
    director.director = True
    director.save()
    member = make_member("e2e-member")
    return SimpleNamespace(
        webmaster=webmaster, editor=editor, director=director, member=member
    )


@pytest.fixture
def anchor_page(db):
    """Anchor page for the publication created inside the journey test."""
    return Page.objects.create(title="Newsletter HQ", slug="newsletter-hq")


@pytest.fixture
def legacy_page(db):
    # Title deliberately avoids "Newsletter" so nav assertions can key on
    # the nav entry's own markup rather than incidental page text.
    return Page.objects.create(title="Club Gazette", slug=LEGACY_SLUG)


def add_issue(client, crew, publication_pk, **overrides):
    """Editor adds a draft issue through the management UI."""
    # object, not str: the multipart POST carries an uploaded file beside
    # the text fields (Pylance would otherwise infer dict[str, str]).
    data: dict[str, object] = {
        "year": "2025",
        "month": "11",
        "edition_label": "",
        "headline": "November issue",
        "publication_day": "",
        "summary": "",
    }
    data.update(overrides)
    data["pdf"] = pdf_upload()
    client.force_login(crew.editor)
    return client.post(reverse("newsletters:issue_add", args=[publication_pk]), data)


def test_full_editorial_journey(client, crew, anchor_page):
    """Configure -> draft -> preview -> publish -> read -> fix -> unpublish."""
    # --- Webmaster configures the publication through the config UI. ---
    client.force_login(crew.webmaster)
    response = client.post(
        reverse("newsletters:configure_create"),
        {
            "page": anchor_page.pk,
            "display_name": "Skylines",
            "intro_content": "<p>Monthly club news.</p>",
            "enabled": "on",
        },
    )
    assert response.status_code == 302
    pub = NewsletterPublication.objects.get(display_name="Skylines")
    assert pub.enabled

    # An editor is a PageMemberPermission grant, nothing more.
    PageMemberPermission.objects.create(page=pub.page, member=crew.editor)

    # --- Editor uploads a draft; members must not see it. ---
    response = add_issue(client, crew, pub.pk)
    assert response.status_code == 302
    issue = NewsletterIssue.objects.get(publication=pub)
    assert issue.status == NewsletterIssue.STATUS_DRAFT
    assert issue.edition_order == 1

    client.force_login(crew.member)
    landing = reverse("newsletters:publication_landing", args=[pub.pk])
    issue_url = reverse("newsletters:issue_detail", args=[issue.pk])
    pdf_url = reverse("newsletters:issue_pdf", args=[issue.pk])

    response = client.get(landing)
    assert response.status_code == 200
    assert b"November issue" not in response.content  # draft hidden

    assert client.get(issue_url).status_code == 403  # draft preview denied
    assert client.get(pdf_url).status_code == 403
    # The hub renders an empty list (no leak); the per-publication
    # management screen is gated.
    assert client.get(reverse("newsletters:manage_hub")).status_code == 200
    assert (
        client.get(reverse("newsletters:manage_issue_list", args=[pub.pk])).status_code
        == 403
    )

    # The editor can preview the draft while it is unpublished.
    client.force_login(crew.editor)
    assert client.get(issue_url).status_code == 200
    assert client.get(pdf_url).status_code == 200

    # --- Editor publishes; members can now read everything. ---
    response = client.post(reverse("newsletters:issue_publish", args=[issue.pk]))
    assert response.status_code == 302
    issue.refresh_from_db()
    assert issue.status == NewsletterIssue.STATUS_PUBLISHED
    assert issue.published_by == crew.editor
    assert issue.published_at is not None

    client.force_login(crew.member)
    response = client.get(landing)
    assert response.status_code == 200
    assert response["Cache-Control"] == NO_STORE
    assert b"November issue" in response.content

    assert client.get(issue_url).status_code == 200
    response = client.get(pdf_url)
    assert response.status_code == 200
    assert response["Cache-Control"] == NO_STORE
    assert b"".join(response.streaming_content).startswith(b"%PDF-")

    # --- The published issue also joins the archive navigation (issue #1374). ---
    year_url = reverse("newsletters:archive_year", args=[pub.pk, 2025])
    response = client.get(year_url)
    assert response.status_code == 200
    assert response["Cache-Control"] == NO_STORE
    assert b"newsletter-issue-card" in response.content
    assert issue_url.encode() in response.content
    # The landing page's decade nav links straight to the year, counting it.
    response = client.get(landing)
    assert response.status_code == 200
    assert year_url.encode() in response.content
    assert b"1 issue" in response.content

    # --- A director has no newsletter rights: publish is refused. ---
    client.force_login(crew.director)
    assert (
        client.post(reverse("newsletters:issue_publish", args=[issue.pk])).status_code
        == 403
    )
    assert client.get(reverse("newsletters:configure_list")).status_code == 403

    # --- Editor fixes the summary; hostile markup must be stripped. ---
    client.force_login(crew.editor)
    response = client.post(
        reverse("newsletters:issue_edit", args=[issue.pk]),
        {
            "year": "2025",
            "month": "11",
            "edition_order": "1",
            "edition_label": "",
            "headline": "November issue",
            "publication_day": "",
            "summary": "<script>alert(1)</script><p>Safe text</p><b>bold</b>",
        },
    )
    assert response.status_code == 302
    issue.refresh_from_db()
    assert "script" not in issue.summary
    assert "<p>Safe text</p>" in issue.summary
    assert "<b>bold</b>" in issue.summary
    # The PDF survives a metadata-only edit untouched.
    assert issue.pdf.name

    # --- Unpublish: members are locked out again; editor still previews. ---
    response = client.post(reverse("newsletters:issue_unpublish", args=[issue.pk]))
    assert response.status_code == 302
    issue.refresh_from_db()
    assert issue.status == NewsletterIssue.STATUS_DRAFT

    client.force_login(crew.member)
    assert client.get(issue_url).status_code == 403
    assert client.get(pdf_url).status_code == 403
    assert b"November issue" not in client.get(landing).content

    client.force_login(crew.editor)
    assert client.get(issue_url).status_code == 200


def test_cutover_toggle_follows_publication_enabled(
    client, crew, anchor_page, legacy_page
):
    """The redirect layer is on only while the publication is enabled."""
    pub = NewsletterPublication.objects.create(
        page=anchor_page, enabled=True, display_name="Skylines"
    )
    config = {LEGACY_SLUG: {"publication": pub.pk, "target": "landing"}}
    client.force_login(crew.member)
    landing = reverse("newsletters:publication_landing", args=[pub.pk])

    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{LEGACY_SLUG}/")
        assert response.status_code == 302
        assert response["Location"] == landing

        # Disabling the publication turns the cutover off and legacy
        # serving resumes -- the documented rollback lever.
        pub.enabled = False
        pub.save()
        assert client.get(f"/cms/{LEGACY_SLUG}/").status_code == 200

        # Re-enabling restores the redirect with no other change.
        pub.enabled = True
        pub.save()
        response = client.get(f"/cms/{LEGACY_SLUG}/")
        assert response.status_code == 302
        assert response["Location"] == landing

    # Removing the env-var mapping (empty default) also restores legacy.
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS={}):
        assert client.get(f"/cms/{LEGACY_SLUG}/").status_code == 200


def test_unpublish_does_not_revoke_legacy_copies(
    client, crew, anchor_page, legacy_page, tmp_path
):
    """Pins the documented revocation limitation (PR review, issue #1235).

    Unpublishing in the app never revokes the retained legacy copies: the
    legacy document endpoint keeps serving while the legacy page keeps its
    own (public) access rules, and making the legacy page private is the
    verified revocation lever. The policy lives in
    ``docs/newsletter-editor-guide.md`` ("Revocation limits of imported
    issues"); this test is the "verify restricted/unpublished legacy
    access" half of the pre-activation checklist.
    """
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        # A legacy public PDF behind the cms document endpoint, written
        # through the default (media) storage.
        stored_name = default_storage.save(
            "cms/legacy-page/legacy-issue.pdf", ContentFile(PDF_BYTES)
        )
        document = Document.objects.create(page=legacy_page, file=stored_name)
        doc_url = reverse("cms:document_pdf", args=[document.pk])

        # Publish an issue in the app, then unpublish it again.
        pub = NewsletterPublication.objects.create(
            page=anchor_page, enabled=True, display_name="Skylines"
        )
        PageMemberPermission.objects.create(page=pub.page, member=crew.editor)
        assert add_issue(client, crew, pub.pk).status_code == 302
        issue = NewsletterIssue.objects.get(publication=pub)
        client.force_login(crew.editor)
        assert (
            client.post(
                reverse("newsletters:issue_publish", args=[issue.pk])
            ).status_code
            == 302
        )
        assert (
            client.post(
                reverse("newsletters:issue_unpublish", args=[issue.pk])
            ).status_code
            == 302
        )

        client.force_login(crew.member)
        # The limitation: the app-side unpublish changes nothing on the
        # legacy path while the legacy page keeps its own access rules.
        assert client.get(doc_url).status_code == 200

        # The remediation lever: the legacy page's own rules gate the
        # endpoint on the very next request once the page is restricted.
        # Private alone still admits active members, so the restriction
        # names a role this member does not hold.
        legacy_page.is_public = False
        legacy_page.save()
        PageRolePermission.objects.create(page=legacy_page, role_name="director")
        response = client.get(doc_url)
        assert response.status_code == 302
        assert "next=" in response["Location"]


def test_navbar_entry_tracks_enabled_publication(
    client, crew, anchor_page, legacy_page
):
    """The nav shortcut appears only when a publication is enabled."""
    client.force_login(crew.member)
    url = f"/cms/{LEGACY_SLUG}/"  # a base.html-rendered page

    response = client.get(url)
    assert response.status_code == 200
    # No publication yet: no nav entry (keyed on the entry's own markup).
    assert b">Newsletter</a>" not in response.content

    pub = NewsletterPublication.objects.create(
        page=anchor_page, enabled=True, display_name="Skylines"
    )
    landing = reverse("newsletters:publication_landing", args=[pub.pk])

    response = client.get(url)
    assert landing.encode() in response.content

    pub.enabled = False
    pub.save()
    assert landing.encode() not in client.get(url).content


def test_user_bubble_newsletter_links_track_rights(
    client, crew, anchor_page, legacy_page
):
    """The user bubble shows Manage to editors, Configure to webmasters.

    A designated editor gets only "Manage Newsletters"; the webmaster
    gets both. Directors and ordinary members get neither, and the
    webmaster-only Configure entry appears even before any publication
    exists (that is where one gets created).
    """
    url = f"/cms/{LEGACY_SLUG}/"  # a base.html-rendered page
    # Full href needles: the configure URL contains the manage URL as a
    # prefix, so a bare URL substring would match both entries.
    manage_href = ('href="%s">' % reverse("newsletters:manage_hub")).encode()
    configure_href = ('href="%s">' % reverse("newsletters:configure_list")).encode()

    # Before any publication exists the webmaster still sees Configure...
    client.force_login(crew.webmaster)
    content = client.get(url).content
    assert configure_href in content
    # ...but not Manage: there is nothing to manage yet.
    assert manage_href not in content

    pub = NewsletterPublication.objects.create(
        page=anchor_page, enabled=True, display_name="Skylines"
    )
    PageMemberPermission.objects.create(page=pub.page, member=crew.editor)

    # The designated editor gets Manage only -- configuration is
    # webmaster territory.
    client.force_login(crew.editor)
    content = client.get(url).content
    assert manage_href in content
    assert configure_href not in content

    # Webmasters now see both entries.
    client.force_login(crew.webmaster)
    content = client.get(url).content
    assert manage_href in content
    assert configure_href in content

    # Neither officer flag nor plain membership confers newsletter rights.
    for user in (crew.director, crew.member):
        client.force_login(user)
        content = client.get(url).content
        assert manage_href not in content
        assert configure_href not in content
