"""Model tests for the newsletter publishing models (issue #1235).

Covers edition ordering, publish/unpublish gating, leap-year-aware day
validation, sanitize-on-save behaviour, the PROTECT anchor, and provenance
identity constraints.
"""

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.storage import StorageHandler, storages
from django.core.files.storage.handler import InvalidStorageError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError

from cms.models import Page
from newsletters.models import (
    NewsletterImportBatch,
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
)

pytestmark = pytest.mark.django_db


def pdf_file(content=b"%PDF-1.7 test newsletter", name="issue.pdf"):
    return ContentFile(content, name=name)


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter", slug="newsletter-test")
    return NewsletterPublication.objects.create(page=page, enabled=True)


@pytest.fixture
def issue(publication):
    instance = NewsletterIssue(
        publication=publication, year=2025, month=12, edition_order=1
    )
    instance.pdf.save("december.pdf", pdf_file())
    instance.save()
    return instance


class TestNewsletterIssueValidation:
    def test_publish_requires_pdf(self, publication, make_member):
        issue = NewsletterIssue(publication=publication, year=2025, month=1)
        with pytest.raises(ValidationError):
            issue.publish(make_member("ed"))

    def test_publish_rejects_non_pdf_content(self, publication, make_member):
        issue = NewsletterIssue(publication=publication, year=2025, month=2)
        issue.pdf.save("fake.pdf", pdf_file(content=b"PK\x03\x04not a pdf"))
        issue.save()
        with pytest.raises(ValidationError):
            issue.publish(make_member("ed2"))
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_DRAFT

    def test_publish_stamps_actor_and_timestamp(self, publication, make_member):
        user = make_member("ed3")
        issue = NewsletterIssue(publication=publication, year=2025, month=3)
        issue.pdf.save("march.pdf", pdf_file())
        issue.save()
        issue.publish(user)
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_PUBLISHED
        assert issue.published_by_id == user.pk
        assert issue.published_at is not None

    def test_unpublish_clears_publication_stamp(self, publication, make_member):
        user = make_member("ed4")
        issue = NewsletterIssue(publication=publication, year=2025, month=4)
        issue.pdf.save("april.pdf", pdf_file())
        issue.save()
        issue.publish(user)
        issue.unpublish()
        issue.refresh_from_db()
        assert issue.status == NewsletterIssue.STATUS_DRAFT
        assert issue.published_at is None

    @pytest.mark.parametrize(
        "year,month,day,valid",
        [
            (2024, 2, 29, True),  # leap year
            (2023, 2, 29, False),  # not a leap year
            (2000, 2, 29, True),  # century leap year
            (1900, 2, 29, False),  # non-leap century
            (2025, 4, 31, False),  # April has 30 days
            (2025, 1, 31, True),
        ],
    )
    def test_publication_day_leap_year_aware(
        self, publication, year, month, day, valid
    ):
        issue = NewsletterIssue(
            publication=publication, year=year, month=month, publication_day=day
        )
        if valid:
            issue.clean()
        else:
            with pytest.raises(ValidationError):
                issue.clean()

    def test_duplicate_edition_order_rejected(self, issue):
        duplicate = NewsletterIssue(
            publication=issue.publication,
            year=issue.year,
            month=issue.month,
            edition_order=issue.edition_order,
        )
        # save=False: FieldFile.save() would persist the instance itself.
        duplicate.pdf.save("dup.pdf", pdf_file(), save=False)
        with pytest.raises(IntegrityError), transaction.atomic():
            duplicate.save()


