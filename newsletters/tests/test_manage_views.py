"""Management-view tests for the newsletter app (issue #1235, PR 3/5).

Covers the view-level access matrix (the security contract: only explicit
``PageMemberPermission`` editors, webmasters, and superusers; write actions
POST-only; configuration webmaster-only), the same-month "another edition"
prompt, edition-order assignment (submitted values ignored), transactional
PDF replacement with the retirement recovery window (legacy-retained and
shared objects never retired), publish/unpublish stamping and failure paths,
concurrency-safe reordering, and the ``purge_retired_newsletter_pdfs``
command's dry-run default.
"""

from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.core.files.storage import default_storage, storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from cms.models import Page, PageMemberPermission
from newsletters.models import (
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
    RetiredNewsletterPDF,
)

pytestmark = pytest.mark.django_db

NO_STORE = "private, no-store"
PDF_BYTES = b"%PDF-1.7 test newsletter"


def pdf_upload(name="issue.pdf", content=PDF_BYTES):
    return SimpleUploadedFile(name, content, content_type="application/pdf")


def add_data(**overrides):
    """Valid issue-add POST data (November 2025 unless overridden)."""
    data = {
        "year": "2025",
        "month": "11",
        "edition_label": "",
        "headline": "November issue",
        "publication_day": "",
        "summary": "",
    }
    data.update(overrides)
    return data


def edit_data(issue, **overrides):
    """Valid issue-edit POST data derived from an existing issue."""
    data = {
        "year": str(issue.year),
        "month": str(issue.month),
        "edition_order": str(issue.edition_order),
        "edition_label": issue.edition_label,
        "headline": issue.headline,
        "publication_day": (
            "" if issue.publication_day is None else str(issue.publication_day)
        ),
        "summary": issue.summary,
    }
    data.update(overrides)
    return data


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter HQ", slug="newsletter-manage")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )


@pytest.fixture
def users(make_member, publication):
    """The access-matrix cast, mirroring test_authorization.py."""
    result = {
        "editor": make_member("mv-editor"),
        "director": make_member("mv-director"),
        "secretary": make_member("mv-secretary"),
        "global_cms": make_member("mv-global-cms"),
        "regular": make_member("mv-regular"),
        "webmaster": make_member("mv-webmaster"),
        "superuser": make_member("mv-super", is_superuser=True),
    }
    result["director"].director = True
    result["director"].save()
    result["director"]._sync_groups()
    result["secretary"].secretary = True
    result["secretary"].save()
    result["webmaster"].webmaster = True
    result["webmaster"].save()

    # The only member-level newsletter grant.
    PageMemberPermission.objects.create(page=publication.page, member=result["editor"])
    return result


@pytest.fixture
def make_issue(publication):
    """Factory creating issues (draft by default) with a valid PDF."""

    def _make(
        year=2025,
        month=12,
        edition_order=1,
        status=NewsletterIssue.STATUS_DRAFT,
        **kwargs,
    ):
        instance = NewsletterIssue(
            publication=publication,
            year=year,
            month=month,
            edition_order=edition_order,
            status=status,
            **kwargs,
        )
        instance.pdf.save("december.pdf", SimpleUploadedFile("december.pdf", PDF_BYTES))
        instance.save()
        return instance

    return _make


def assert_no_store(response):
    assert response["Cache-Control"] == NO_STORE


def template_names(response):
    return [t.name for t in response.templates if t.name]


