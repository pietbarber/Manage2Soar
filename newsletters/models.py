"""Newsletter publishing and archive models (issue #1235).

A ``NewsletterPublication`` anchors a newsletter to a CMS page: reader
access is inherited from that page (and its ancestors), and explicit
``PageMemberPermission`` editors on the anchor page become newsletter
editors. ``NewsletterIssue`` rows are the editions themselves; their PDFs
live in a dedicated private storage alias and are served only through the
authenticated download view. ``NewsletterImportBatch``/``NewsletterIssueSource``
record migration provenance — the durable identity of an imported issue is
its legacy source object, never its (editable) year/month/edition metadata.
``RetiredNewsletterPDF`` holds the recovery window for replaced PDFs: the
object is only deleted once it is past ``RETIRED_PDF_RECOVERY_DAYS``, and
legacy-retained objects are never retired at all.
"""

import calendar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import storages
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from utils.security import sanitize_summary_html
from utils.upload_entropy import upload_newsletter_logo, upload_newsletter_pdf

# Inclusive bounds for issue years. Shared with the newsletter reader
# archive routes (newsletters/views.py) so route-level year/decade
# validation and the model field validators cannot drift apart.
MIN_YEAR = 1900
MAX_YEAR = 2100

# Length of the recovery window for replaced app-managed PDFs. The replaced
# object is kept (retired, never serving) for this long so an accidental
# replacement can be rolled back; ``purge_retired_newsletter_pdfs`` deletes
# objects only after they are older than this. Kept as a module constant (and
# a management-command flag default) rather than a setting so operations can
# override the window without touching settings.
RETIRED_PDF_RECOVERY_DAYS = 30


def newsletter_pdf_storage():
    """Return the private "newsletters" storage alias.

    Used as a callable ``storage=`` on ``NewsletterIssue.pdf`` so the field
    deconstructs (and therefore migrates) portably. Django invokes the
    callable when the model class is defined, so a deployment that has not
    provisioned the private newsletter bucket fails closed at startup with
    the backend's ``ImproperlyConfigured`` — never a silent fallback to
    public storage.
    """
    return storages["newsletters"]


