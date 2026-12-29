"""Regression tests for issue #1297.

``upload_document_obfuscated`` used to replace the whole base name with
``file`` whenever the file name contained the substring "script", which
caught ordinary names such as ``manuscript.pdf``. These tests pin the
names that must keep their sanitized base name, and the naming rules of
the helper that must stay as they were.
"""

import posixpath
import re
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils.datastructures import MultiValueDict

from cms.models import Document, Page, upload_document_to
from cms.views import DocumentForm
from utils.upload_document_obfuscated import upload_document_obfuscated

TOKEN = "xfds3Fj"
PREFIX = "cms/test-page/"

# The fixed directory, a base name of word characters and hyphens, and at most
# one extension of ASCII letters and digits.
STORED_NAME_RE = re.compile(r"(?u)cms/test-page/[-\w]+(\.[A-Za-z0-9]+)?")


def make_instance(slug="test-page"):
    return SimpleNamespace(page=SimpleNamespace(slug=slug))


@pytest.fixture
def fixed_token(monkeypatch):
    monkeypatch.setattr(
        "utils.upload_document_obfuscated.secrets.token_urlsafe",
        lambda _length: TOKEN,
    )
    return TOKEN


# --- Names that must keep their base name (the bug in #1297) ---------------


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("manuscript.pdf", f"manuscript-{TOKEN}.pdf"),
        ("description.pdf", f"description-{TOKEN}.pdf"),
        ("transcript.docx", f"transcript-{TOKEN}.docx"),
        ("Subscription Form.pdf", f"Subscription_Form-{TOKEN}.pdf"),
        ("MANUSCRIPT.PDF", f"MANUSCRIPT-{TOKEN}.PDF"),
        ("script.pdf", f"script-{TOKEN}.pdf"),
        ("手稿-manuscript.pdf", f"手稿-manuscript-{TOKEN}.pdf"),
        # Still sanitized like any other base name.
        ("../../manuscript.pdf", f"manuscript-{TOKEN}.pdf"),
        ("..\\..\\manuscript.pdf", f"manuscript-{TOKEN}.pdf"),
        ("/etc/manuscript", f"manuscript-{TOKEN}"),
        ("manu\x00script.pdf", f"manuscript-{TOKEN}.pdf"),
        ("tran\x1fscript\x7f.docx", f"transcript-{TOKEN}.docx"),
        ("manuscript;rm -rf.pdf", f"manuscriptrm_-rf-{TOKEN}.pdf"),
        ("<script>alert(1)<script>.pdf", f"scriptalert1script-{TOKEN}.pdf"),
        ("manuscript.php.pdf", f"manuscriptphp-{TOKEN}.pdf"),
    ],
)
def test_base_name_containing_script_is_kept(fixed_token, filename, expected):
    result = upload_document_obfuscated(make_instance(), filename)

    assert result == PREFIX + expected
    assert posixpath.dirname(result) == "cms/test-page"


# --- Naming rules that must stay as they were ------------------------------


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("../../document.pdf", f"document-{TOKEN}.pdf"),
        ("..\\..\\document.pdf", f"document-{TOKEN}.pdf"),
        ("/etc/passwd", f"passwd-{TOKEN}"),
        ("C:\\Users\\me\\document.pdf", f"CUsersmedocument-{TOKEN}.pdf"),
        ("..", f"file-{TOKEN}"),
        ("Board\x00Minutes.pdf", f"BoardMinutes-{TOKEN}.pdf"),
        ("Board\r\nMinutes.pdf", f"BoardMinutes-{TOKEN}.pdf"),
        ("Board;Minutes&$(rm).pdf", f"BoardMinutesrm-{TOKEN}.pdf"),
        ("", f"file-{TOKEN}"),
        # Only the last extension is kept as one.
        ("document.php.pdf", f"documentphp-{TOKEN}.pdf"),
        ("文档.pdf", f"文档-{TOKEN}.pdf"),
        ("résumé.docx", f"résumé-{TOKEN}.docx"),
    ],
)
def test_other_names_are_stored_as_before(fixed_token, filename, expected):
    result = upload_document_obfuscated(make_instance(), filename)

    assert result == PREFIX + expected
    assert posixpath.normpath(result) == result
    assert posixpath.dirname(result) == "cms/test-page"


@pytest.mark.parametrize(
    "filename",
    ["document.pdf.php", "document.JS", "C:\\scripts\\description.pdf"],
)
def test_stored_name_stays_in_the_page_directory_with_one_extension(
    fixed_token, filename
):
    result = upload_document_obfuscated(make_instance(), filename)

    assert STORED_NAME_RE.fullmatch(result)
    assert f"-{TOKEN}" in result


@pytest.mark.parametrize(
    "filename",
    [
        "document.script",
        "document.SCRIPT",
        "document.vbscript",
        "manuscript.script",
        "manuscript.pdf<script>",
    ],
)
def test_script_extension_is_stored_as_before(fixed_token, filename):
    assert upload_document_obfuscated(make_instance(), filename) == (
        f"{PREFIX}file-{TOKEN}"
    )


# --- Random suffix --------------------------------------------------------


def test_repeated_uploads_of_the_same_name_get_distinct_names():
    instance = make_instance()

    names = {upload_document_obfuscated(instance, "bylaws.pdf") for _ in range(50)}

    assert len(names) == 50
    for name in names:
        assert re.fullmatch(r"cms/test-page/bylaws-[A-Za-z0-9_-]{11}\.pdf", name)


def test_suffix_comes_from_secrets_token_urlsafe(monkeypatch):
    calls = []

    def fake_token_urlsafe(nbytes):
        calls.append(nbytes)
        return "TOKEN"

    monkeypatch.setattr(
        "utils.upload_document_obfuscated.secrets.token_urlsafe", fake_token_urlsafe
    )

    result = upload_document_obfuscated(make_instance(), "manuscript.pdf")

    assert calls == [8]
    assert result.endswith("-TOKEN.pdf")


# --- Through the CMS document field ---------------------------------------


@pytest.fixture
def private_page(db):
    return Page.objects.create(
        title="Board papers", slug="board-papers", is_public=False
    )


def test_private_page_document_keeps_base_name_containing_script(
    private_page, fixed_token
):
    document = Document(page=private_page)

    assert upload_document_to(document, "manuscript.pdf") == (
        f"cms/board-papers/manuscript-{TOKEN}.pdf"
    )


@pytest.mark.parametrize(
    "filename",
    ["MANUSCRIPT.PDF", "document.php.pdf"],
)
def test_private_page_pdf_upload_still_requires_pdf_content(private_page, filename):
    upload = SimpleUploadedFile(filename, b"<html>not a PDF</html>")
    form = DocumentForm(
        files=MultiValueDict({"file": [upload]}),
        instance=Document(page=private_page),
    )

    assert not form.is_valid()
    assert "file" in form.errors


def test_private_page_pdf_upload_with_pdf_content_is_accepted(
    private_page, fixed_token
):
    upload = SimpleUploadedFile("manuscript.pdf", b"%PDF-1.7\ncontent")
    document = Document(page=private_page)
    form = DocumentForm(files=MultiValueDict({"file": [upload]}), instance=document)

    assert form.is_valid(), form.errors
    assert document.file.field.generate_filename(document, "manuscript.pdf") == (
        f"cms/board-papers/manuscript-{TOKEN}.pdf"
    )
