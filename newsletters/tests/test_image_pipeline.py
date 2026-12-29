"""Regression tests for the gated editorial-image pipeline (issue #1374 review).

Covers the publication-scoped TinyMCE upload endpoint
(``manage_image_upload``) — authorization, CSRF, Pillow validation, and
private-storage placement — the gated delivery view (``publication_media``)
including storage-backend failures (filesystem ``OSError`` and Google API
errors) and the manager-only preview path while a publication is disabled,
and the widget wiring that keeps newsletter editors off the generic
``/members/tinymce-upload/`` endpoint — including the explicit upload
disabling (no upload URL, no automatic uploads, no pasted data images)
on the publication-create form.
"""

from unittest import mock

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.shortcuts import resolve_url
from django.test import Client
from django.urls import reverse
from google.api_core.exceptions import Forbidden, ServiceUnavailable

from cms.models import Page, PageMemberPermission
from newsletters.models import NewsletterIssue, NewsletterPublication

pytestmark = pytest.mark.django_db

NO_STORE = "private, no-store"

# Minimal stand-in PDF for the issue-edit wiring test.
PDF_BYTES = b"%PDF-1.7 test newsletter"

# Minimal valid 1x1 transparent PNG (same constant as the other newsletter
# test modules): the upload endpoint validates through Pillow.
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

# A 1x1 GIF: a second decodable format, to prove the whitelist is not
# PNG-only and extensions derive from the decoded format.
GIF_BYTES = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)

SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">' b"</svg>"


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter HQ", slug="newsletter-images")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )


@pytest.fixture
def other_publication(db):
    page = Page.objects.create(title="Other Newsletter", slug="newsletter-other")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Other"
    )


@pytest.fixture
def users(make_member, publication, other_publication):
    """The access matrix for the image pipeline, plus a cross-publisher."""
    result = {
        "editor": make_member("img-editor"),
        "other_editor": make_member("img-other-editor"),
        "regular": make_member("img-regular"),
        "webmaster": make_member("img-webmaster"),
    }
    result["webmaster"].webmaster = True
    result["webmaster"].save()
    # The only member-level newsletter grant: the editor owns one
    # publication, not every publication.
    PageMemberPermission.objects.create(page=publication.page, member=result["editor"])
    PageMemberPermission.objects.create(
        page=other_publication.page, member=result["other_editor"]
    )
    return result


@pytest.fixture
def cleanup_images():
    """Remove stored editorial images (the private dev storage is a real dir)."""
    saved = []

    def _save(publication, name="photo.png", content=PNG_BYTES):
        object_name = f"newsletter-images/{publication.pk}/{name}"
        storages["newsletters"].save(object_name, ContentFile(content))
        saved.append(object_name)
        return object_name

    yield _save

    storage = storages["newsletters"]
    for object_name in saved:
        if storage.exists(object_name):
            storage.delete(object_name)


@pytest.fixture
def make_issue(publication):
    """Issue factory bound to the publication fixture (draft by default)."""

    def _make(
        year=2025,
        month=12,
        edition_order=1,
        status=NewsletterIssue.STATUS_DRAFT,
        **kwargs,
    ):
        issue = NewsletterIssue(
            publication=publication,
            year=year,
            month=month,
            edition_order=edition_order,
            status=status,
            **kwargs,
        )
        # The edit form only needs a saved instance; a minimal PDF stands in
        # for the real upload.
        issue.pdf.save("issue.pdf", SimpleUploadedFile("issue.pdf", PDF_BYTES))
        issue.save()
        return issue

    return _make


def upload_url(publication):
    return reverse("newsletters:manage_image_upload", args=[publication.pk])


def png_upload(name="photo.png", content=PNG_BYTES):
    return SimpleUploadedFile(name, content, content_type="image/png")


def post_upload(client, publication, upload):
    return client.post(upload_url(publication), {"file": upload})


