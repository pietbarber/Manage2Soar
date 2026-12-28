"""Tests for the ``import_legacy_newsletters`` command (issue #1235, PR 4).

Fixture-based: two fake legacy buckets are injected as extra STORAGES
aliases backed by tmp directories, and inventory/reconciliation JSON files
are written to tmp_path. The command's dry-run default must write nothing;
``--apply`` copies into the private "newsletters" storage and records
provenance; reruns are idempotent; rollback is batch-scoped.
"""

import hashlib
import json
import os
from io import StringIO
from unittest import mock

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.storage import storages
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse

from cms.models import Document, Page, PageRolePermission
from newsletters.models import (
    NewsletterImportBatch,
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
)

PDF_BYTES = b"%PDF-1.4\n% fake legacy newsletter for tests\n"
PDF_SHA256 = hashlib.sha256(PDF_BYTES).hexdigest()

# Legacy page every inventory record defaults to: the import's audience
# guard blocks records whose source audience is unknown, so the plain
# import tests need a resolvable (here, fully public) source chain.
LEGACY_PATH = "legacy-newsletters-archive"


@pytest.fixture(autouse=True)
def legacy_source_page(db):
    """Public legacy page backing the default ``cms_page_slug``.

    Tests exercising restricted or unknown sources use their own slug or
    pass ``cms_page_slug: ""`` to override the inventory default.
    """
    return Page.objects.create(title="Legacy Newsletter Archive", slug=LEGACY_PATH)


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter HQ", slug="legacy-newsletters-import")
    return NewsletterPublication.objects.create(page=page, enabled=True)


@pytest.fixture
def legacy_buckets(tmp_path):
    """Two fake legacy buckets registered as STORAGES aliases.

    Overriding STORAGES fires Django's ``storages_changed`` receiver, which
    wipes the whole storage-handler cache -- including the instance
    ``NewsletterIssue.pdf``'s FileField captured eagerly at class-definition
    time (while DEBUG was still True). Under pytest DEBUG is forced False, so
    a rebuilt "newsletters" alias would fail closed on the unset
    NEWSLETTER_STORAGE_ROOT. The fixture therefore also points
    NEWSLETTER_STORAGE_ROOT at a per-test private root and re-binds the
    FileField's storage to the rebuilt handler instance, keeping import
    writes and ``storages["newsletters"]`` lookups consistent and isolated
    per test.
    """
    aliases = ("legacy-a", "legacy-b")
    private_root = tmp_path / "private-newsletters"
    roots = {}
    for alias in aliases:
        root = tmp_path / alias
        root.mkdir()
        roots[alias] = root

    new_storages = dict(settings.STORAGES)
    for alias in aliases:
        new_storages[alias] = {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(roots[alias])},
        }
    field = NewsletterIssue._meta.get_field("pdf")
    original_storage = field.storage
    with override_settings(
        STORAGES=new_storages, NEWSLETTER_STORAGE_ROOT=str(private_root)
    ):
        # The override wiped the cache; rebuild the private alias at the
        # per-test root and re-point the FileField so both agree.
        storages._storages.pop("newsletters", None)
        field.storage = storages["newsletters"]
        yield roots
        field.storage = original_storage
    for alias in aliases:
        storages._storages.pop(alias, None)
    # Restore the pre-test handler state for later test files: the override
    # wiped the cache, and a rebuild under pytest's forced DEBUG=False would
    # fail closed, so put the eagerly-captured instance back.
    storages._storages.pop("newsletters", None)
    storages._storages["newsletters"] = original_storage


def write_legacy_pdf(root, key, data=PDF_BYTES):
    """Place a source object in a fake bucket and return (bucket, key)."""
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return key


