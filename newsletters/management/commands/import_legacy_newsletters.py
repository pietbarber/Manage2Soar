"""Import legacy newsletter PDFs into the newsletters app (issue #1235, PR 4/5).

Copies legacy public-storage PDFs into the private "newsletters" storage,
creates ``NewsletterIssue`` rows (published, with sanitized summaries), and
records provenance in ``NewsletterIssueSource`` keyed by the legacy
(bucket, object_key) pair -- never by the editable year/month/edition
metadata. All Skyline-specific bucket names, paths, and slug patterns live
in the inventory/reconciliation JSON files and CLI options, never in app
code; other tenants supply their own files.

Modes (dry-run default, per repo convention):

- Dry run: reads source objects to validate them but writes nothing to the
  database, private storage, or configuration.
- ``--apply``: imports each record in its own transaction; a copied storage
  object is cleaned up best-effort when its database work fails.
- ``--rollback-batch <label>``: deletes the batch's unedited issues and the
  copies made for them; issues edited or reordered since import are reported
  and kept (each candidate is re-checked under a row lock before deletion).
  Requires ``--apply`` to actually delete (without it, rollback previews).

Inventory JSON format::

    {
      "bucket_aliases": {"legacy-bucket": "storage-alias"},   # optional
      "issues": [
        {
          "bucket": "...", "object_key": "...",
          "year": 2020, "month": 12,
          "edition_order": 1,            # optional; auto-assigned if absent
          "edition_label": "", "publication_day": null,
          "headline": "...", "summary": "<p>...</p>",
          "cms_document_id": null, "cms_page_slug": "...",
          "sha256": "...",               # optional integrity check
          "privacy_conflict": false      # Phase-0 finding; blocks import
        }
      ]
    }

Reconciliation JSON records reviewed decisions, keyed by
``"<bucket>/<object_key>"``. Recognized keys: ``skip``, ``privacy_conflict``
and ``audience_conflict`` (each "resolved" clears its block), and metadata
corrections (``year``, ``month``, ``edition_order``, ``edition_label``,
``publication_day``, ``headline``, ``summary``). A record whose
``privacy_conflict`` is unresolved after reconciliation is BLOCKED and never
imported -- unresolved privacy conflicts block cutover for the affected
content until explicitly resolved.

Audience guard: imported issues are published under the target
publication's whole-page audience (the reader app has no per-issue access
control), so before importing -- in both dry run and ``--apply`` -- the
command proves the import cannot *broaden* access. A record whose legacy
source chain (``cms_page_slug``, falling back to ``cms_document_id``'s
page) is unknown or narrower than the publication's audience is BLOCKED
until reconciliation marks ``"audience_conflict": "resolved"``. An
equal-or-narrower destination audience passes.

Reruns are idempotent: a (bucket, object_key) with a ``NewsletterIssueSource``
row is never imported twice, and issues edited since import are skipped and
reported rather than overwritten.

Bucket resolution for source reads: a bucket named as ``GS_BUCKET_NAME``
uses the default storage (object keys relative to that storage's location);
any other bucket must map to a Django storage alias via the inventory's
``bucket_aliases`` or a repeatable ``--bucket-alias BUCKET=ALIAS`` option.
Unmapped buckets are reported as errors, never guessed.

The command exits non-zero when any record is blocked, missing, mismatched,
invalid, or failed, so operators and CI notice; the summary line always
prints. An intentional reconciliation ``skip`` is reported but not treated
as a failure.
"""

import calendar
import contextlib
import hashlib
import itertools
import json
import os
import sys
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from cms.models import Document
from newsletters.authorization import can_access_publication
from newsletters.cutover import resolve_legacy_chain
from newsletters.models import (
    NewsletterImportBatch,
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
)

_YEAR_RANGE = range(1900, 2101)

# Reconciliation keys allowed to correct inventory metadata. Anything else
# (other than the decision keys "skip", "privacy_conflict" and
# "audience_conflict") is ignored, and reconciliation entries matching no
# inventory record are warned about at load time.
_CORRECTION_KEYS = {
    "year",
    "month",
    "edition_order",
    "edition_label",
    "publication_day",
    "headline",
    "summary",
}