class TestEditorialImageUpload:
    def test_upload_valid_png_lands_in_private_storage(
        self, client, users, publication
    ):
        client.force_login(users["editor"])
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 200
        assert response["Cache-Control"] == NO_STORE
        location = response.json()["location"]
        # The delivery URL keeps the URL pattern's trailing slash:
        # /newsletters/media/<pk>/<stored-name>/.
        prefix = f"/newsletters/media/{publication.pk}/"
        assert location.startswith(prefix)
        stored_name = location.removeprefix(prefix).rstrip("/")
        # The object name carries the sanitized upload base plus a token,
        # and the object lives in the private newsletters alias, not the
        # public media root.
        assert stored_name.startswith("photo-")
        assert stored_name.endswith(".png")
        storage = storages["newsletters"]
        stored = f"newsletter-images/{publication.pk}/{stored_name}"
        assert storage.exists(stored)
        assert storage.open(stored, "rb").read() == PNG_BYTES

    def test_upload_extension_derives_from_decoded_format(
        self, client, users, publication
    ):
        # A GIF sent under a .png filename must be stored with the decoded
        # format's extension, never the user-supplied one.
        client.force_login(users["editor"])
        response = post_upload(
            client, publication, png_upload(name="sneaky.png", content=GIF_BYTES)
        )
        assert response.status_code == 200
        location = response.json()["location"]
        stored_name = location.rstrip("/").rsplit("/", 1)[-1]
        # The .gif comes from the decoded format, not the sneaky .png name.
        assert stored_name.startswith("sneaky-")
        assert stored_name.endswith(".gif")

    def test_upload_allowed_for_webmaster(self, client, users, publication):
        client.force_login(users["webmaster"])
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 200
        assert "location" in response.json()

    def test_anonymous_redirected_to_login(self, client, publication):
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 302
        login_url = resolve_url(settings.LOGIN_URL)
        assert response["Location"].startswith(login_url)

    def test_member_without_grant_forbidden(self, client, users, publication):
        client.force_login(users["regular"])
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 403

    def test_editor_of_other_publication_forbidden(self, client, users, publication):
        # Editor grants are per publication: one publication's editor must
        # not upload to another's.
        client.force_login(users["other_editor"])
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 403

    def test_unknown_publication_404(self, client, users):
        client.force_login(users["editor"])
        response = client.post(
            reverse("newsletters:manage_image_upload", args=[999999]),
            {"file": png_upload()},
        )
        assert response.status_code == 404

    def test_get_not_allowed(self, client, users, publication):
        client.force_login(users["editor"])
        response = client.get(upload_url(publication))
        assert response.status_code == 405

    def test_missing_file_rejected(self, client, users, publication):
        client.force_login(users["editor"])
        response = client.post(upload_url(publication), {})
        assert response.status_code == 400
        assert "error" in response.json()

    def test_text_file_renamed_png_rejected(self, client, users, publication):
        client.force_login(users["editor"])
        response = post_upload(
            client,
            publication,
            SimpleUploadedFile("fake.png", b"not an image at all", "image/png"),
        )
        assert response.status_code == 400

    def test_svg_rejected(self, client, users, publication):
        # SVG is scriptable XML; the whitelist excludes it and Pillow cannot
        # identify it as an image format anyway.
        client.force_login(users["editor"])
        response = post_upload(
            client,
            publication,
            SimpleUploadedFile("vector.svg", SVG_BYTES, "image/svg+xml"),
        )
        assert response.status_code == 400

    def test_oversize_rejected(self, client, users, publication):
        from newsletters.manage_views import MAX_EDITORIAL_IMAGE_BYTES

        client.force_login(users["editor"])
        response = post_upload(
            client,
            publication,
            png_upload(content=PNG_BYTES + b"\x00" * (MAX_EDITORIAL_IMAGE_BYTES + 1)),
        )
        assert response.status_code == 400
        assert "too large" in response.json()["error"]

    def test_decompression_bomb_rejected(self, client, users, publication):
        # A tiny file whose IHDR declares enormous dimensions: Pillow's
        # bomb guard fires inside Image.open() (the pixel count exceeds
        # twice MAX_IMAGE_PIXELS) without allocating the pixel buffer.
        # DecompressionBombError is not an OSError/ValueError subclass,
        # so the view must catch it explicitly or this is a 500.
        import struct
        import zlib

        bomb = bytearray(PNG_BYTES)
        bomb[16:20] = struct.pack(">I", 20000)  # width
        bomb[20:24] = struct.pack(">I", 20000)  # height
        # IHDR CRC covers type + data; patching the dimensions invalidates
        # the stored CRC, so recompute it over bytes 12..29.
        bomb[29:33] = struct.pack(">I", zlib.crc32(bytes(bomb[12:29])))
        client.force_login(users["editor"])
        response = post_upload(client, publication, png_upload(content=bytes(bomb)))
        assert response.status_code == 400
        assert "too large" in response.json()["error"]
        assert "location" not in response.json()

    def test_csrf_enforced(self, users, publication):
        # The endpoint is deliberately NOT csrf_exempt (unlike the generic
        # members upload the review flagged): a POST without a CSRF token
        # fails even for an authorized editor.
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(users["editor"])
        response = csrf_client.post(upload_url(publication), {"file": png_upload()})
        assert response.status_code == 403

    def test_storage_save_gcs_api_failure_returns_json_error(
        self, client, users, publication, caplog
    ):
        # A Google Cloud Storage outage raises Forbidden (a
        # GoogleAPICallError, not an OSError); the editor must still get
        # the TinyMCE-parseable JSON error rather than an HTML 500.
        storage = storages["newsletters"]
        with caplog.at_level("WARNING", logger="newsletters.manage_views"):
            with mock.patch.object(
                storage, "save", side_effect=Forbidden("denied by IAM")
            ):
                client.force_login(users["editor"])
                response = post_upload(client, publication, png_upload())
        assert response.status_code == 500
        assert response["Content-Type"] == "application/json"
        assert "error" in response.json()
        assert "failed to save" in caplog.text


