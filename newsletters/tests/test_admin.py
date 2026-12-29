"""Admin regression tests for the newsletter app (issue #1374).

The interim admin screen exposes the model's new ``logo`` field
(``NewsletterPublicationAdminForm`` uses ``fields = "__all__"``), so it
must honour the same logo-file lifecycle as the web configuration UI: a
replaced, cleared, or deleted publication's logo is removed from public
media storage instead of lingering, fetchable at its old URL.
"""

import pytest
from django.contrib import admin
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse

from cms.models import Page
from newsletters.models import NewsletterPublication

pytestmark = pytest.mark.django_db

# Minimal valid 1x1 transparent PNG: ImageField validation runs through
# Pillow, so fake bytes would be rejected (same as test_manage_views).
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter HQ", slug="newsletter-manage")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )


@pytest.fixture
def admin_user(make_member):
    return make_member("admin-user", is_superuser=True)


def change_url(publication):
    return reverse(
        "admin:newsletters_newsletterpublication_change", args=[publication.pk]
    )


def change_data(publication, **overrides):
    """Valid change-form POST data mirroring the model's current values."""
    data = {
        "page": str(publication.page_id),
        "display_name": publication.display_name,
        "enabled": "on",
        "intro_content": publication.intro_content or "",
    }
    data.update(overrides)
    return data


class _Rollback(Exception):
    """Raised to force an enclosing ``transaction.atomic()`` block to roll back."""


class TestPublicationAdminLogoCleanup:
    # Logo deletion is deferred to transaction.on_commit, so the tests that
    # assert a file was deleted must run with a real committing database
    # (TransactionTestCase semantics); plain TestCase would never fire them.

    @pytest.mark.django_db(transaction=True)
    def test_admin_replacing_logo_deletes_previous_file(
        self, client, admin_user, publication
    ):
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        old_name = publication.logo.name
        client.force_login(admin_user)
        response = client.post(
            change_url(publication),
            change_data(
                publication,
                logo=SimpleUploadedFile("new.png", PNG_BYTES, "image/png"),
            ),
        )
        assert response.status_code == 302
        publication.refresh_from_db()
        logo = publication.logo
        assert logo and logo.name
        assert logo.name != old_name
        assert default_storage.exists(logo.name)
        assert not default_storage.exists(old_name)

    @pytest.mark.django_db(transaction=True)
    def test_admin_clearing_logo_deletes_file(self, client, admin_user, publication):
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        old_name = publication.logo.name
        client.force_login(admin_user)
        response = client.post(
            change_url(publication),
            change_data(publication, **{"logo-clear": "on"}),
        )
        assert response.status_code == 302
        publication.refresh_from_db()
        assert not publication.logo
        assert not default_storage.exists(old_name)

    def test_admin_saving_untouched_logo_keeps_file(
        self, client, admin_user, publication
    ):
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        logo_name = publication.logo.name
        client.force_login(admin_user)
        response = client.post(change_url(publication), change_data(publication))
        assert response.status_code == 302
        publication.refresh_from_db()
        assert publication.logo.name == logo_name
        assert default_storage.exists(logo_name)

    @pytest.mark.django_db(transaction=True)
    def test_admin_deleting_publication_deletes_logo_file(
        self, client, admin_user, publication
    ):
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        old_name = publication.logo.name
        client.force_login(admin_user)
        response = client.post(
            reverse(
                "admin:newsletters_newsletterpublication_delete",
                args=[publication.pk],
            ),
            {"post": "yes"},
        )
        assert response.status_code == 302
        assert not NewsletterPublication.objects.filter(pk=publication.pk).exists()
        assert not default_storage.exists(old_name)

    @pytest.mark.django_db(transaction=True)
    def test_admin_bulk_delete_deletes_logo_files(self, admin_user, publication):
        # The bulk changelist action uses delete_queryset (a single-query
        # delete that never calls delete_model), so it needs its own path.
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        old_name = publication.logo.name
        model_admin = admin.site._registry[NewsletterPublication]
        model_admin.delete_queryset(
            RequestFactory().get("/admin/newsletters/newsletterpublication/"),
            NewsletterPublication.objects.filter(pk=publication.pk),
        )
        assert not NewsletterPublication.objects.filter(pk=publication.pk).exists()
        assert not default_storage.exists(old_name)

    @pytest.mark.django_db(transaction=True)
    def test_admin_rollback_keeps_old_logo_file(self, client, admin_user, publication):
        # A rolled-back save must not have destroyed the old logo: the
        # deletion callback is registered but never runs.
        publication.logo.save(
            "masthead.png",
            SimpleUploadedFile("masthead.png", PNG_BYTES, content_type="image/png"),
            save=True,
        )
        old_name = publication.logo.name
        client.force_login(admin_user)

        with pytest.raises(_Rollback):
            with transaction.atomic():
                response = client.post(
                    change_url(publication),
                    change_data(publication, **{"logo-clear": "on"}),
                )
                assert response.status_code == 302
                raise _Rollback

        publication.refresh_from_db()
        assert publication.logo.name == old_name
        assert default_storage.exists(old_name)