def _has_editorial_changes(issue):
    """True when an issue has been edited since the import created it.

    ``apply_edits`` stamps ``updated_by``; ``move()`` stamps both swapped
    rows explicitly (its ``QuerySet.update()`` never fires ``auto_now``);
    any other save (ORM, shell, future admin) bumps ``updated_at`` past
    creation. Both signals together catch editorial corrections -- metadata
    edits and reordering alike -- without false positives from the import
    itself (which never sets ``updated_by`` and saves once).

    The timestamp signal needs a threshold: ``created_at`` (``auto_now_add``)
    and ``updated_at`` (``auto_now``) are separate ``timezone.now()`` calls
    within the same INSERT, so a freshly imported row can already carry an
    ``updated_at`` microseconds ahead of ``created_at``. Import jitter is
    far below a second; a genuine later edit is not. New editorial mutation
    paths must stamp ``updated_at`` (and ``updated_by`` when the actor is
    known) so this predicate keeps seeing them.
    """
    if issue.updated_by_id is not None:
        return True
    return (issue.updated_at - issue.created_at) > timedelta(seconds=1)


def _source_chain(record):
    """Return the record's legacy CMS page chain (root last), or None.

    Prefers the inventory's ``cms_page_slug`` (the slash path of the legacy
    page that linked the issue, resolved exactly as the cutover redirect
    resolves it); falls back to ``cms_document_id``'s page and its
    ancestors. Returns None when neither resolves, meaning the source
    audience is unknown.
    """
    slug = (record.get("cms_page_slug") or "").strip()
    if slug:
        chain = resolve_legacy_chain(slug)
        if chain is not None:
            return chain
    if record.get("cms_document_id"):
        document = (
            Document.objects.filter(pk=record["cms_document_id"])
            .select_related("page")
            .first()
        )
        if document is not None and document.page_id is not None:
            chain = []
            node = document.page
            while node is not None:
                chain.append(node)
                node = node.parent
            return chain
    return None


def _audience_conflict(record, publication):
    """Return a conflict description when importing would broaden access.

    Imported issues publish under the target publication's audience: the
    reader app gates every issue and PDF on the publication anchor's full
    ancestor chain (``can_access_publication``) and has no per-issue
    access control, so the publication *is* the issue's audience. A
    conflict exists when some requester could open the imported issue but
    could not have opened the legacy source: a user who passes the
    destination chain yet fails any page of the source chain. Importing
    into an equal-or-narrower destination audience is safe and passes --
    the guarantee is "no broadening", not literal equivalence.

    Unknown provenance (no resolvable source chain) is itself a conflict:
    the guard is deliberately conservative, and an operator decision
    (reconciliation key ``"audience_conflict": "resolved"``) is the only
    way through. The checks reuse the runtime access predicates so the
    guard cannot drift from the access model, at the cost of enumerating
    users -- acceptable for a one-shot import. Both sides are evaluated
    without a request, so kiosk-session access is not credited; an
    operator reviewing a resolution should confirm kiosk audiences
    separately.
    """
    chain = _source_chain(record)
    if chain is None:
        return (
            "source audience unknown (no resolvable cms_page_slug or "
            "cms_document_id), so the import cannot be proven not to "
            "broaden access"
        )
    if all(page.is_public for page in chain):
        # A fully public source is readable by every requester, so no
        # destination audience can broaden it.
        return None
    user_model = get_user_model()
    requesters = itertools.chain(
        [AnonymousUser()], user_model.objects.order_by("pk").iterator()
    )
    examples = []
    for user in requesters:
        if not can_access_publication(user, None, publication):
            continue
        if all(page.can_user_access(user, None) for page in chain):
            continue
        # AnonymousUser.username raises NotImplementedError; label it instead.
        if getattr(user, "is_anonymous", False):
            examples.append("anonymous")
        else:
            examples.append(user.username or "anonymous")
        if len(examples) == 3:
            break
    if not examples:
        return None
    shown = ", ".join(examples)
    return (
        f"destination audience is broader than the source's (e.g. {shown} "
        "could open the imported issue but not the legacy source)"
    )


