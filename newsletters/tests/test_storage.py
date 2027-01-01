"""Storage backend and system-check tests for newsletter PDF storage.

Newsletter PDFs must live in genuinely private storage regardless of the
publication's audience (issue #1235): obfuscated filenames in the public
bucket are insufficient, so both backends fail closed on misconfiguration
and never expose a direct storage URL.
"""

import os
import stat

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile

from manage2soar.storage_backends import (
    NewsletterPDFGCS,
    NewsletterPrivateFileSystemStorage,
)
from newsletters.checks import check_newsletter_storage

pytestmark = pytest.mark.django_db


class TestNewsletterPDFGCS:
    def test_requires_dedicated_bucket(self, settings):
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = None
        with pytest.raises(ImproperlyConfigured, match="GS_NEWSLETTER_BUCKET_NAME"):
            NewsletterPDFGCS()

    def test_rejects_public_bucket(self, settings):
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = "public-media"
        with pytest.raises(ImproperlyConfigured, match="distinct"):
            NewsletterPDFGCS()

    def test_configures_private_options(self, settings):
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = "newsletter-private"
        settings.CLUB_PREFIX = "ssc"
        storage = NewsletterPDFGCS()
        assert storage.bucket_name == "newsletter-private"
        assert storage.location == "newsletters/ssc"
        assert storage.default_acl is None
        assert storage.querystring_auth is True
        assert storage.file_overwrite is False
        assert (
            storage.object_parameters["cache_control"] == "private, no-store, max-age=0"
        )

    def test_never_exposes_direct_urls(self, settings):
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = "newsletter-private"
        storage = NewsletterPDFGCS()
        with pytest.raises(NotImplementedError):
            storage.url("newsletters/ssc/2025-12/issue.pdf")


class TestNewsletterPrivateFileSystemStorage:
    def test_rejects_root_inside_media_root(self, settings, tmp_path):
        media = tmp_path / "media"
        media.mkdir()
        settings.MEDIA_ROOT = str(media)
        settings.STATIC_ROOT = str(tmp_path / "static")
        settings.BASE_DIR = str(tmp_path / "base")
        # The root comes from NEWSLETTER_STORAGE_ROOT; a caller-supplied
        # location kwarg is overwritten, so misrouted roots must be set here.
        settings.NEWSLETTER_STORAGE_ROOT = str(media / "newsletters")
        with pytest.raises(ImproperlyConfigured, match="MEDIA_ROOT"):
            NewsletterPrivateFileSystemStorage()

    def test_rejects_root_containing_media_root(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path / "srv" / "media")
        settings.STATIC_ROOT = str(tmp_path / "srv" / "static")
        settings.BASE_DIR = str(tmp_path / "srv" / "base")
        settings.NEWSLETTER_STORAGE_ROOT = str(tmp_path / "srv")
        with pytest.raises(ImproperlyConfigured, match="MEDIA_ROOT"):
            NewsletterPrivateFileSystemStorage()

    def test_creates_private_root_and_writes_0600_files(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path / "media")
        settings.STATIC_ROOT = str(tmp_path / "static")
        settings.BASE_DIR = str(tmp_path / "base")
        root = tmp_path / "private-newsletters"
        settings.NEWSLETTER_STORAGE_ROOT = str(root)
        storage = NewsletterPrivateFileSystemStorage()
        name = storage.save("issue.pdf", ContentFile(b"%PDF-1.7 test"))
        assert stat.S_IMODE(os.stat(root).st_mode) & 0o077 == 0
        assert stat.S_IMODE(os.stat(storage.path(name)).st_mode) & 0o077 == 0

    def test_never_exposes_direct_urls(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path / "media")
        settings.STATIC_ROOT = str(tmp_path / "static")
        settings.BASE_DIR = str(tmp_path / "base")
        settings.NEWSLETTER_STORAGE_ROOT = str(tmp_path / "private-newsletters")
        storage = NewsletterPrivateFileSystemStorage()
        with pytest.raises(NotImplementedError):
            storage.url("issue.pdf")


class TestNewsletterStorageChecks:
    def test_missing_alias_reported(self, settings):
        settings.STORAGES = {}
        settings.GS_BUCKET_NAME = None
        errors = check_newsletter_storage(None)
        assert any(e.id == "newsletters.E003" for e in errors)

    def test_gcs_mode_requires_newsletter_bucket(self, settings):
        settings.STORAGES = {
            "newsletters": {"BACKEND": "manage2soar.storage_backends.NewsletterPDFGCS"}
        }
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = None
        errors = check_newsletter_storage(None)
        assert any(e.id == "newsletters.E001" for e in errors)

    def test_gcs_mode_rejects_shared_bucket(self, settings):
        settings.STORAGES = {
            "newsletters": {"BACKEND": "manage2soar.storage_backends.NewsletterPDFGCS"}
        }
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = "public-media"
        errors = check_newsletter_storage(None)
        assert any(e.id == "newsletters.E002" for e in errors)

    def test_clean_configuration_passes(self, settings):
        settings.STORAGES = {
            "newsletters": {"BACKEND": "manage2soar.storage_backends.NewsletterPDFGCS"}
        }
        settings.GS_BUCKET_NAME = "public-media"
        settings.GS_NEWSLETTER_BUCKET_NAME = "newsletter-private"
        assert check_newsletter_storage(None) == []

    def test_local_mode_passes_without_gcs_settings(self, settings):
        settings.STORAGES = {
            "newsletters": {
                "BACKEND": "manage2soar.storage_backends."
                "NewsletterPrivateFileSystemStorage"
            }
        }
        settings.GS_BUCKET_NAME = None
        assert check_newsletter_storage(None) == []


def test_storage_can_be_built_again_after_a_test_overrides_storages(settings):
    """The alias must survive Django dropping its cached storages (issue #1418).

    Overriding ``STORAGES`` empties that cache. A test that then renders
    ``NewsletterIssue``, such as one that runs migrations, builds the
    "newsletters" storage with ``DEBUG`` off, which needs a storage root.
    The root ``conftest.py`` gives the test run one.
    """
    from django.core.files.storage import storages

    from newsletters.models import newsletter_pdf_storage

    assert settings.DEBUG is False
    # The backend is named so that the test does not depend on whether the
    # environment selects the Google Cloud Storage aliases.
    settings.STORAGES = {
        **settings.STORAGES,
        "newsletters": {
            "BACKEND": "manage2soar.storage_backends.NewsletterPrivateFileSystemStorage"
        },
    }
    assert "newsletters" not in storages._storages

    assert isinstance(newsletter_pdf_storage(), NewsletterPrivateFileSystemStorage)


def test_alias_is_the_field_storage_after_a_test_overrode_storages():
    """Runs after the test above, whose override left Django's storage cache
    empty, so the alias would be built anew.

    The root ``conftest.py`` puts the field's storage back before each test,
    so a PDF saved through the field is found through the alias.
    """
    from django.core.files.storage import storages

    from newsletters.models import NewsletterIssue

    assert storages["newsletters"] is NewsletterIssue._meta.get_field("pdf").storage