class TestAccessMatrix:
    """View-level enforcement of the narrow newsletter authorization."""

    ANONYMOUS_URLS = [
        "manage_hub",
        "configure_list",
        "configure_create",
    ]

    def test_anonymous_redirected_to_login(self, client, publication):
        # The decorator redirects anonymous users (302), never 403s.
        for name in self.ANONYMOUS_URLS:
            response = client.get(reverse(f"newsletters:{name}"))
            assert response.status_code == 302, name
            assert "login" in response["Location"].lower()

    def test_anonymous_redirected_on_issue_routes(
        self, client, publication, make_issue
    ):
        issue = make_issue()
        urls = [
            reverse("newsletters:manage_issue_list", args=[publication.pk]),
            reverse("newsletters:issue_add", args=[publication.pk]),
            reverse("newsletters:issue_edit", args=[issue.pk]),
        ]
        for url in urls:
            assert client.get(url).status_code == 302, url
        # Write actions redirect anonymous users too, not 405s.
        for name in ("issue_publish", "issue_unpublish", "issue_move"):
            url = reverse(f"newsletters:{name}", args=[issue.pk])
            assert client.post(url).status_code == 302, url

    @pytest.mark.parametrize("role", ["regular", "director", "secretary", "global_cms"])
    def test_officers_and_ordinary_members_denied(
        self, client, users, publication, role
    ):
        client.force_login(users[role])
        denied = [
            reverse("newsletters:manage_issue_list", args=[publication.pk]),
            reverse("newsletters:issue_add", args=[publication.pk]),
            reverse("newsletters:configure_list"),
        ]
        for url in denied:
            response = client.get(url)
            assert response.status_code == 403, url
            assert_no_store(response)

    @pytest.mark.parametrize("role", ["regular", "director", "secretary", "global_cms"])
    def test_hub_lists_nothing_for_the_unauthorized(
        self, client, users, publication, role
    ):
        # The hub is a filtered index, not a gated page: unauthorized users
        # get 200 with an empty list rather than a 403 (no information leak).
        client.force_login(users[role])
        response = client.get(reverse("newsletters:manage_hub"))
        assert response.status_code == 200
        assert list(response.context["publications"]) == []
        assert not response.context["can_configure"]
        assert_no_store(response)

    def test_director_page_edit_rights_do_not_leak(self, users, client, publication):
        # The deliberate divergence: a director can edit the anchor page
        # itself through general CMS rights but gains nothing here.
        assert publication.page.can_user_edit(users["director"])
        client.force_login(users["director"])
        response = client.get(
            reverse("newsletters:manage_issue_list", args=[publication.pk])
        )
        assert response.status_code == 403

    @pytest.mark.parametrize("role", ["editor", "webmaster", "superuser"])
    def test_grantees_reach_management_but_only_webmaster_level_reaches_configuration(
        self, client, users, publication, role
    ):
        client.force_login(users[role])
        manage_urls = [
            reverse("newsletters:manage_hub"),
            reverse("newsletters:manage_issue_list", args=[publication.pk]),
            reverse("newsletters:issue_add", args=[publication.pk]),
        ]
        for url in manage_urls:
            response = client.get(url)
            assert response.status_code == 200, url
            assert_no_store(response)

        configure_urls = [
            reverse("newsletters:configure_list"),
            reverse("newsletters:configure_create"),
            reverse("newsletters:configure_edit", args=[publication.pk]),
        ]
        for url in configure_urls:
            response = client.get(url)
            if role == "editor":
                assert response.status_code == 403, url
            else:
                assert response.status_code == 200, url

    def test_denied_member_cannot_reach_write_actions(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        client.force_login(users["regular"])
        for name in ("issue_publish", "issue_unpublish", "issue_move"):
            response = client.post(reverse(f"newsletters:{name}", args=[issue.pk]))
            assert response.status_code == 403, name
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_DRAFT


class TestIssueAdd:
    def test_creates_draft_with_assigned_edition_order(
        self, client, users, publication
    ):
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_add", args=[publication.pk]),
            add_data(pdf=pdf_upload()),
        )
        assert response.status_code == 302
        assert response["Location"] == reverse(
            "newsletters:manage_issue_list", args=[publication.pk]
        )
        issue = NewsletterIssue.objects.get(publication=publication)
        assert issue.status == NewsletterIssue.STATUS_DRAFT
        assert issue.edition_order == 1
        assert issue.created_by_id == users["editor"].pk
        assert issue.updated_by_id == users["editor"].pk

    def test_submitted_edition_order_is_ignored(
        self, client, users, publication, make_issue
    ):
        # Two editions in December: a submitted edition_order must not be
        # trusted; the view assigns max+1 under the publication lock.
        make_issue(year=2025, month=12, edition_order=1)
        make_issue(year=2025, month=12, edition_order=2)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_add", args=[publication.pk]),
            # force="1" gets past the same-month "another edition?" prompt;
            # the point here is only that edition_order="99" is ignored.
            add_data(
                year="2025", month="12", edition_order="99", force="1", pdf=pdf_upload()
            ),
        )
        assert response.status_code == 302
        newest = (
            NewsletterIssue.objects.filter(year=2025, month=12)
            .order_by("-edition_order")
            .first()
        )
        assert newest is not None
        assert newest.edition_order == 3

    def test_non_pdf_upload_rejected_without_creating_issue(
        self, client, users, publication
    ):
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_add", args=[publication.pk]),
            add_data(pdf=pdf_upload(name="notes.txt", content=b"definitely not a pdf")),
        )
        assert response.status_code == 200
        assert "newsletters/manage/issue_form.html" in template_names(response)
        assert not NewsletterIssue.objects.exists()

    def test_same_month_post_without_force_renders_prompt(
        self, client, users, publication, make_issue
    ):
        existing = make_issue(year=2025, month=12, edition_order=1)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_add", args=[publication.pk]),
            add_data(year="2025", month="12", pdf=pdf_upload()),
        )
        assert response.status_code == 200
        assert "newsletters/manage/issue_add_prompt.html" in template_names(response)
        assert NewsletterIssue.objects.count() == 1
        # The prompt offers the existing edition (with edit links) as context.
        assert list(response.context["existing"]) == [existing]

    def test_same_month_force_adds_second_edition(
        self, client, users, publication, make_issue
    ):
        make_issue(year=2025, month=12, edition_order=1)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_add", args=[publication.pk]),
            add_data(year="2025", month="12", force="1", pdf=pdf_upload()),
        )
        assert response.status_code == 302
        assert NewsletterIssue.objects.filter(year=2025, month=12).count() == 2
        second = (
            NewsletterIssue.objects.filter(year=2025, month=12)
            .exclude(edition_order=1)
            .get()
        )
        assert second.edition_order == 2

    def test_get_params_render_prompt_without_force(
        self, client, users, publication, make_issue
    ):
        make_issue(year=2025, month=12, edition_order=1)
        client.force_login(users["editor"])
        response = client.get(
            reverse("newsletters:issue_add", args=[publication.pk]),
            {"year": "2025", "month": "12"},
        )
        assert response.status_code == 200
        assert "newsletters/manage/issue_add_prompt.html" in template_names(response)

        forced = client.get(
            reverse("newsletters:issue_add", args=[publication.pk]),
            {"year": "2025", "month": "12", "force": "1"},
        )
        assert forced.status_code == 200
        assert "newsletters/manage/issue_form.html" in template_names(forced)

    def test_crafted_month_params_never_widen_the_lookup(
        self, client, users, publication
    ):
        # Out-of-range year/month values fall through to a plain add form
        # rather than querying (or crashing on) nonsense ranges.
        client.force_login(users["editor"])
        response = client.get(
            reverse("newsletters:issue_add", args=[publication.pk]),
            {"year": "99999", "month": "99"},
        )
        assert response.status_code == 200
        assert "newsletters/manage/issue_form.html" in template_names(response)