def write_inventory(tmp_path, issues, bucket_aliases=None, name="inventory.json"):
    # Default every record's source provenance to the fixture's public
    # legacy page unless the record asserts its own (an explicit ""
    # exercises the unknown-source block).
    issues = [{"cms_page_slug": LEGACY_PATH, **issue} for issue in issues]
    payload = {"issues": issues}
    if bucket_aliases is not None:
        payload["bucket_aliases"] = bucket_aliases
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def write_reconciliation(tmp_path, records, name="reconciliation.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"records": records}), encoding="utf-8")
    return str(path)


def run_import(*args):
    """Run the command with captured output; returns the printed report."""
    out = StringIO()
    call_command("import_legacy_newsletters", *args, stdout=out, stderr=out)
    return out.getvalue()


def run_import_blocked(*args):
    """Run the command, require the blocked-record non-zero exit, and
    return the printed report (the exit would otherwise discard it)."""
    out = StringIO()
    with pytest.raises(SystemExit):
        call_command("import_legacy_newsletters", *args, stdout=out, stderr=out)
    return out.getvalue()


def dest_files():
    """Snapshot the private newsletters storage (files, absolute paths)."""
    storage = storages["newsletters"]
    root = getattr(storage, "location", None)
    if root is None:
        return set()
    names = set()
    for dirpath, _, filenames in os.walk(root):
        for filename in filenames:
            names.add(os.path.join(dirpath, filename))
    return names


# ---------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------


def test_dry_run_writes_nothing(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "skyline/2020-12.pdf")
    write_legacy_pdf(legacy_buckets["legacy-b"], "news/2021-01.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "skyline/2020-12.pdf",
                "year": 2020,
                "month": 12,
            },
            {
                "bucket": "legacy-b",
                "object_key": "news/2021-01.pdf",
                "year": 2021,
                "month": 1,
            },
        ],
        bucket_aliases={"legacy-a": "legacy-a", "legacy-b": "legacy-b"},
    )
    before = dest_files()

    output = run_import("--inventory", inventory, "--publication", str(publication.pk))

    assert output.count("[WOULD IMPORT]") == 2
    assert "ready to import): 2" in output
    assert not NewsletterIssue.objects.exists()
    assert not NewsletterImportBatch.objects.exists()
    assert not NewsletterIssueSource.objects.exists()
    # No copies landed in the private storage either.
    assert dest_files() == before


def test_dry_run_reserves_explicit_edition_orders(
    publication, legacy_buckets, tmp_path
):
    """Dry run must reserve explicit orders like the insert would.

    Two records claiming the same explicit order cannot both report
    WOULD IMPORT (apply rejects the second), and an automatic edition
    planned after an explicit one must report the order apply would
    assign (max occupied + 1), not a plain max-over-database read.
    """
    write_legacy_pdf(legacy_buckets["legacy-a"], "a.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "b.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "c.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "a.pdf",
                "year": 2020,
                "month": 12,
                "edition_order": 1,
            },
            {
                "bucket": "legacy-a",
                "object_key": "b.pdf",
                "year": 2020,
                "month": 12,
                "edition_order": 1,  # clashes with a.pdf's planned order
            },
            {
                "bucket": "legacy-a",
                "object_key": "c.pdf",
                "year": 2020,
                "month": 12,  # automatic: must report #2 (after planned 1)
            },
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    out = StringIO()
    with pytest.raises(SystemExit):  # the clashing record is a problem
        call_command(
            "import_legacy_newsletters",
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            stdout=out,
            stderr=out,
        )
    output = out.getvalue()

    assert output.count("[WOULD IMPORT]") == 2
    assert output.count("[ERROR]") == 1
    assert "b.pdf: 2020-12 #1 would be copied" not in output
    assert "#2 would be copied" in output


def test_dry_run_orders_match_apply(publication, legacy_buckets, tmp_path):
    """An explicit order followed by an automatic one gets the same numbers
    in dry run and apply (apply inserts explicit first, then max+1)."""
    write_legacy_pdf(legacy_buckets["legacy-a"], "a.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "c.pdf")
    issues = [
        {
            "bucket": "legacy-a",
            "object_key": "a.pdf",
            "year": 2020,
            "month": 12,
            "edition_order": 5,
        },
        {"bucket": "legacy-a", "object_key": "c.pdf", "year": 2020, "month": 12},
    ]
    inventory = write_inventory(
        tmp_path, issues, bucket_aliases={"legacy-a": "legacy-a"}
    )

    dry = run_import("--inventory", inventory, "--publication", str(publication.pk))
    assert "a.pdf: 2020-12 #5 would be copied" in dry
    assert "c.pdf: 2020-12 #6 would be copied" in dry

    run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "match",
    )
    by_key = {
        source.object_key: issue.edition_order
        for issue in NewsletterIssue.objects.all()
        for source in [issue.sources.get()]
    }
    assert by_key == {"a.pdf": 5, "c.pdf": 6}