class TestPublicationMediaDelivery:
    def test_authorized_reader_gets_the_image(
        self, client, publication, cleanup_images
    ):
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 200
        assert response["Content-Type"] == "image/png"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Cache-Control"] == NO_STORE
        assert b"".join(response.streaming_content) == PNG_BYTES

    def test_private_page_redirects_anonymous(
        self, client, publication, cleanup_images
    ):
        publication.page.is_public = False
        publication.page.save()
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 302
        login_url = resolve_url(settings.LOGIN_URL)
        assert response["Location"].startswith(login_url)

    def test_private_page_serves_member(
        self, client, make_member, publication, cleanup_images
    ):
        publication.page.is_public = False
        publication.page.save()
        member = make_member("img-member")
        client.force_login(member)
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 200

    def test_disabled_publication_404s(self, client, publication, cleanup_images):
        publication.enabled = False
        publication.save()
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 404

    def test_disabled_publication_images_previewable_by_manager(
        self, client, users, publication, cleanup_images
    ):
        # Management screens stay available while a publication is disabled
        # and uploads are still permitted there, so the uploading manager
        # must keep a working preview; readers stay behind the 404 above.
        publication.enabled = False
        publication.save()
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        client.force_login(users["editor"])
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 200
        assert response["Cache-Control"] == NO_STORE

    def test_disabled_publication_image_still_404s_for_non_manager_reader(
        self, client, users, publication, cleanup_images
    ):
        # A page member with no newsletter grant is a reader for this
        # purpose: the manager-preview exception must not widen the gate.
        publication.enabled = False
        publication.save()
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        client.force_login(users["regular"])
        response = client.get(
            reverse("newsletters:publication_media", args=[publication.pk, name])
        )
        assert response.status_code == 404

    def test_unknown_name_404s(self, client, publication):
        response = client.get(
            reverse(
                "newsletters:publication_media", args=[publication.pk, "missing.png"]
            )
        )
        assert response.status_code == 404

    def test_traversal_style_names_404(self, client, publication):
        # Defense in depth behind the <str:name> converter (which never
        # matches a forward slash): dot-names are refused outright.
        for bad_name in ("..", ".", ".hidden.png"):
            response = client.get(
                reverse(
                    "newsletters:publication_media", args=[publication.pk, bad_name]
                )
            )
            assert response.status_code == 404, bad_name

    def test_image_not_fetchable_through_another_publication(
        self, client, publication, other_publication, cleanup_images
    ):
        # The stored path is keyed under the owning publication's prefix, so
        # the same file name under a different publication resolves nowhere.
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        response = client.get(
            reverse("newsletters:publication_media", args=[other_publication.pk, name])
        )
        assert response.status_code == 404

    def test_draft_issue_images_follow_page_access(
        self, client, users, publication, cleanup_images
    ):
        # Documented policy: issue draft status controls the issue, not the
        # stored images. An image uploaded while the only issue is a draft
        # is visible to the page's audience; restricting the page is what
        # cuts it off (the private-page tests above cover that path).
        NewsletterIssue.objects.create(
            publication=publication,
            year=2025,
            month=12,
            edition_order=1,
            status=NewsletterIssue.STATUS_DRAFT,
        )
        client.force_login(users["editor"])
        response = post_upload(client, publication, png_upload())
        assert response.status_code == 200
        location = response.json()["location"]
        anon = Client()
        image_response = anon.get(location)
        assert image_response.status_code == 200

    def test_unreadable_storage_404s_and_logs(
        self, client, publication, cleanup_images, caplog
    ):
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        storage = storages["newsletters"]
        with caplog.at_level("WARNING", logger="newsletters.views"):
            with mock.patch.object(
                storage, "open", side_effect=OSError("bucket offline")
            ):
                response = client.get(
                    reverse(
                        "newsletters:publication_media",
                        args=[publication.pk, name],
                    )
                )
        assert response.status_code == 404
        # The storage failure is logged for diagnosis...
        assert "could not be read" in caplog.text
        # ...but never surfaced to the requester.
        assert b"bucket offline" not in getattr(response, "content", b"")

    def test_storage_existence_failure_404s_and_logs(
        self, client, publication, cleanup_images, caplog
    ):
        # Production GCS raises google.api_core exceptions (not OSError)
        # for HTTP failures; the existence check sits inside the same
        # guarded block and must degrade to a logged 404, not a 500.
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        storage = storages["newsletters"]
        with caplog.at_level("WARNING", logger="newsletters.views"):
            with mock.patch.object(
                storage, "exists", side_effect=Forbidden("denied by IAM")
            ):
                response = client.get(
                    reverse(
                        "newsletters:publication_media",
                        args=[publication.pk, name],
                    )
                )
        assert response.status_code == 404
        assert "could not be read" in caplog.text
        assert b"denied by IAM" not in getattr(response, "content", b"")

    def test_storage_open_gcs_api_failure_404s_and_logs(
        self, client, publication, cleanup_images, caplog
    ):
        # ServiceUnavailable is another representative GoogleAPICallError
        # subclass: caught like OSError, never an HTML 500.
        object_name = cleanup_images(publication)
        name = object_name.rsplit("/", 1)[-1]
        storage = storages["newsletters"]
        with caplog.at_level("WARNING", logger="newsletters.views"):
            with mock.patch.object(storage, "exists", return_value=True):
                with mock.patch.object(
                    storage, "open", side_effect=ServiceUnavailable("backend down")
                ):
                    response = client.get(
                        reverse(
                            "newsletters:publication_media",
                            args=[publication.pk, name],
                        )
                    )
        assert response.status_code == 404
        assert "could not be read" in caplog.text
        assert b"backend down" not in getattr(response, "content", b"")