class TestIssueEdit:
    def test_metadata_only_update_keeps_existing_pdf(
        self, client, users, publication, make_issue
    ):
        issue = make_issue(year=2025, month=12, headline="Old headline")
        old_name = issue.pdf.name
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(issue, headline="New headline"),
        )
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.headline == "New headline"
        assert issue.pdf.name == old_name
        assert issue.updated_by_id == users["editor"].pk
        # A metadata-only edit must never retire anything.
        assert not RetiredNewsletterPDF.objects.exists()

    def test_replacement_swaps_pdf_and_retires_old_object_for_recovery(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        old_name = issue.pdf.name
        storage = storages["newsletters"]
        assert storage.exists(old_name)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(issue, pdf=pdf_upload(name="january.pdf")),
        )
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.pdf.name != old_name
        # The old object survives for the recovery window ...
        assert storage.exists(old_name)
        retired = RetiredNewsletterPDF.objects.get()
        assert retired.object_name == old_name
        assert retired.issue_id == issue.pk
        # ... and the new object is in private storage.
        assert storage.exists(issue.pdf.name)

    def test_legacy_retained_object_is_never_retired(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        old_name = issue.pdf.name
        NewsletterIssueSource.objects.create(
            issue=issue, bucket="legacy-bucket", object_key=old_name
        )
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(issue, pdf=pdf_upload(name="replacement.pdf")),
        )
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.pdf.name != old_name
        assert not RetiredNewsletterPDF.objects.exists()
        assert storages["newsletters"].exists(old_name)

    def test_object_shared_with_another_issue_is_never_retired(
        self, client, users, publication, make_issue
    ):
        issue = make_issue(year=2025, month=12)
        twin = make_issue(year=2025, month=12, edition_order=2)
        shared_name = issue.pdf.name
        # Simulate the twin pointing at the same stored object (e.g. a
        # half-migrated duplicate); retiring it would break the twin.
        NewsletterIssue.objects.filter(pk=twin.pk).update(pdf=shared_name)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(issue, pdf=pdf_upload(name="replacement.pdf")),
        )
        assert response.status_code == 302
        assert not RetiredNewsletterPDF.objects.exists()
        assert storages["newsletters"].exists(shared_name)