def test_dry_run_rejects_batch_label(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(CommandError):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--batch",
            "x",
        )


# ---------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------


def test_apply_imports_copies_and_records_provenance(
    publication, legacy_buckets, tmp_path
):
    # The record's own (multi-segment) slug and cited document must both
    # resolve for the audience guard; the provenance row then records
    # exactly these values.
    parent = Page.objects.create(title="Newsletters", slug="newsletters")
    Page.objects.create(title="December 2020", slug="dec-2020", parent=parent)
    document = Document.objects.create(
        page=Page.objects.create(
            title="Legacy Newsletter Docs", slug="legacy-newsletter-docs"
        ),
        title="December 2020",
        file="cms/legacy-newsletter-docs/2020-12.pdf",
    )
    write_legacy_pdf(legacy_buckets["legacy-a"], "skyline/2020-12.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "skyline/2020-12.pdf",
                "year": 2020,
                "month": 12,
                "sha256": PDF_SHA256,
                "headline": "December 2020",
                "summary": "<script>alert(1)</script><p>Hi</p>",
                "cms_document_id": document.pk,
                "cms_page_slug": "newsletters/dec-2020",
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "b1",
    )

    assert "[IMPORTED]" in output
    issue = NewsletterIssue.objects.get()
    assert issue.status == NewsletterIssue.STATUS_PUBLISHED
    assert issue.published_at is not None
    assert issue.published_by is None
    assert issue.created_by is None
    assert issue.headline == "December 2020"
    # Summary is sanitized on save like every other write path.
    assert "<script" not in issue.summary
    assert "Hi" in issue.summary

    source = NewsletterIssueSource.objects.get()
    assert source.issue == issue
    assert source.batch.label == "b1"
    assert source.bucket == "legacy-a"
    assert source.object_key == "skyline/2020-12.pdf"
    assert source.cms_document_id == document.pk
    assert source.cms_page_slug == "newsletters/dec-2020"
    assert source.content_sha256 == PDF_SHA256

    # The copy exists in private storage with identical bytes, and the
    # legacy source object was only read, never modified or deleted.
    storage = storages["newsletters"]
    pdf_name = issue.pdf.name
    assert pdf_name is not None
    assert storage.exists(pdf_name)
    with storage.open(pdf_name, "rb") as handle:
        assert handle.read() == PDF_BYTES
    assert (
        legacy_buckets["legacy-a"] / "skyline" / "2020-12.pdf"
    ).read_bytes() == PDF_BYTES

    batch = NewsletterImportBatch.objects.get(label="b1")
    assert "imported=1" in batch.notes


def test_apply_multi_bucket_sources(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "skyline/2020-12.pdf")
    write_legacy_pdf(legacy_buckets["legacy-b"], "news/2021-01.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "skyline/2020-12.pdf",
                "year": 2020,
                "month": 12,
            },
            {
                "bucket": "legacy-b",
                "object_key": "news/2021-01.pdf",
                "year": 2021,
                "month": 1,
            },
        ],
        bucket_aliases={"legacy-a": "legacy-a", "legacy-b": "legacy-b"},
    )

    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "multi",
    )

    assert output.count("[IMPORTED]") == 2
    buckets = set(NewsletterIssueSource.objects.values_list("bucket", flat=True))
    assert buckets == {"legacy-a", "legacy-b"}


def test_apply_assigns_sequential_edition_orders(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "a.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "b.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {"bucket": "legacy-a", "object_key": "a.pdf", "year": 2020, "month": 12},
            {"bucket": "legacy-a", "object_key": "b.pdf", "year": 2020, "month": 12},
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "seq",
    )

    orders = sorted(NewsletterIssue.objects.values_list("edition_order", flat=True))
    assert orders == [1, 2]