class Command(BaseCommand):
    help = (
        "Import legacy newsletter PDFs into private storage with provenance "
        "(dry-run by default; --apply to write; --rollback-batch to undo)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--inventory",
            help="Path to the inventory JSON listing candidate legacy issues.",
        )
        parser.add_argument(
            "--reconciliation",
            help="Path to the reviewed-decisions JSON (corrections, resolutions, skips).",
        )
        parser.add_argument(
            "--publication",
            type=int,
            help="NewsletterPublication pk to import into (created via the configuration UI).",
        )
        parser.add_argument(
            "--batch",
            help="Unique batch label (required with --apply).",
        )
        parser.add_argument(
            "--actor",
            help="Username recorded as the batch actor (audit only).",
        )
        parser.add_argument(
            "--bucket-alias",
            action="append",
            default=[],
            metavar="BUCKET=ALIAS",
            help=(
                "Map a legacy bucket to a Django storage alias (repeatable; "
                "overrides the inventory's bucket_aliases)."
            ),
        )
        parser.add_argument(
            "--rollback-batch",
            metavar="LABEL",
            help="Roll back an import batch: delete its unedited issues and their copies.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write database rows and storage copies (or perform a rollback).",
        )

    def handle(self, *args, **options):
        if options["rollback_batch"]:
            if options["inventory"]:
                raise CommandError(
                    "--rollback-batch cannot be combined with --inventory."
                )
            self._rollback(options)
            return
        if not options["inventory"]:
            raise CommandError("--inventory is required (or use --rollback-batch).")
        self._import(options)

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    def _import(self, options):
        apply_changes = options["apply"]
        inventory = self._load_json(options["inventory"], "inventory")
        records = self._inventory_records(inventory)
        decisions = self._load_decisions(inventory, options)
        publication = self._target_publication(options)

        aliases = dict(inventory.get("bucket_aliases") or {})
        for mapping in options["bucket_alias"]:
            bucket, sep, alias = mapping.partition("=")
            if not sep or not bucket or not alias:
                raise CommandError(
                    f"--bucket-alias needs BUCKET=ALIAS, got {mapping!r}."
                )
            aliases[bucket] = alias

        batch = None
        if apply_changes:
            batch = self._create_batch(options)
        elif options["batch"]:
            # A dry run must not write, so a label without --apply is a mistake.
            raise CommandError("--batch requires --apply (a dry run writes nothing).")

        # Per-(year, month) sets of occupied edition orders (database rows
        # plus orders already claimed by earlier records in this run) keep
        # dry-run reports consistent with what apply would assign, including
        # explicit orders reserved by earlier records.
        planned = {}
        results = {
            "imported": 0,
            "already": 0,
            "preserved": 0,
            "skipped": 0,
            "blocked": 0,
            "problems": 0,
        }

        for record in records:
            category, message = self._process_record(
                record, decisions, publication, batch, aliases, apply_changes, planned
            )
            self._emit(category, message)
            if category in ("IMPORTED", "WOULD IMPORT"):
                results["imported"] += 1
            elif category == "ALREADY":
                results["already"] += 1
            elif category == "PRESERVED":
                results["preserved"] += 1
            elif category == "SKIP":
                results["skipped"] += 1
            elif category == "BLOCKED":
                results["blocked"] += 1
            else:
                results["problems"] += 1

        if batch is not None:
            batch.notes = (
                f"imported={results['imported']} already={results['already']} "
                f"preserved={results['preserved']} skipped={results['skipped']} "
                f"blocked={results['blocked']} problems={results['problems']}"
            )
            batch.save(update_fields=["notes"])

        verb = "imported" if apply_changes else "ready to import"
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Import run complete ({verb}): {results['imported']}; "
                f"already imported: {results['already']}; "
                f"edited-since-import preserved: {results['preserved']}; "
                f"skipped by decision: {results['skipped']}; "
                f"blocked (privacy/audience): {results['blocked']}; "
                f"problems: {results['problems']}."
            )
        )
        if results["blocked"]:
            self.stdout.write(
                self.style.WARNING(
                    "Blocked records prevent cutover: resolve their privacy "
                    "or audience conflicts in the reconciliation file and "
                    "re-run."
                )
            )
        if results["problems"] or results["blocked"]:
            # Non-zero exit so operators/CI notice; the per-record database
            # work already committed remains valid.
            sys.exit(1)

    def _process_record(
        self, record, decisions, publication, batch, aliases, apply_changes, planned
    ):
        """Import (or report on) one inventory record. Returns (category, message)."""
        ident = f"{record['bucket']}/{record['object_key']}"

        # Idempotency: (bucket, object_key) is the migration identity, not
        # the editable year/month/edition metadata.
        source = (
            NewsletterIssueSource.objects.filter(
                bucket=record["bucket"], object_key=record["object_key"]
            )
            .select_related("issue", "batch")
            .first()
        )
        if source is not None:
            if _has_editorial_changes(source.issue):
                return (
                    "PRESERVED",
                    f"{ident}: already imported and edited since import; left untouched.",
                )
            return ("ALREADY", f"{ident}: already imported; skipped.")

        # Reconciliation decisions.
        decision = decisions.get(ident, {})
        if decision.get("skip"):
            return ("SKIP", f"{ident}: skipped by reconciliation decision.")
        if (
            record.get("privacy_conflict")
            and decision.get("privacy_conflict") != "resolved"
        ):
            return (
                "BLOCKED",
                f"{ident}: unresolved privacy conflict; import blocked pending review.",
            )
        # Audience guard (PR review, issue #1235): the import publishes the
        # issue under the publication's audience, so prove the import cannot
        # broaden access before --apply as well as before the redirect-based
        # cutover. Runs in dry run and apply alike.
        if decision.get("audience_conflict") != "resolved":
            conflict = _audience_conflict(record, publication)
            if conflict:
                return (
                    "BLOCKED",
                    f"{ident}: audience conflict: {conflict}; import blocked "
                    "pending review.",
                )
        merged = {
            **record,
            **{k: v for k, v in decision.items() if k in _CORRECTION_KEYS},
        }

        # Read and validate the source object. Cloud storage client
        # exceptions do not share a base with OSError, so the read is
        # caught broadly; only read errors become MISSING.
        storage = self._source_storage(record["bucket"], aliases)
        if storage is None:
            return (
                "ERROR",
                f"{ident}: no storage mapping for bucket {record['bucket']!r}; "
                "set --bucket-alias or bucket_aliases.",
            )
        try:
            with storage.open(record["object_key"], "rb") as handle:
                data = handle.read()
        except Exception:
            return ("MISSING", f"{ident}: source object could not be read.")
        if not data.startswith(b"%PDF-"):
            return ("INVALID", f"{ident}: source is not a PDF (bad magic header).")
        digest = hashlib.sha256(data).hexdigest()
        expected = record.get("sha256")
        if expected and digest != expected:
            return ("MISMATCH", f"{ident}: sha256 mismatch (expected {expected}).")

        try:
            metadata = self._validated_metadata(merged)
        except CommandError as exc:
            return ("ERROR", f"{ident}: {exc}")
        year, month = metadata["year"], metadata["month"]

        if not apply_changes:
            # Dry run: mirror apply-time assignment against a per-month set
            # of occupied orders. next_edition_order() locks the publication
            # row and cannot run outside a transaction, so the dry path reads
            # the database rows once and then accounts for each successful
            # planned record -- explicit orders included -- so an explicit
            # order is reserved for later records (explicit or automatic)
            # exactly as the insert would reserve it at apply time.
            key = (year, month)
            if key not in planned:
                planned[key] = set(
                    NewsletterIssue.objects.filter(
                        publication=publication, year=year, month=month
                    ).values_list("edition_order", flat=True)
                )
            occupied = planned[key]
            if merged.get("edition_order") is None:
                # Mirrors next_edition_order(): one past the highest order
                # occupied in the database or planned earlier in this run.
                edition_order = max(occupied, default=0) + 1
            else:
                edition_order = int(merged["edition_order"])
                if edition_order in occupied:
                    return (
                        "ERROR",
                        f"{ident}: edition_order {edition_order} already taken "
                        f"for {year}-{month:02d}.",
                    )
            try:
                self._validate_metadata_only(
                    publication, year, month, edition_order, metadata
                )
            except CommandError as exc:
                return ("ERROR", f"{ident}: {exc}")
            occupied.add(edition_order)
            return (
                "WOULD IMPORT",
                f"{ident}: {year}-{month:02d} #{edition_order} would be copied and imported.",
            )

        # Stage the private copy before any database work. save=False keeps
        # the insert out of the FileField save so full_clean() and the
        # provenance row are validated together below, and passing the
        # original basename lets upload_to run exactly once;
        # instance.pdf.name then holds the object actually stored, which is
        # what compensation deletes if the database work fails.
        instance = NewsletterIssue(
            publication=publication,
            year=year,
            month=month,
            status=NewsletterIssue.STATUS_PUBLISHED,
            published_at=timezone.now(),
        )
        self._apply_metadata(instance, metadata)
        try:
            instance.pdf.save(
                os.path.basename(record["object_key"]), ContentFile(data), save=False
            )
        except Exception as exc:
            # No row exists yet, so only the copy attempt can have failed.
            return ("ERROR", f"{ident}: could not copy to private storage: {exc}")
        stored_name = instance.pdf.name
        try:
            with transaction.atomic():
                if merged.get("edition_order") is None:
                    # The insert must happen in the same transaction as the
                    # lock next_edition_order() takes on the publication row.
                    edition_order = NewsletterIssue.next_edition_order(
                        publication, year, month
                    )
                else:
                    edition_order = int(merged["edition_order"])
                    clash = NewsletterIssue.objects.filter(
                        publication=publication,
                        year=year,
                        month=month,
                        edition_order=edition_order,
                    ).exists()
                    if clash:
                        raise CommandError(
                            f"edition_order {edition_order} already taken "
                            f"for {year}-{month:02d}."
                        )
                instance.edition_order = edition_order
                instance.full_clean()
                instance.save()
                NewsletterIssueSource.objects.create(
                    issue=instance,
                    batch=batch,
                    bucket=record["bucket"],
                    object_key=record["object_key"],
                    cms_document_id=record.get("cms_document_id"),
                    cms_page_slug=record.get("cms_page_slug", "") or "",
                    content_sha256=digest,
                )
        except Exception as exc:
            # The transaction rolled back, so no issue or provenance row was
            # committed; the only residue is the storage copy, deleted here
            # against the name actually stored. Caught outside atomic() so a
            # failure can never leave a partially imported row committed.
            # (stored_name is always set once the save() above succeeded.)
            if stored_name:
                with contextlib.suppress(Exception):
                    storages["newsletters"].delete(stored_name)
            return ("ERROR", f"{ident}: {exc}")
        return (
            "IMPORTED",
            f"{ident}: copied and imported as {year}-{month:02d} #{edition_order}.",
        )

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------

    def _rollback(self, options):
        """Delete a batch's unedited issues and their private-storage copies.

        Without ``--apply`` this only previews. Issues edited since import
        are reported and kept -- rollback never destroys editorial work;
        reordering counts as editorial because ``NewsletterIssue.move``
        stamps both swapped rows. Under ``--apply`` each candidate is
        re-read under a row lock and re-checked immediately before deletion,
        so an edit (or reorder) racing the rollback cannot be destroyed;
        its storage copy is deleted only after the row delete commits.
        Retired-but-kept replaced PDFs (``RetiredNewsletterPDF`` rows) of a
        deleted issue are left in storage for the usual purge to handle,
        since their rows cascade away with the issue.
        """
        label = options["rollback_batch"]
        apply_changes = options["apply"]
        try:
            batch = NewsletterImportBatch.objects.get(label=label)
        except NewsletterImportBatch.DoesNotExist:
            raise CommandError(f"No import batch labeled {label!r}.")

        deleted = preserved = 0
        for source in batch.sources.select_related("issue"):
            issue = source.issue
            if apply_changes:
                # Lock and re-read: the pre-lock copy may be stale, and the
                # edited-since-import check must see the latest stamps.
                with transaction.atomic():
                    issue = NewsletterIssue.objects.select_for_update().get(
                        pk=source.issue_id
                    )
                    if _has_editorial_changes(issue):
                        self.stdout.write(
                            self.style.WARNING(
                                f"issue {issue.pk} ({issue}): edited since "
                                "import; kept (not destroyed)."
                            )
                        )
                        preserved += 1
                        continue
                    pdf_name = issue.pdf.name
                    referenced = (
                        bool(pdf_name)
                        and NewsletterIssue.objects.filter(pdf=pdf_name)
                        .exclude(pk=issue.pk)
                        .exists()
                    )
                    # Cascades to this issue's source rows.
                    issue.delete()
                if pdf_name and not referenced:
                    # The copy was made by the import and is normally
                    # referenced only by this issue; delete it best-effort
                    # now that the row delete is committed.
                    with contextlib.suppress(Exception):
                        storages["newsletters"].delete(pdf_name)
                deleted += 1
                self.stdout.write(f"issue {issue.pk} ({issue}): deleted.")
            else:
                if _has_editorial_changes(issue):
                    self.stdout.write(
                        self.style.WARNING(
                            f"issue {issue.pk} ({issue}): edited since import; "
                            "kept (not destroyed)."
                        )
                    )
                    preserved += 1
                else:
                    self.stdout.write(f"issue {issue.pk} ({issue}): would be deleted.")
                    deleted += 1

        if apply_changes:
            batch.delete()
        verb = "rolled back" if apply_changes else "ready to roll back"
        self.stdout.write(
            self.style.SUCCESS(
                f"Batch {label!r} {verb}: {deleted} issue(s) "
                f"{'deleted' if apply_changes else 'to delete'}; "
                f"{preserved} edited issue(s) preserved."
            )
        )
        if preserved and not apply_changes:
            self.stdout.write(
                self.style.WARNING(
                    "Edited issues are kept even after rollback; re-run with "
                    "--apply to delete the rest."
                )
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _emit(self, category, message):
        styles = {
            "IMPORTED": self.style.SUCCESS,
            "WOULD IMPORT": self.style.SUCCESS,
            "ALREADY": self.style.SUCCESS,
            "PRESERVED": self.style.WARNING,
            "SKIP": self.style.WARNING,
            "BLOCKED": self.style.ERROR,
            "MISSING": self.style.ERROR,
            "MISMATCH": self.style.ERROR,
            "INVALID": self.style.ERROR,
            "ERROR": self.style.ERROR,
        }
        style = styles.get(category, self.style.ERROR)
        self.stdout.write(f"[{category}] {message}", style_func=style)

    def _source_storage(self, bucket, aliases):
        """Return a storage that can read ``bucket``, or None when unmapped.

        The public media bucket (``GS_BUCKET_NAME``) resolves to the default
        storage; every other bucket needs an explicit alias mapping, so a
        typo'd or unexpected bucket is reported instead of guessed at.
        """
        gs_bucket = getattr(settings, "GS_BUCKET_NAME", None)
        if gs_bucket and bucket == gs_bucket:
            try:
                return storages["default"]
            except Exception:
                return None
        alias = aliases.get(bucket)
        if not alias:
            return None
        try:
            return storages[alias]
        except Exception:
            # Unknown alias or misconfigured backend: report, never guess.
            return None

    def _load_json(self, path, label):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as exc:
            raise CommandError(f"Cannot read {label} file {path!r}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise CommandError(
                f"{label.capitalize()} file {path!r} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise CommandError(f"{label.capitalize()} file must contain a JSON object.")
        return data

    def _inventory_records(self, inventory):
        """Validate the inventory's top-level shape and record identities."""
        records = inventory.get("issues")
        if not isinstance(records, list) or not records:
            raise CommandError("Inventory must contain a non-empty 'issues' list.")
        seen = set()
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise CommandError(f"Inventory issue #{index} is not an object.")
            missing = [
                k
                for k in ("bucket", "object_key", "year", "month")
                if not record.get(k)
            ]
            if missing:
                raise CommandError(
                    f"Inventory issue #{index} is missing {', '.join(missing)}."
                )
            ident = f"{record['bucket']}/{record['object_key']}"
            if ident in seen:
                raise CommandError(f"Inventory lists {ident} more than once.")
            seen.add(ident)
            try:
                record["year"] = int(record["year"])
                record["month"] = int(record["month"])
            except (TypeError, ValueError) as exc:
                raise CommandError(
                    f"Inventory issue {ident}: year/month must be integers."
                ) from exc
        return records

    def _load_decisions(self, inventory, options):
        """Return {identity: decision} from the reconciliation file."""
        path = options["reconciliation"]
        if not path:
            return {}
        data = self._load_json(path, "reconciliation")
        records = data.get("records", data)
        if not isinstance(records, dict):
            raise CommandError(
                "Reconciliation 'records' must be an object keyed by 'bucket/object_key'."
            )
        known = set(
            f"{r['bucket']}/{r['object_key']}" for r in inventory.get("issues", [])
        )
        for ident in records:
            if ident not in known:
                self.stdout.write(
                    self.style.WARNING(
                        f"[SKIP] reconciliation entry {ident!r} matches no inventory record."
                    )
                )
        return records

    def _target_publication(self, options):
        if not options["publication"]:
            raise CommandError("--publication <NewsletterPublication pk> is required.")
        try:
            publication = NewsletterPublication.objects.get(pk=options["publication"])
        except NewsletterPublication.DoesNotExist as exc:
            raise CommandError(
                f"No NewsletterPublication with pk={options['publication']}."
            ) from exc
        if not publication.enabled:
            self.stdout.write(
                self.style.WARNING(
                    f"Publication {publication.pk} is disabled; imported issues "
                    "stay invisible until it is re-enabled."
                )
            )
        return publication

    def _create_batch(self, options):
        label = options["batch"]
        if not label or len(label) > 100:
            raise CommandError(
                "--batch requires a non-empty label of at most 100 characters."
            )
        if NewsletterImportBatch.objects.filter(label=label).exists():
            raise CommandError(
                f"Import batch {label!r} already exists; pick a new label (or roll it back)."
            )
        actor = None
        if options["actor"]:
            user_model = get_user_model()
            actor = user_model.objects.filter(username=options["actor"]).first()
            if actor is None:
                raise CommandError(
                    f"No user named {options['actor']!r} to record as batch actor."
                )
        return NewsletterImportBatch.objects.create(label=label, imported_by=actor)

    def _validated_metadata(self, merged):
        """Normalize and range-check one merged record (inventory + decisions)."""
        year, month = merged["year"], merged["month"]
        if year not in _YEAR_RANGE:
            raise CommandError(f"year {year} outside 1900-2100.")
        if not 1 <= month <= 12:
            raise CommandError(f"month {month} outside 1-12.")
        metadata = {
            "year": year,
            "month": month,
            "edition_order": merged.get("edition_order"),
            "edition_label": merged.get("edition_label", "") or "",
            "publication_day": merged.get("publication_day"),
            "headline": merged.get("headline", "") or "",
            "summary": merged.get("summary", "") or "",
        }
        if metadata["edition_order"] is not None:
            metadata["edition_order"] = int(metadata["edition_order"])
            if not 1 <= metadata["edition_order"] <= 32767:
                raise CommandError("edition_order must be a positive integer.")
        if metadata["publication_day"] not in (None, ""):
            metadata["publication_day"] = int(metadata["publication_day"])
            if (
                not 1
                <= metadata["publication_day"]
                <= calendar.monthrange(year, month)[1]
            ):
                raise CommandError(f"publication_day invalid for {year}-{month:02d}.")
        else:
            metadata["publication_day"] = None
        if len(metadata["edition_label"]) > 100:
            raise CommandError("edition_label longer than 100 characters.")
        if len(metadata["headline"]) > 255:
            raise CommandError("headline longer than 255 characters.")
        return metadata

    def _apply_metadata(self, instance, metadata):
        instance.edition_label = metadata["edition_label"]
        instance.publication_day = metadata["publication_day"]
        instance.headline = metadata["headline"]
        instance.summary = metadata["summary"]

    def _validate_metadata_only(
        self, publication, year, month, edition_order, metadata
    ):
        """Model-level validation for a record that is not (yet) in storage.

        Excludes the pdf field, which has no value in a dry run, and filters
        the custom ``clean()``'s published-without-PDF error for the same
        reason: the source object's magic header and checksum were already
        verified before this point, and the apply path revalidates via
        ``full_clean()`` after the copy exists. Any other validation error
        (dates, uniqueness, constraints) still fails the record.
        """
        instance = NewsletterIssue(
            publication=publication,
            year=year,
            month=month,
            edition_order=edition_order,
            status=NewsletterIssue.STATUS_PUBLISHED,
        )
        self._apply_metadata(instance, metadata)
        try:
            instance.full_clean(exclude=("pdf",))
        except ValidationError as exc:
            messages = exc.update_error_dict({})
            messages.pop("pdf", None)
            if messages:
                raise