class TestEditorWidgetWiring:
    """Every newsletter rich-text widget targets the gated upload URL."""

    def test_issue_edit_form_targets_gated_upload_url(
        self, client, users, publication, make_issue
    ):
        issue = make_issue()
        client.force_login(users["editor"])
        response = client.get(reverse("newsletters:issue_edit", args=[issue.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert upload_url(publication) in content
        assert "newsletterImageUploadSetup" in content
        assert "js/newsletters-tinymce-upload.js" in content
        # Never the generic public endpoint.
        assert "/members/tinymce-upload/" not in content

    def test_issue_add_form_targets_gated_upload_url(self, client, users, publication):
        client.force_login(users["editor"])
        response = client.get(reverse("newsletters:issue_add", args=[publication.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert upload_url(publication) in content
        assert "/members/tinymce-upload/" not in content

    def test_configure_edit_form_targets_gated_upload_url(
        self, client, users, publication
    ):
        client.force_login(users["webmaster"])
        response = client.get(
            reverse("newsletters:configure_edit", args=[publication.pk])
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert upload_url(publication) in content
        assert "/members/tinymce-upload/" not in content

    def test_configure_create_form_drops_the_image_button(self, client, users):
        # While creating a publication there is no pk to scope an upload to,
        # so the widget removes the image button AND explicitly disables
        # every upload path: dropping the button alone leaves the global
        # TINYMCE_DEFAULT_CONFIG's images_upload_url and automatic_uploads
        # active, and TinyMCE 7's core paste/drag-drop handling would send
        # pasted local images to the ungated public endpoint (PR #1376
        # review, P1).
        client.force_login(users["webmaster"])
        response = client.get(reverse("newsletters:configure_create"))
        assert response.status_code == 200
        content = response.content.decode()
        assert "newsletterImageUploadSetup" not in content
        assert "| link image" not in content
        # The generic public endpoint must not appear anywhere in the
        # rendered create form.
        assert "/members/tinymce-upload/" not in content
        assert "images_upload_handler" not in content
        # The widget config itself overrides the inherited upload keys.
        # (Assert on mce_attrs, not the rendered JSON: django-tinymce
        # merges defaults first, then mce_attrs, so the override wins
        # regardless of key order in the serialized output.)
        attrs = response.context["form"].fields["intro_content"].widget.mce_attrs
        assert attrs["images_upload_url"] == ""
        assert attrs["automatic_uploads"] is False
        assert attrs["paste_data_images"] is False

    def test_admin_add_form_disables_uploads_without_publication_pk(
        self, client, make_member
    ):
        # The admin add form has no object (and thus no pk) either, so it
        # takes the same no-PK branch: no uploads, no public endpoint.
        superuser = make_member("img-admin-add", is_superuser=True)
        client.force_login(superuser)
        response = client.get(reverse("admin:newsletters_newsletterpublication_add"))
        assert response.status_code == 200
        content = response.content.decode()
        assert "/members/tinymce-upload/" not in content
        assert "newsletterImageUploadSetup" not in content
        attrs = (
            response.context["adminform"].form.fields["intro_content"].widget.mce_attrs
        )
        assert attrs["images_upload_url"] == ""
        assert attrs["automatic_uploads"] is False
        assert attrs["paste_data_images"] is False

    def test_admin_change_form_targets_gated_upload_url(
        self, client, make_member, publication
    ):
        superuser = make_member("img-super", is_superuser=True)
        client.force_login(superuser)
        response = client.get(
            reverse(
                "admin:newsletters_newsletterpublication_change",
                args=[publication.pk],
            )
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert upload_url(publication) in content
        assert "/members/tinymce-upload/" not in content