def test_apply_requires_batch_label(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(CommandError):
        run_import(
            "--inventory", inventory, "--publication", str(publication.pk), "--apply"
        )


def test_apply_rejects_duplicate_batch_label(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "dup",
    )
    run_import(*args)
    with pytest.raises(CommandError):
        run_import(*args)


def test_apply_disabled_publication_warns(publication, legacy_buckets, tmp_path):
    publication.enabled = False
    publication.save(update_fields=["enabled"])
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "off",
    )
    assert "disabled" in output
    assert NewsletterIssue.objects.count() == 1


# ---------------------------------------------------------------------
# Idempotency and editorial corrections
# ---------------------------------------------------------------------


def test_rerun_is_idempotent(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = ("--inventory", inventory, "--publication", str(publication.pk), "--apply")
    run_import(*args, "--batch", "first")
    output = run_import(*args, "--batch", "second")

    assert "[ALREADY]" in output
    assert NewsletterIssue.objects.count() == 1
    assert NewsletterIssueSource.objects.count() == 1


def test_rerun_preserves_issue_edited_since_import(
    publication, legacy_buckets, tmp_path, make_member
):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "k.pdf",
                "year": 2020,
                "month": 12,
                "headline": "Old",
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "r1",
    )
    run_import(*args)

    editor = make_member("editor-rerun")
    issue = NewsletterIssue.objects.get()
    issue.updated_by = editor
    issue.save()

    # Same inventory, new batch label.
    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "r2",
    )

    assert "[PRESERVED]" in output
    issue.refresh_from_db()
    assert issue.headline == "Old"  # inventory metadata never overwrites edits
    assert NewsletterIssue.objects.count() == 1


# ---------------------------------------------------------------------
# Reports: missing, mismatched, invalid, unmapped
# ---------------------------------------------------------------------


def test_missing_source_reported_and_exits_nonzero(
    publication, legacy_buckets, tmp_path
):
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "does/not/exist.pdf",
                "year": 2020,
                "month": 12,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "m1",
        )
    assert not NewsletterIssue.objects.exists()


def test_checksum_mismatch_skips_import(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "k.pdf",
                "year": 2020,
                "month": 12,
                "sha256": "0" * 64,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "mm",
        )
    assert not NewsletterIssue.objects.exists()


def test_non_pdf_source_rejected(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "fake.pdf", data=b"NOT A PDF AT ALL")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "fake.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "bad",
        )
    assert not NewsletterIssue.objects.exists()


def test_unmapped_bucket_is_reported_not_guessed(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "mystery-bucket",
                "object_key": "k.pdf",
                "year": 2020,
                "month": 12,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "u1",
        )
    assert not NewsletterIssue.objects.exists()


def test_edition_order_clash_is_reported(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    NewsletterIssue.objects.create(
        publication=publication, year=2020, month=12, edition_order=1
    )
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "k.pdf",
                "year": 2020,
                "month": 12,
                "edition_order": 1,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "c1",
        )
    assert NewsletterIssue.objects.count() == 1  # only the pre-existing row


def test_apply_validation_failure_leaves_no_trace(
    publication, legacy_buckets, tmp_path
):
    """A validation failure mid-import must not commit a partial row.

    The storage copy is staged before the transaction; when full_clean()
    then rejects the issue, the rolled-back transaction and the storage
    compensation must leave no issue, no provenance, and no private
    object -- and a rerun must import cleanly.
    """
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "vfail",
    )
    before = dest_files()

    out = StringIO()
    with mock.patch.object(
        NewsletterIssue,
        "full_clean",
        side_effect=ValidationError({"pdf": ["injected validation failure"]}),
    ):
        with pytest.raises(SystemExit):
            call_command("import_legacy_newsletters", *args, stdout=out, stderr=out)
    assert "[ERROR]" in out.getvalue()

    assert not NewsletterIssue.objects.exists()
    assert not NewsletterIssueSource.objects.exists()
    assert dest_files() == before  # the staged copy was compensated

    # Rerun without the failure. The failed run still committed its batch
    # row (batches survive per-record failures), so use a fresh label.
    output = run_import(*args[:-2], "--batch", "vfail2")
    assert "[IMPORTED]" in output
    assert NewsletterIssue.objects.count() == 1