class TestEditFormRendersWithExistingPdf:
    """Regression: the edit form must render for issues that already have a
    PDF without probing the private storage's url() (it raises
    NotImplementedError) — the widget is a plain FileInput and the current
    file is linked via the authorized issue_pdf endpoint instead."""

    STORAGE_URL_MARKERS = ("m2s-newsletters", "storage.googleapis.com")

    def assert_no_storage_url(self, response, issue):
        content = response.content.decode()
        assert issue.pdf.name not in content
        for marker in self.STORAGE_URL_MARKERS:
            assert marker not in content

    def test_get_renders_for_draft_issue_with_existing_pdf(
        self, client, users, publication, make_issue
    ):
        issue = make_issue(status=NewsletterIssue.STATUS_DRAFT)
        client.force_login(users["editor"])
        response = client.get(reverse("newsletters:issue_edit", args=[issue.pk]))
        assert response.status_code == 200
        self.assert_no_storage_url(response, issue)
        content = response.content.decode()
        assert 'type="file"' in content
        # The current file is offered through the authorized download route.
        assert reverse("newsletters:issue_pdf", args=[issue.pk]) in content

    def test_get_renders_for_published_issue_with_existing_pdf(
        self, client, users, publication, make_issue
    ):
        issue = make_issue(status=NewsletterIssue.STATUS_PUBLISHED)
        client.force_login(users["editor"])
        response = client.get(reverse("newsletters:issue_edit", args=[issue.pk]))
        assert response.status_code == 200
        self.assert_no_storage_url(response, issue)
        assert 'type="file"' in response.content.decode()

    def test_invalid_post_rerenders_with_existing_pdf(
        self, client, users, publication, make_issue
    ):
        """Rerendering an invalid POST binds the instance's PDF again — the
        path the ClearableFileInput default used to crash on."""
        issue = make_issue()
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(
                issue,
                headline="",
                pdf=pdf_upload(name="notes.txt", content=b"not a pdf"),
            ),
        )
        assert response.status_code == 200
        self.assert_no_storage_url(response, issue)
        content = response.content.decode()
        assert "This file is not a PDF" in content
        assert 'type="file"' in content

    def test_admin_change_form_renders_with_existing_pdf(
        self, client, users, publication, make_issue
    ):
        """The admin change form must not crash either: its default
        FileField widget also probes value.url."""
        issue = make_issue()
        client.force_login(users["superuser"])
        response = client.get(
            reverse("admin:newsletters_newsletterissue_change", args=[issue.pk])
        )
        assert response.status_code == 200
        self.assert_no_storage_url(response, issue)
        assert 'type="file"' in response.content.decode()

    def test_publication_admin_change_form_uses_tinymce(
        self, client, users, publication
    ):
        """The interim admin matches the web config UI: intro_content is
        edited with the same minimal TinyMCE widget, not a bare textarea."""
        client.force_login(users["superuser"])
        response = client.get(
            reverse(
                "admin:newsletters_newsletterpublication_change",
                args=[publication.pk],
            )
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert "tinymce" in content.lower()
        assert 'id="id_intro_content"' in content


class TestPublishUnpublish:
    def test_write_actions_are_post_only(self, client, users, publication, make_issue):
        issue = make_issue()
        client.force_login(users["editor"])
        for name in ("issue_publish", "issue_unpublish", "issue_move"):
            response = client.get(reverse(f"newsletters:{name}", args=[issue.pk]))
            assert response.status_code == 405, name

    def test_publish_stamps_actor_and_timestamp(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        assert issue.status == NewsletterIssue.STATUS_DRAFT
        client.force_login(users["editor"])
        response = client.post(reverse("newsletters:issue_publish", args=[issue.pk]))
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_PUBLISHED
        assert issue.published_by_id == users["editor"].pk
        assert issue.published_at is not None

    def test_unpublish_reverts_to_draft(self, client, users, publication, make_issue):
        issue = make_issue(status=NewsletterIssue.STATUS_PUBLISHED)
        client.force_login(users["editor"])
        response = client.post(reverse("newsletters:issue_unpublish", args=[issue.pk]))
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_DRAFT
        assert issue.published_at is None

    def test_publish_without_pdf_reports_error_and_stays_draft(
        self, client, users, publication
    ):
        issue = NewsletterIssue.objects.create(
            publication=publication, year=2025, month=10, pdf=""
        )
        client.force_login(users["editor"])
        response = client.post(reverse("newsletters:issue_publish", args=[issue.pk]))
        assert response.status_code == 302
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_DRAFT
        # MESSAGE_TAGS remaps ERROR to "danger" (settings.py), so level_tag
        # is the Bootstrap tag, not the Django level name.
        errors = [
            m for m in get_messages(response.wsgi_request) if m.level_tag == "danger"
        ]
        assert errors, "expected an error message for the failed publish"


class TestIssueMove:
    @pytest.fixture
    def editions(self, make_issue):
        first = make_issue(year=2025, month=12, edition_order=1)
        second = make_issue(year=2025, month=12, edition_order=2)
        third = make_issue(year=2025, month=12, edition_order=3)
        return first, second, third

    def _order_of(self, issue):
        issue.refresh_from_db()
        return issue.edition_order

    def test_move_newer_swaps_adjacent_editions(self, client, users, editions):
        first, second, third = editions
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[second.pk]),
            {"direction": "newer"},
        )
        assert response.status_code == 302
        assert self._order_of(second) == 3
        assert self._order_of(third) == 2
        assert self._order_of(first) == 1

    def test_move_stamps_updated_at_and_by_on_both_rows(self, client, users, editions):
        """Reordering stamps both swapped rows.

        The swap uses QuerySet.update(), which never fires auto_now, so the
        stamps must be explicit or edit-tracking (e.g. the legacy import's
        rollback check) would miss the reorder entirely.
        """
        first, second, _third = editions
        before = {issue.pk: issue.updated_at for issue in editions}
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[first.pk]),
            {"direction": "newer"},
        )
        assert response.status_code == 302
        first.refresh_from_db()
        second.refresh_from_db()
        # Both the reordered issue and the swapped sibling carry the stamps.
        assert first.updated_by_id == users["editor"].pk
        assert second.updated_by_id == users["editor"].pk
        assert first.updated_at > before[first.pk]
        assert second.updated_at > before[second.pk]

    def test_move_older_swaps_adjacent_editions(self, client, users, editions):
        first, second, third = editions
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[third.pk]),
            {"direction": "older"},
        )
        assert response.status_code == 302
        assert self._order_of(third) == 2
        assert self._order_of(second) == 3

    def test_edge_move_leaves_orders_unchanged(
        self, client, users, editions, make_issue
    ):
        _first, _second, third = editions
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[third.pk]),
            {"direction": "newer"},
        )
        assert response.status_code == 302
        assert self._order_of(third) == 3
        infos = [
            m for m in get_messages(response.wsgi_request) if m.level_tag == "info"
        ]
        assert infos, "expected an edge-of-month info message"

    def test_invalid_direction_is_rejected(self, client, users, editions):
        first, _second, _third = editions
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[first.pk]),
            {"direction": "sideways"},
        )
        assert response.status_code == 302
        assert self._order_of(first) == 1
        errors = [
            m for m in get_messages(response.wsgi_request) if m.level_tag == "danger"
        ]
        assert errors

    def test_list_disables_arrows_without_adjacent_edition(
        self, client, users, publication, editions, make_issue
    ):
        """Move arrows are disabled when no sibling edition exists to swap
        with, so the common single-edition month renders no dead buttons."""
        solo = make_issue(year=2025, month=11, edition_order=1)
        first, _second, third = editions  # December, orders 1..3
        client.force_login(users["editor"])
        response = client.get(
            reverse("newsletters:manage_issue_list", args=[publication.pk])
        )
        assert response.status_code == 200
        by_pk = {issue.pk: issue for issue in response.context["issues"]}
        # Newest edition of December: no newer sibling, one older.
        assert by_pk[third.pk].has_newer is False
        assert by_pk[third.pk].has_older is True
        # Oldest edition of December: the mirror image.
        assert by_pk[first.pk].has_newer is True
        assert by_pk[first.pk].has_older is False
        # A month with a single edition: both arrows disabled, and the
        # template can say why.
        assert by_pk[solo.pk].has_newer is False
        assert by_pk[solo.pk].has_older is False
        assert by_pk[solo.pk].solo_edition is True

        content = response.content.decode()
        # Four of the eight arrows are disabled: up on `third`, down on
        # `first`, and both on the solo edition.
        assert content.count("aria-disabled") == 4
        assert "Only edition this month" in content
        assert "Already the newest edition this month" in content
        assert "Already the oldest edition this month" in content

    def test_move_never_crosses_months(self, client, users, publication, make_issue):
        december = make_issue(year=2025, month=12, edition_order=1)
        january = make_issue(year=2026, month=1, edition_order=1)
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_move", args=[december.pk]),
            {"direction": "newer"},
        )
        assert response.status_code == 302
        assert self._order_of(december) == 1
        assert self._order_of(january) == 1