class TestPdfReplacementOnPublishedIssue:
    """Regression cover for the published-issue upload-closing bug.

    A ModelForm's ``_post_clean()`` assigns the freshly uploaded file to the
    instance and only then runs model ``clean()``; for a published issue the
    magic-header check reads that same, still-uncommitted upload. Validating
    must leave the caller-owned upload open and rewound so ``instance.save()``
    can persist it afterwards (review finding on PR #1266).
    """

    @pytest.mark.parametrize("upload_kind", ["in-memory", "temp-file"])
    def test_replacing_pdf_keeps_upload_saveable(
        self, publication, make_member, tmp_path, upload_kind
    ):
        issue = NewsletterIssue(publication=publication, year=2025, month=8)
        issue.pdf.save("august.pdf", pdf_file(b"%PDF-1.7 original"))
        issue.save()
        issue.publish(make_member(f"ed-{upload_kind}"))

        replacement = b"%PDF-1.7 replacement edition"
        if upload_kind == "in-memory":
            upload = SimpleUploadedFile(
                "august-v2.pdf", replacement, content_type="application/pdf"
            )
        else:
            upload_path = tmp_path / "august-v2.pdf"
            upload_path.write_bytes(replacement)
            upload = File(upload_path.open("rb"), name="august-v2.pdf")

        # Mirror ModelForm._post_clean(): the upload is assigned before
        # clean() runs, so validation sees an uncommitted FieldFile.
        issue.pdf = upload
        issue.clean()

        # The caller-owned upload must survive validation untouched.
        assert not upload.closed

        issue.save()
        issue.refresh_from_db()
        stored_name = issue.pdf.name
        assert stored_name is not None
        with issue.pdf.storage.open(stored_name, "rb") as stored:
            assert stored.read() == replacement

    @pytest.mark.parametrize("content", [b"%PDF-1.7 ok", b"PK\x03\x04not a pdf"])
    def test_magic_header_check_leaves_upload_position_reset(
        self, publication, content
    ):
        # The peek must rewind the upload even when the header check fails,
        # so the storage save writes the full file from offset 0.
        issue = NewsletterIssue(publication=publication, year=2025, month=9)
        upload = SimpleUploadedFile("september.pdf", content)
        issue.pdf = upload
        issue.pdf_has_magic_header()
        assert upload.tell() == 0


class TestEditionOrdering:
    def test_next_edition_order_sequences_within_month(self, publication):
        assert NewsletterIssue.next_edition_order(publication, 2025, 5) == 1
        first = NewsletterIssue(publication=publication, year=2025, month=5)
        first.pdf.save("may-1.pdf", pdf_file())
        first.save()
        assert NewsletterIssue.next_edition_order(publication, 2025, 5) == 2

    def test_next_edition_order_independent_per_month(self, publication):
        first = NewsletterIssue(publication=publication, year=2025, month=5)
        first.pdf.save("may.pdf", pdf_file())
        first.save()
        assert NewsletterIssue.next_edition_order(publication, 2025, 6) == 1

    def test_default_ordering_newest_first_edition_last_first(self, publication):
        for year, month, order in [(2024, 6, 1), (2025, 1, 1), (2025, 1, 2)]:
            issue = NewsletterIssue(
                publication=publication, year=year, month=month, edition_order=order
            )
            issue.pdf.save(f"{year}-{month}-{order}.pdf", pdf_file())
            issue.save()
        ordered = [
            (i.year, i.month, i.edition_order)
            for i in NewsletterIssue.objects.filter(publication=publication)
        ]
        assert ordered == [(2025, 1, 2), (2025, 1, 1), (2024, 6, 1)]