def test_apply_provenance_failure_leaves_no_trace(
    publication, legacy_buckets, tmp_path
):
    """A provenance-insert failure must roll back the issue and clean up
    the staged copy, against the object name actually stored."""
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "pfail",
    )
    before = dest_files()

    out = StringIO()
    with mock.patch.object(
        NewsletterIssueSource.objects,
        "create",
        side_effect=OSError("injected provenance failure"),
    ):
        with pytest.raises(SystemExit):
            call_command("import_legacy_newsletters", *args, stdout=out, stderr=out)
    assert "[ERROR]" in out.getvalue()

    assert not NewsletterIssue.objects.exists()
    assert not NewsletterIssueSource.objects.exists()
    assert dest_files() == before

    # Fresh label: the failed run's batch row survives by design.
    output = run_import(*args[:-2], "--batch", "pfail2")
    assert "[IMPORTED]" in output
    assert NewsletterIssue.objects.count() == 1
    assert dest_files() != before  # the successful rerun left its copy


# ---------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------


def test_privacy_conflict_blocks_until_resolved(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "restricted.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "restricted.pdf",
                "year": 2005,
                "month": 6,
                "privacy_conflict": True,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "p1",
    )

    # Unresolved: blocked, non-zero exit, nothing imported.
    with pytest.raises(SystemExit):
        run_import(*args)
    assert not NewsletterIssue.objects.exists()

    # Resolved in reconciliation: imports cleanly.
    reconciliation = write_reconciliation(
        tmp_path, {"legacy-a/restricted.pdf": {"privacy_conflict": "resolved"}}
    )
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        reconciliation,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "p2",
    )
    assert "[IMPORTED]" in output
    assert NewsletterIssue.objects.count() == 1


# ---------------------------------------------------------------------
# Audience guard (PR review, issue #1235)
# ---------------------------------------------------------------------


def test_audience_conflict_blocks_until_resolved(publication, legacy_buckets, tmp_path):
    """A restricted source must not import into a broader destination.

    A members-only source outside the publication's own page chain cannot
    be proven equal-or-narrower, so it is blocked even though the fully
    public anchor would let anonymous readers fetch the issue and its PDF
    directly. The block applies in the dry run *and* ``--apply`` (before
    apply, not just before redirects), and only an explicit reviewed
    ``audience_conflict`` decision clears it -- a privacy resolution is a
    different decision and does not.
    """
    Page.objects.create(
        title="Members Only Archive", slug="members-only-archive", is_public=False
    )
    write_legacy_pdf(legacy_buckets["legacy-a"], "restricted.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "restricted.pdf",
                "year": 2005,
                "month": 6,
                "cms_page_slug": "members-only-archive",
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    # Dry run blocks too: the report must show the conflict before apply.
    dry = run_import_blocked(
        "--inventory", inventory, "--publication", str(publication.pk)
    )
    assert "[BLOCKED]" in dry
    assert "audience conflict" in dry
    assert "source audience is restricted" in dry
    assert "blocked (privacy/audience): 1" in dry

    args = (
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "aud1",
    )
    with pytest.raises(SystemExit):
        run_import(*args)
    assert not NewsletterIssue.objects.exists()
    assert not NewsletterIssueSource.objects.exists()
    assert dest_files() == set()  # nothing was copied to private storage

    # A privacy resolution does not clear an audience conflict.
    privacy_resolution = write_reconciliation(
        tmp_path, {"legacy-a/restricted.pdf": {"privacy_conflict": "resolved"}}
    )
    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--reconciliation",
            privacy_resolution,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "aud2",
        )
    assert not NewsletterIssue.objects.exists()

    # The audience decision itself clears the block (the reviewed choice
    # to broaden, e.g. because the content is declassified).
    resolution = write_reconciliation(
        tmp_path, {"legacy-a/restricted.pdf": {"audience_conflict": "resolved"}}
    )
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        resolution,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "aud3",
    )
    assert "[IMPORTED]" in output
    assert NewsletterIssue.objects.count() == 1