class TestPurgeRetiredCommand:
    """The purge command is the only code path that deletes retired objects."""

    def retired_row(self, issue, days_ago, object_name=None):
        """Create a retirement row (optionally with its own stored object)."""
        storage = storages["newsletters"]
        name = object_name or storage.save(
            "retired.pdf", SimpleUploadedFile("old.pdf", PDF_BYTES)
        )
        row = RetiredNewsletterPDF.objects.create(issue=issue, object_name=name)
        RetiredNewsletterPDF.objects.filter(pk=row.pk).update(
            retired_at=timezone.now() - timedelta(days=days_ago)
        )
        return row, name

    def test_dry_run_changes_nothing(self, capsys, publication, make_issue):
        issue = make_issue()
        row, name = self.retired_row(issue, days_ago=60)
        call_command("purge_retired_newsletter_pdfs")
        out = capsys.readouterr().out
        assert "WOULD DELETE" in out
        assert storages["newsletters"].exists(name)
        assert RetiredNewsletterPDF.objects.filter(pk=row.pk).exists()

    def test_apply_deletes_expired_object_and_row(
        self, capsys, publication, make_issue
    ):
        issue = make_issue()
        row, name = self.retired_row(issue, days_ago=60)
        call_command("purge_retired_newsletter_pdfs", apply=True)
        out = capsys.readouterr().out
        assert "DELETED" in out
        assert not storages["newsletters"].exists(name)
        assert not RetiredNewsletterPDF.objects.filter(pk=row.pk).exists()

    def test_rows_within_the_window_are_untouched(
        self, capsys, publication, make_issue
    ):
        issue = make_issue()
        row, name = self.retired_row(issue, days_ago=1)
        call_command("purge_retired_newsletter_pdfs", apply=True)
        out = capsys.readouterr().out
        assert "DELETED" not in out
        assert storages["newsletters"].exists(name)
        assert RetiredNewsletterPDF.objects.filter(pk=row.pk).exists()

    def test_object_still_referenced_by_an_issue_is_skipped(
        self, capsys, publication, make_issue
    ):
        issue = make_issue()
        # Bypass the model's reference check to simulate a corrupt row: the
        # object is a current issue's PDF and must never be deleted.
        row, _ = self.retired_row(issue, days_ago=60, object_name=issue.pdf.name)
        call_command("purge_retired_newsletter_pdfs", apply=True)
        out = capsys.readouterr().out
        assert "SKIP" in out
        assert storages["newsletters"].exists(issue.pdf.name)
        assert RetiredNewsletterPDF.objects.filter(pk=row.pk).exists()

    def test_negative_window_is_rejected(self, capsys, publication, make_issue):
        issue = make_issue()
        row, name = self.retired_row(issue, days_ago=60)
        call_command("purge_retired_newsletter_pdfs", apply=True, older_than_days=-1)
        err = capsys.readouterr().err
        assert "negative" in err
        assert storages["newsletters"].exists(name)
        assert RetiredNewsletterPDF.objects.filter(pk=row.pk).exists()