class TestSanitizeOnSave:
    def test_issue_summary_sanitized_on_save(self, publication):
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=7,
            summary='<script>alert(1)</script><b>Social</b> <a href="javascript:x()">fly</a>',
        )
        issue.pdf.save("july.pdf", pdf_file())
        issue.save()
        issue.refresh_from_db()
        assert "<script>" not in issue.summary
        assert "javascript:" not in issue.summary
        assert "<b>Social</b>" in issue.summary

    def test_publication_intro_sanitized_on_save(self):
        page = Page.objects.create(title="NL2", slug="newsletter-test-2")
        pub = NewsletterPublication.objects.create(
            page=page, intro_content='<iframe src="//evil"></iframe><p>Welcome</p>'
        )
        pub.refresh_from_db()
        assert "<iframe" not in pub.intro_content
        assert "<p>Welcome</p>" in pub.intro_content

    def test_headings_and_images_survive_sanitization_on_save(self, publication):
        """Issue #1374: headings and allowlisted images pass sanitize-on-save."""
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=8,
            summary="<h2>Club news</h2><img src='/media/newsletters/a.png' alt='A'>",
        )
        issue.pdf.save("august.pdf", pdf_file())
        issue.save()
        issue.refresh_from_db()
        assert "<h2>Club news</h2>" in issue.summary
        assert "<img" in issue.summary
        assert 'src="/media/newsletters/a.png"' in issue.summary

    def test_img_event_handlers_stripped_on_save(self, publication):
        issue = NewsletterIssue(
            publication=publication,
            year=2025,
            month=9,
            summary="<img src='/media/a.png' onerror='alert(1)'>",
        )
        issue.pdf.save("september.pdf", pdf_file())
        issue.save()
        issue.refresh_from_db()
        assert "onerror" not in issue.summary
        assert "alert" not in issue.summary


class TestLogoField:
    def test_logo_blank_by_default(self, publication):
        publication.refresh_from_db()
        assert not publication.logo

    def test_logo_saves_under_public_media_path(self, publication):
        publication.logo.save(
            "masthead.png", ContentFile(b"\x89PNG\r\n\x1a\nfake"), save=True
        )
        publication.refresh_from_db()
        assert publication.logo.name.startswith("newsletters/logos/")
        # Public media storage: url() resolves (the private newsletters
        # alias raises NotImplementedError instead).
        assert publication.logo.url.startswith(settings.MEDIA_URL)


class TestAnchorProtection:
    def test_deleting_anchor_page_is_protected(self, publication):
        with pytest.raises(ProtectedError):
            publication.page.delete()


class TestProvenance:
    def test_source_identity_is_bucket_and_object_key(self, publication, issue):
        NewsletterIssueSource.objects.create(
            issue=issue, bucket="legacy-bucket", object_key="ssc/media/old.pdf"
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            NewsletterIssueSource.objects.create(
                issue=issue, bucket="legacy-bucket", object_key="ssc/media/old.pdf"
            )

    def test_batch_labels_unique(self):
        NewsletterImportBatch.objects.create(label="batch-1")
        with pytest.raises(IntegrityError), transaction.atomic():
            NewsletterImportBatch.objects.create(label="batch-1")


class TestPdfStorageLocation:
    def test_pdf_lands_in_private_newsletter_storage(self, issue, tmp_path):
        # The bound storage must not be the public default/media storage.
        storage = storages["newsletters"]
        assert issue.pdf.storage is storage
        stored_path = storage.path(issue.pdf.name)
        assert not stored_path.startswith(str(tmp_path) + "/media")
        assert storage.exists(issue.pdf.name)

    def test_storage_never_exposes_direct_urls(self, issue):
        with pytest.raises(NotImplementedError):
            issue.pdf.url

    def test_upload_path_keyed_by_publication_and_month(self, publication):
        issue = NewsletterIssue(publication=publication, year=2025, month=11)
        issue.pdf.save("../../escape.pdf", pdf_file())
        stored_name = issue.pdf.name
        assert stored_name is not None
        assert stored_name.startswith(f"newsletters/issues/{publication.pk}/2025-11/")
        assert ".." not in stored_name.split("/")


def test_missing_alias_resolution_fails_loudly(publication):
    # If a deployment loses the "newsletters" STORAGES alias, resolving the
    # callable storage must fail loudly rather than silently falling back to
    # public default storage. (Field storage is bound at import time; this
    # covers any code path that resolves the alias per-call.)
    handler = StorageHandler(
        # StorageHandler accepts config dicts at runtime; its stubs only
        # describe the pre-instantiated Storage form.
        backends={  # type: ignore[arg-type]
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}
        }
    )
    with pytest.raises(InvalidStorageError):
        handler["newsletters"]