def test_audience_guard_blocks_restricted_source_without_user_enumeration(
    publication, legacy_buckets, tmp_path
):
    """A restricted source blocks even when today's users prove nothing.

    Regression for the guard's first design, which compared policies by
    sampling current users: with every current member a director, a
    directors-only source shows no counterexample against a
    members-only destination, yet the next ordinary member to join would
    gain access to the published issue and PDF. The guard therefore
    never samples users -- a restricted source outside the publication's
    own page chain always requires a reviewed decision.
    """
    source = Page.objects.create(
        title="Directors Archive", slug="directors-archive", is_public=False
    )
    PageRolePermission.objects.create(page=source, role_name="director")
    publication.page.is_public = False
    publication.page.save(update_fields=["is_public"])
    # Make every existing user an officer: user sampling would now find
    # no counterexample and (incorrectly) pass the record.
    get_user_model().objects.update(director=True)
    write_legacy_pdf(legacy_buckets["legacy-a"], "board.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "board.pdf",
                "year": 2003,
                "month": 11,
                "cms_page_slug": "directors-archive",
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    output = run_import_blocked(
        "--inventory", inventory, "--publication", str(publication.pk)
    )
    assert "audience conflict" in output
    assert "source audience is restricted" in output

    # An explicit reviewed decision imports the record despite the
    # mismatch (the operator has confirmed the broadening is intended).
    resolution = write_reconciliation(
        tmp_path, {"legacy-a/board.pdf": {"audience_conflict": "resolved"}}
    )
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        resolution,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "roles",
    )
    assert "[IMPORTED]" in output


def test_audience_guard_blocks_conflicting_provenance(
    publication, legacy_buckets, tmp_path
):
    """A public page slug must not mask a restricted document's chain.

    The legacy site enforced the document PDF endpoint on the document's
    own ancestor chain, so a record citing both a public page and a
    restricted document's id has ambiguous provenance: importing it could
    publish a formerly restricted PDF. The guard evaluates every supplied
    provenance field and blocks the disagreement.
    """
    restricted_page = Page.objects.create(
        title="Board Docs", slug="board-docs", is_public=False
    )
    document = Document.objects.create(
        page=restricted_page,
        title="board-1999",
        file="cms/board-docs/board-1999.pdf",
    )
    write_legacy_pdf(legacy_buckets["legacy-a"], "board.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "board.pdf",
                "year": 1999,
                "month": 12,
                # The default cms_page_slug is fully public; the cited
                # document lives on a restricted page.
                "cms_document_id": document.pk,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )

    dry = run_import_blocked(
        "--inventory", inventory, "--publication", str(publication.pk)
    )
    assert "conflicting source provenance" in dry

    with pytest.raises(SystemExit):
        run_import(
            "--inventory",
            inventory,
            "--publication",
            str(publication.pk),
            "--apply",
            "--batch",
            "cfl1",
        )
    assert not NewsletterIssue.objects.exists()

    resolution = write_reconciliation(
        tmp_path, {"legacy-a/board.pdf": {"audience_conflict": "resolved"}}
    )
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        resolution,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "cfl2",
    )
    assert "[IMPORTED]" in output


def test_audience_guard_passes_source_nested_in_destination_chain(
    publication, legacy_buckets, tmp_path
):
    """A restricted source nested in the publication's chain passes.

    When the source pages are a subset of the publication anchor's own
    chain, anyone who passes the destination provably passes the source
    too -- under any access rules, for any requester -- so no decision
    is needed even though the source is not public.
    """
    area = Page.objects.create(
        title="Members Area", slug="members-area", is_public=False
    )
    publication.page.parent = area
    publication.page.is_public = False
    publication.page.save()
    write_legacy_pdf(legacy_buckets["legacy-a"], "nested.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "nested.pdf",
                "year": 2001,
                "month": 5,
                "cms_page_slug": "members-area",
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "nest1",
    )
    assert "[IMPORTED]" in output