####################################################
# NewsletterPublication model
####################################################
class NewsletterPublication(models.Model):
    """A newsletter series anchored to a CMS page.

    The anchor page is the access-control source of truth: readers of the
    publication's landing page, archive, and issues must be able to access
    the page *and its full ancestor chain* (see
    ``newsletters.authorization.can_access_publication``). The FK is
    PROTECT: deleting an anchor page that still backs a publication is
    refused rather than silently orphaning permanent issue URLs.

    ``enabled=False`` is a flag flip, not a deletion: management and reader
    interfaces go offline, records and private PDFs are kept, and the
    legacy CMS catch-all routing resumes for the anchor page (still subject
    to page access). Re-enabling requires no data migration. Disabling is
    an availability control and must never be treated as an authorization
    bypass.
    """

    page = models.OneToOneField(
        "cms.Page",
        on_delete=models.PROTECT,
        related_name="newsletter_publication",
        help_text=(
            "Anchor CMS page: reader access to this newsletter follows the "
            "page (and its ancestors). Cannot be deleted while this "
            "publication exists."
        ),
    )
    enabled = models.BooleanField(
        default=False,
        help_text=(
            "Turns the newsletter's management and reader interfaces on or "
            "off without deleting any data."
        ),
    )
    display_name = models.CharField(
        max_length=100,
        default="Newsletter",
        help_text="Name shown in navigation and on the publication's pages.",
    )
    intro_content = models.TextField(
        blank=True,
        help_text=(
            "Rich text shown on the landing page (sanitized on save: "
            "paragraphs, headings, bold/italic, lists, links, and images)."
        ),
    )
    logo = models.ImageField(
        upload_to=upload_newsletter_logo,
        blank=True,
        null=True,
        help_text=(
            "Optional masthead image shown beside the publication name. "
            "Stored in public media: treat it as publication branding, not "
            "restricted content."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "newsletter publication"
        verbose_name_plural = "newsletter publications"

    def __str__(self):
        return self.display_name

    def save(self, *args, **kwargs):
        # Single authoritative sanitized copy: store the sanitized text so
        # every view renders the same content (issue #1235).
        self.intro_content = sanitize_summary_html(self.intro_content)
        super().save(*args, **kwargs)

    def clean(self):
        # Explicit call sites (forms, management commands, admin) must run
        # this; never rely on Django auto-calling full_clean().
        if self.display_name and not self.display_name.strip():
            raise ValidationError({"display_name": "Display name cannot be blank."})


####################################################
# NewsletterIssue model
####################################################
class NewsletterIssue(models.Model):
    """One newsletter edition (a PDF plus its metadata).

    Edition ordering supports multiple editions per month: within a
    (year, month) group, ``edition_order`` sequences editions with 1 first,
    and is unique per group. Assign new editions with
    ``next_edition_order()`` rather than hand-picking numbers, and wrap
    reordering in a transaction.

    The PDF lives in the private "newsletters" storage alias regardless of
    the publication's audience — changing audience never moves files. The
    issue's permanent URL (``/newsletters/issue/<pk>/``) is independent of
    year, month, edition, headline, and the anchor page's slug.

    ``status`` is draft or published. Drafts are visible only to users who
    pass ``can_manage_newsletters`` (draft preview); publishing requires a
    valid PDF. ``summary`` is rich text sanitized on save.
    """

    STATUS_DRAFT = "draft"
    STATUS_PUBLISHED = "published"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_PUBLISHED, "Published"),
    ]

    publication = models.ForeignKey(
        NewsletterPublication,
        on_delete=models.CASCADE,
        related_name="issues",
    )
    year = models.PositiveIntegerField(
        validators=[MinValueValidator(MIN_YEAR), MaxValueValidator(MAX_YEAR)]
    )
    month = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(12)]
    )
    edition_order = models.PositiveSmallIntegerField(
        default=1,
        help_text="1-based position among editions published in the same month.",
    )
    edition_label = models.CharField(
        max_length=100,
        blank=True,
        help_text='Optional label such as "2nd edition" or "Special AGM issue".',
    )
    publication_day = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text="Optional day of the month; validated against the year/month (leap years included).",
    )
    headline = models.CharField(max_length=255, blank=True)
    pdf = models.FileField(
        upload_to=upload_newsletter_pdf,
        storage=newsletter_pdf_storage,
        help_text="PDF of the newsletter, stored privately; never given a public URL.",
    )
    summary = models.TextField(
        blank=True,
        help_text=(
            "Rich text blurb (sanitized on save: paragraphs, headings, "
            "bold/italic, lists, links, and images)."
        ),
    )
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_newsletter_issues",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_newsletter_issues",
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="published_newsletter_issues",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-year", "-month", "-edition_order"]
        constraints = [
            models.UniqueConstraint(
                fields=["publication", "year", "month", "edition_order"],
                name="unique_newsletter_edition_order",
            ),
        ]

    def __str__(self):
        label = f" {self.edition_label}" if self.edition_label else ""
        return f"{self.year}-{self.month:02d}{label} ({self.get_status_display()})"

    @property
    def month_name(self) -> str:
        """English name of the issue's month (display helper for templates).

        The 1-12 range is enforced by field validators, but ``save()`` does
        not validate, and write paths that bypass ``full_clean()`` (bulk
        ``.update()``, fixtures, data imports) can leave an out-of-range
        month: 0 renders as an empty string, and values >= 13 raise
        ``IndexError`` at render time rather than failing silently.
        """
        return calendar.month_name[self.month]

    def save(self, *args, **kwargs):
        # Single authoritative sanitized copy (see NewsletterPublication.save).
        self.summary = sanitize_summary_html(self.summary)
        super().save(*args, **kwargs)

    def clean(self):
        """Validate date fields and publishability.

        Also rejects a ``publication_day`` that does not exist in the given
        year/month (e.g. February 29 outside leap years), and requires a
        PDF with a ``%PDF-`` magic header before an issue may be published.
        """
        errors = {}
        if self.publication_day:
            try:
                days_in_month = calendar.monthrange(self.year, self.month)[1]
            except (TypeError, ValueError):
                days_in_month = None
            if days_in_month is not None and self.publication_day > days_in_month:
                errors["publication_day"] = ValidationError(
                    f"{self.year}-{self.month:02d} has only {days_in_month} days.",
                    code="invalid",
                )
        if self.status == self.STATUS_PUBLISHED and not self.pdf_has_magic_header():
            errors["pdf"] = ValidationError(
                "A published newsletter issue must have a PDF file.",
                code="invalid",
            )
        if errors:
            raise ValidationError(errors)

    def pdf_has_magic_header(self) -> bool:
        """Return True if the attached PDF starts with the ``%PDF-`` header.

        Mirrors ``cms.models.Document.clean()``'s magic-byte check but works
        for stored files as well as freshly uploaded ones. Returns False (it
        does not raise) when no file is attached or the file cannot be read,
        so callers can treat it as a validation predicate.

        Ownership of the underlying file object dictates cleanup: a stored
        (committed) file is peeked through a stream this method opens and
        closes itself, while a freshly assigned, uncommitted upload belongs
        to the caller. The caller's upload is rewound before and after the
        peek but never closed, so ``instance.save()`` can still write it to
        storage afterwards (e.g. replacing the PDF on a published issue
        through a ModelForm, whose ``_post_clean()`` runs this check).
        """
        if not self.pdf or self.pdf.name is None:
            return False
        try:
            if self.pdf._committed:
                # Stored file: open a stream we own and are responsible for
                # closing. (FieldFile.close() would also close the underlying
                # uploaded file for uncommitted FieldFiles, which is why the
                # uncommitted branch below avoids FieldFile.open/close.)
                with self.pdf.storage.open(self.pdf.name, "rb") as handle:
                    return handle.read(5) == b"%PDF-"
            # Uncommitted upload: rewind, peek, rewind again so the object is
            # left open and positioned for the subsequent storage save.
            upload = self.pdf.file
            upload.seek(0)
            try:
                return upload.read(5) == b"%PDF-"
            finally:
                upload.seek(0)
        except (OSError, ValueError):
            return False

    @classmethod
    def next_edition_order(cls, publication, year, month):
        """Return the next free ``edition_order`` for a (year, month) group.

        Serializes callers by taking a row lock on the publication, so
        concurrent inserts for the same month cannot pick the same number.
        Runs inside a savepoint, so it is safe to call within (or outside)
        an existing transaction; note the lock is only held until the
        surrounding transaction commits, so the insert itself should happen
        in the same transaction as this call.
        """
        with transaction.atomic():
            NewsletterPublication.objects.select_for_update().get(pk=publication.pk)
            latest = cls.objects.filter(
                publication=publication, year=year, month=month
            ).aggregate(models.Max("edition_order"))["edition_order__max"]
            return (latest or 0) + 1

    def publish(self, user):
        """Mark this issue published, stamping actor and timestamp.

        Validates via ``clean()`` (a published issue must carry a readable
        PDF) and saves only the publication-related fields. Raises
        ``ValidationError`` when the issue is not publishable.
        """
        self.status = self.STATUS_PUBLISHED
        try:
            self.clean()
        except ValidationError:
            self.status = self.STATUS_DRAFT
            raise
        self.published_by = user
        self.published_at = timezone.now()
        self.save(
            update_fields=["status", "published_by", "published_at", "updated_at"]
        )

    def unpublish(self):
        """Revert this issue to draft, clearing its publication stamp."""
        self.status = self.STATUS_DRAFT
        self.published_at = None
        self.save(update_fields=["status", "published_at", "updated_at"])

    def move(self, newer: bool, user=None) -> bool:
        """Swap this edition's position with the adjacent edition in its group.

        ``newer=True`` swaps with the next-newer edition (higher
        ``edition_order``); ``False`` swaps with the next-older one. Returns
        False when already at the requested edge of the (year, month) group.
        Pass ``user`` to record who reordered; both swapped rows are stamped
        with ``updated_at`` (and ``updated_by`` when ``user`` is given).

        Concurrency: takes the same publication-row lock as
        ``next_edition_order()`` so concurrent reorders and inserts serialize,
        then re-reads this row inside the lock (callers may hold a stale
        ``edition_order``). The swap goes through a temporary sentinel value
        because PostgreSQL checks unique constraints per statement: a direct
        two-row assignment would violate ``unique_newsletter_edition_order``
        mid-transaction. ``edition_order`` is 1-based, so sentinel 0 cannot
        collide with any other row while the lock is held.

        The swap uses ``QuerySet.update()``, which never fires ``auto_now``,
        so the stamps must be passed explicitly: reordering is an editorial
        change, and the legacy import rollback relies on these stamps to
        keep reordered issues from being deleted as untouched data.
        """
        with transaction.atomic():
            NewsletterPublication.objects.select_for_update().get(
                pk=self.publication_id
            )
            current = NewsletterIssue.objects.get(pk=self.pk)
            siblings = NewsletterIssue.objects.filter(
                publication_id=self.publication_id,
                year=current.year,
                month=current.month,
            ).exclude(pk=self.pk)
            if newer:
                sibling = (
                    siblings.filter(edition_order__gt=current.edition_order)
                    .order_by("edition_order")
                    .first()
                )
            else:
                sibling = (
                    siblings.filter(edition_order__lt=current.edition_order)
                    .order_by("-edition_order")
                    .first()
                )
            if sibling is None:
                return False
            mine, theirs = current.edition_order, sibling.edition_order
            # Stamp every touched row (including the swapped sibling, which
            # only changes order, not its own metadata). updated_by is only
            # written when an actor is known, so a None here never clears an
            # existing stamp.
            stamps = {"updated_at": timezone.now()}
            if user is not None:
                stamps["updated_by"] = user
            NewsletterIssue.objects.filter(pk=self.pk).update(edition_order=0, **stamps)
            NewsletterIssue.objects.filter(pk=sibling.pk).update(
                edition_order=mine, **stamps
            )
            NewsletterIssue.objects.filter(pk=self.pk).update(
                edition_order=theirs, **stamps
            )
            self.refresh_from_db()
            return True

    def _pdf_is_retirable(self, object_name: str) -> bool:
        """Return True if ``object_name`` is safe to retire after replacement.

        Two classes of object are never retired: legacy-retained objects (a
        ``NewsletterIssueSource`` row for this issue records the source, and
        legacy storage objects are never auto-deleted) and objects still
        referenced as the current PDF of any other issue.
        """
        if self.sources.filter(object_key=object_name).exists():
            return False
        if NewsletterIssue.objects.filter(pdf=object_name).exclude(pk=self.pk).exists():
            return False
        return True

    def apply_edits(self, cleaned_data, user):
        """Persist validated editorial edits atomically, optionally replacing the PDF.

        Input must already have passed form validation (which runs the model's
        ``clean()``); this method never validates user input itself. Locks the
        issue row before reading the current PDF name so concurrent edits
        serialize, then applies the metadata fields. When ``cleaned_data``
        carries a different PDF than the stored one, the new file is saved
        under a fresh private name and the pointer flips in the same
        transaction; the replaced object is then *retired* (a
        ``RetiredNewsletterPDF`` row) if it is app-managed and unreferenced --
        the object itself is only deleted later by
        ``purge_retired_newsletter_pdfs``, never in the request path.
        """
        with transaction.atomic():
            locked = NewsletterIssue.objects.select_for_update().get(pk=self.pk)
            old_name = locked.pdf.name if locked.pdf else ""
            new_pdf = cleaned_data.get("pdf")
            replacing = bool(new_pdf) and getattr(new_pdf, "name", old_name) != old_name
            for field in (
                "year",
                "month",
                "edition_order",
                "edition_label",
                "publication_day",
                "headline",
                "summary",
            ):
                setattr(locked, field, cleaned_data[field])
            if replacing:
                locked.pdf = new_pdf
            locked.updated_by = user
            locked.save()
            if replacing and old_name and self._pdf_is_retirable(old_name):
                RetiredNewsletterPDF.objects.create(issue=locked, object_name=old_name)
            self.refresh_from_db()