# Minimal valid 1x1 transparent PNG for logo-upload tests: the form's
# ImageField validates through Pillow, so fake bytes would be rejected.
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def logo_upload(name="logo.png", content=PNG_BYTES):
    return SimpleUploadedFile(name, content, content_type="image/png")


class TestPublicationConfigure:
    """Webmaster configuration with the issue #1374 logo and rich intro."""

    def test_create_accepts_logo_and_sanitizes_rich_intro(self, client, users, db):
        client.force_login(users["webmaster"])
        page = Page.objects.create(title="Second", slug="newsletter-manage-2")
        response = client.post(
            reverse("newsletters:configure_create"),
            {
                "page": page.pk,
                "display_name": "Second Pub",
                "intro_content": (
                    "<h2>Welcome</h2><p><img src='/media/a.png' alt='A'></p>"
                    "<script>alert(1)</script>"
                ),
                "logo": logo_upload(),
                "enabled": "on",
            },
        )
        assert response.status_code == 302
        pub = NewsletterPublication.objects.get(display_name="Second Pub")
        # Headings and images survive; scripts never do.
        assert "<h2>Welcome</h2>" in pub.intro_content
        assert "<img" in pub.intro_content
        assert "<script" not in pub.intro_content
        # Truthiness first: logo is nullable, and a set logo with a path
        # is the precondition for the path assertion below.
        logo = pub.logo
        assert logo and logo.name
        assert logo.name.startswith("newsletters/logos/")

    def test_edit_without_new_upload_keeps_existing_logo(
        self, client, users, publication
    ):
        publication.logo.save("masthead.png", logo_upload(), save=True)
        logo_name = publication.logo.name
        client.force_login(users["webmaster"])
        response = client.post(
            reverse("newsletters:configure_edit", args=[publication.pk]),
            {
                "page": publication.page.pk,
                "display_name": "Skylines",
                "intro_content": "",
                # logo-clear unchecked, no new file: the stored logo stays.
                "enabled": "on",
            },
        )
        assert response.status_code == 302
        publication.refresh_from_db()
        assert publication.logo.name == logo_name
        # The stored file must survive too, not just the DB reference.
        assert default_storage.exists(logo_name)

    # Logo deletion is deferred to transaction.on_commit (issue #1374
    # review), so the deletion assertions below need a real committing
    # database; plain TestCase would never run the callbacks.

    @pytest.mark.django_db(transaction=True)
    def test_edit_can_clear_the_logo(self, client, users, publication):
        publication.logo.save("masthead.png", logo_upload(), save=True)
        old_name = publication.logo.name
        client.force_login(users["webmaster"])
        response = client.post(
            reverse("newsletters:configure_edit", args=[publication.pk]),
            {
                "page": publication.page.pk,
                "display_name": "Skylines",
                "intro_content": "",
                "logo-clear": "on",
                "enabled": "on",
            },
        )
        assert response.status_code == 302
        publication.refresh_from_db()
        assert not publication.logo
        # The replaced object is removed from public media, not left
        # fetchable by its old URL.
        assert not default_storage.exists(old_name)

    @pytest.mark.django_db(transaction=True)
    def test_edit_replacing_logo_deletes_previous_file(
        self, client, users, publication
    ):
        publication.logo.save("masthead.png", logo_upload(), save=True)
        old_name = publication.logo.name
        assert default_storage.exists(old_name)
        client.force_login(users["webmaster"])
        response = client.post(
            reverse("newsletters:configure_edit", args=[publication.pk]),
            {
                "page": publication.page.pk,
                "display_name": "Skylines",
                "intro_content": "",
                "logo": logo_upload(name="new-logo.png"),
                "enabled": "on",
            },
        )
        assert response.status_code == 302
        publication.refresh_from_db()
        assert publication.logo.name != old_name
        assert default_storage.exists(publication.logo.name)
        assert not default_storage.exists(old_name)

    @pytest.mark.django_db(transaction=True)
    def test_edit_rollback_keeps_old_logo_file(self, client, users, publication):
        # A rolled-back edit must not have destroyed the old logo: the
        # deletion callback is registered but never runs.
        publication.logo.save("masthead.png", logo_upload(), save=True)
        old_name = publication.logo.name
        client.force_login(users["webmaster"])

        class Rollback(Exception):
            pass

        with pytest.raises(Rollback):
            with transaction.atomic():
                response = client.post(
                    reverse("newsletters:configure_edit", args=[publication.pk]),
                    {
                        "page": publication.page.pk,
                        "display_name": "Skylines",
                        "intro_content": "",
                        "logo-clear": "on",
                        "enabled": "on",
                    },
                )
                assert response.status_code == 302
                raise Rollback

        publication.refresh_from_db()
        assert publication.logo.name == old_name
        assert default_storage.exists(old_name)

    def test_create_rejects_non_image_logo(self, client, users, db):
        """A fake PNG that Pillow cannot open fails ImageField validation."""
        client.force_login(users["webmaster"])
        page = Page.objects.create(title="Third", slug="newsletter-manage-3")
        response = client.post(
            reverse("newsletters:configure_create"),
            {
                "page": page.pk,
                "display_name": "Third Pub",
                "intro_content": "",
                # Content type says image/png, but the bytes are not an image.
                "logo": SimpleUploadedFile(
                    "evil.png", b"<script>not an image", content_type="image/png"
                ),
                "enabled": "on",
            },
        )
        # Invalid form re-renders (200) and creates nothing.
        assert response.status_code == 200
        assert not NewsletterPublication.objects.filter(
            display_name="Third Pub"
        ).exists()


class TestIssueRichTextSummary:
    """The issue form's summary keeps the issue #1374 allowlist."""

    def test_headings_and_images_survive_issue_save(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:issue_edit", args=[issue.pk]),
            edit_data(
                issue,
                summary=(
                    "<h2>Club news</h2><img src='/media/a.png' alt='A'>"
                    "<img src='x.png' onerror='alert(1)'>"
                ),
            ),
        )
        assert response.status_code == 302
        issue.refresh_from_db()
        assert "<h2>Club news</h2>" in issue.summary
        assert 'src="/media/a.png"' in issue.summary
        assert "onerror" not in issue.summary
        assert "alert" not in issue.summary