def test_audience_guard_blocks_unknown_source(publication, legacy_buckets, tmp_path):
    """Unknown provenance is blocked, never guessed -- even under --apply."""
    write_legacy_pdf(legacy_buckets["legacy-a"], "orphan.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "orphan.pdf",
                "year": 1998,
                "month": 3,
                # No slug and a document id that matches nothing: the
                # source audience cannot be resolved.
                "cms_page_slug": "",
                "cms_document_id": 999999,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    args = ("--inventory", inventory, "--publication", str(publication.pk))

    dry = run_import_blocked(*args)
    assert "source audience unknown" in dry

    with pytest.raises(SystemExit):
        run_import(*args, "--apply", "--batch", "unk1")
    assert not NewsletterIssue.objects.exists()

    resolution = write_reconciliation(
        tmp_path, {"legacy-a/orphan.pdf": {"audience_conflict": "resolved"}}
    )
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        resolution,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "unk2",
    )
    assert "[IMPORTED]" in output


def test_audience_guard_document_fallback(publication, legacy_buckets, tmp_path):
    """``cms_document_id`` resolves the source audience when no slug is set."""
    document_page = Page.objects.create(title="Legacy Docs", slug="legacy-docs")
    document = Document.objects.create(
        page=document_page, title="1999-04", file="cms/legacy-docs/1999-04.pdf"
    )
    write_legacy_pdf(legacy_buckets["legacy-a"], "d.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "d.pdf",
                "year": 1999,
                "month": 4,
                "cms_page_slug": "",
                "cms_document_id": document.pk,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "doc1",
    )
    assert "[IMPORTED]" in output


def test_narrower_destination_imports_and_enforces_direct_urls(
    publication, legacy_buckets, tmp_path, client, make_member
):
    """Importing into a narrower audience passes and stays enforced.

    Narrowing is safe (no requester gains access), so the guard passes
    it without a decision. The imported issue is then reachable only
    through the destination's own audience on the *direct* app and PDF
    URLs -- the paths a restricted-source leak would use -- not merely
    through the cutover redirects.
    """
    publication.page.is_public = False
    publication.page.save(update_fields=["is_public"])
    write_legacy_pdf(legacy_buckets["legacy-a"], "public-1995.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {
                "bucket": "legacy-a",
                "object_key": "public-1995.pdf",
                "year": 1995,
                "month": 8,
            }
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    output = run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "narrow",
    )
    assert "[IMPORTED]" in output  # public source into members-only anchor

    issue = NewsletterIssue.objects.get()
    detail_url = reverse("newsletters:issue_detail", args=[issue.pk])
    pdf_url = reverse("newsletters:issue_pdf", args=[issue.pk])

    # Anonymous cannot fetch the issue or its PDF directly...
    assert client.get(detail_url).status_code == 302
    assert client.get(pdf_url).status_code == 302

    # ...while an active member can (the destination's own audience).
    member = make_member("narrow-reader")
    client.force_login(member)
    response = client.get(detail_url)
    assert response.status_code == 200
    pdf_response = client.get(pdf_url)
    assert pdf_response.status_code == 200
    assert pdf_response["Content-Type"] == "application/pdf"
    assert b"".join(pdf_response.streaming_content) == PDF_BYTES


def test_reconciliation_corrects_metadata(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 1999, "month": 13}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    reconciliation = write_reconciliation(
        tmp_path,
        {"legacy-a/k.pdf": {"year": 2001, "month": 3, "headline": "Corrected"}},
    )
    run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        reconciliation,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "fix",
    )
    issue = NewsletterIssue.objects.get()
    assert (issue.year, issue.month) == (2001, 3)
    assert issue.headline == "Corrected"