####################################################
# NewsletterImportBatch model
####################################################
class NewsletterImportBatch(models.Model):
    """One run of the legacy newsletter import (issue #1235).

    Batches scope idempotency, reporting, and rollback: a rollback deletes
    only that batch's issues whose content has not been edited since import.
    """

    label = models.CharField(
        max_length=100,
        unique=True,
        help_text="Unique label for this import run (e.g. a date or git SHA).",
    )
    imported_at = models.DateTimeField(auto_now_add=True)
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="newsletter_import_batches",
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-imported_at"]

    def __str__(self):
        return self.label


####################################################
# NewsletterIssueSource model
####################################################
class NewsletterIssueSource(models.Model):
    """Provenance of an imported issue: the legacy object it came from.

    The (bucket, object_key) pair is the migration's identity for an issue —
    NOT its year/month/edition metadata, which editors may later correct.
    Reruns of the import match on this pair (or the content checksum) so
    they never duplicate an issue or overwrite later editorial corrections.
    The presence of a source row also marks the PDF object as legacy-retained:
    legacy storage objects are never auto-deleted by the app.
    """

    issue = models.ForeignKey(
        NewsletterIssue, on_delete=models.CASCADE, related_name="sources"
    )
    batch = models.ForeignKey(
        NewsletterImportBatch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sources",
        help_text="Import run that created this issue; kept even if the batch row is removed.",
    )
    bucket = models.CharField(
        max_length=255, help_text="Source GCS bucket (legacy public storage)."
    )
    object_key = models.TextField(help_text="Source object path within the bucket.")
    cms_document_id = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Legacy cms.Document pk, when the issue came from a CMS document.",
    )
    cms_page_slug = models.CharField(
        max_length=255,
        blank=True,
        help_text="Slash path of the legacy CMS page that linked this issue.",
    )
    content_sha256 = models.CharField(
        max_length=64,
        blank=True,
        help_text="Checksum of the imported PDF, used for duplicate detection.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bucket", "object_key"],
                name="unique_newsletter_source_object",
            ),
        ]

    def __str__(self):
        return f"{self.bucket}/{self.object_key}"


####################################################
# RetiredNewsletterPDF model
####################################################
class RetiredNewsletterPDF(models.Model):
    """A replaced app-managed PDF kept for the recovery window.

    When ``NewsletterIssue.apply_edits`` replaces an app-managed PDF, the old
    object is not deleted immediately: a row here records it, and the
    ``purge_retired_newsletter_pdfs`` command deletes the object (then the
    row) once it is older than ``RETIRED_PDF_RECOVERY_DAYS``. Legacy-retained
    objects (marked by a ``NewsletterIssueSource`` row) and objects still
    referenced by another issue are never retired, so this table only ever
    holds app-managed objects that are safe to delete on schedule.
    """

    issue = models.ForeignKey(
        NewsletterIssue, on_delete=models.CASCADE, related_name="retired_pdfs"
    )
    object_name = models.CharField(
        max_length=500,
        help_text="Stored name of the retired object in the private newsletters storage.",
    )
    retired_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["retired_at"]

    def __str__(self):
        return f"Retired {self.object_name} (replaced {self.retired_at:%Y-%m-%d})"