def test_reconciliation_skip_is_not_a_failure(publication, legacy_buckets, tmp_path):
    write_legacy_pdf(legacy_buckets["legacy-a"], "k.pdf")
    inventory = write_inventory(
        tmp_path,
        [{"bucket": "legacy-a", "object_key": "k.pdf", "year": 2020, "month": 12}],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    reconciliation = write_reconciliation(tmp_path, {"legacy-a/k.pdf": {"skip": True}})
    output = run_import(
        "--inventory",
        inventory,
        "--reconciliation",
        reconciliation,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "sk",
    )
    assert "[SKIP]" in output
    assert "skipped by decision: 1" in output
    assert not NewsletterIssue.objects.exists()


# ---------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------


def _apply_two_issue_batch(publication, legacy_buckets, tmp_path, label="rb"):
    write_legacy_pdf(legacy_buckets["legacy-a"], "a.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "b.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {"bucket": "legacy-a", "object_key": "a.pdf", "year": 2020, "month": 12},
            {"bucket": "legacy-a", "object_key": "b.pdf", "year": 2021, "month": 1},
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        label,
    )
    return list(NewsletterIssue.objects.order_by("year"))


def test_rollback_preview_writes_nothing(publication, legacy_buckets, tmp_path):
    issues = _apply_two_issue_batch(publication, legacy_buckets, tmp_path)
    before = dest_files()

    output = run_import("--rollback-batch", "rb")

    assert "ready to roll back" in output
    assert NewsletterIssue.objects.count() == 2
    assert dest_files() == before


def test_rollback_deletes_unedited_and_preserves_edited(
    publication, legacy_buckets, tmp_path, make_member
):
    issues = _apply_two_issue_batch(publication, legacy_buckets, tmp_path)
    editor = make_member("editor-rollback")
    edited = issues[0]
    edited.updated_by = editor
    edited.save()
    edited_name = edited.pdf.name
    unedited_name = issues[1].pdf.name
    assert edited_name is not None and unedited_name is not None

    output = run_import("--rollback-batch", "rb", "--apply")

    assert "1 issue(s) deleted" in output
    assert "1 edited issue(s) preserved" in output
    # The edited issue, its source row, and its copy all survive.
    assert NewsletterIssue.objects.filter(pk=edited.pk).exists()
    assert NewsletterIssueSource.objects.filter(issue=edited).exists()
    assert storages["newsletters"].exists(edited_name)
    # The unedited issue and its source row and copy are gone.
    assert not NewsletterIssue.objects.filter(pk=issues[1].pk).exists()
    assert not NewsletterIssueSource.objects.filter(issue_id=issues[1].pk).exists()
    assert not storages["newsletters"].exists(unedited_name)
    assert not NewsletterImportBatch.objects.filter(label="rb").exists()


def test_rollback_unknown_label_raises(publication):
    with pytest.raises(CommandError):
        run_import("--rollback-batch", "nope")


def test_rollback_preserves_reordered_issues(
    publication, legacy_buckets, tmp_path, make_member
):
    """Reordering is editorial: rollback must keep reordered issues.

    ``NewsletterIssue.move`` swaps via QuerySet.update(), which never
    fires auto_now, so both swapped rows must carry explicit
    updated_at/updated_by stamps or the rollback's edited-since-import
    check would delete reordered imported issues and their copies.
    """
    write_legacy_pdf(legacy_buckets["legacy-a"], "a.pdf")
    write_legacy_pdf(legacy_buckets["legacy-a"], "b.pdf")
    inventory = write_inventory(
        tmp_path,
        [
            {"bucket": "legacy-a", "object_key": "a.pdf", "year": 2020, "month": 12},
            {"bucket": "legacy-a", "object_key": "b.pdf", "year": 2020, "month": 12},
        ],
        bucket_aliases={"legacy-a": "legacy-a"},
    )
    run_import(
        "--inventory",
        inventory,
        "--publication",
        str(publication.pk),
        "--apply",
        "--batch",
        "reord",
    )
    editor = make_member("editor-reorder")
    issues = list(NewsletterIssue.objects.order_by("edition_order"))
    assert [issue.edition_order for issue in issues] == [1, 2]
    assert issues[0].move(newer=True, user=editor) is True
    names = [issue.pdf.name or "" for issue in issues]
    assert all(names)  # every imported issue carries its copy

    output = run_import("--rollback-batch", "reord", "--apply")

    assert "0 issue(s) deleted" in output
    assert "2 edited issue(s) preserved" in output
    # Both reordered issues, their source rows, and their copies survive.
    assert NewsletterIssue.objects.count() == 2
    for issue in issues:
        issue.refresh_from_db()  # move() only refreshes its own instance
    assert [issue.edition_order for issue in issues] == [2, 1]  # reorder kept
    assert NewsletterIssueSource.objects.count() == 2
    storage = storages["newsletters"]
    for name in names:
        assert storage.exists(name)
