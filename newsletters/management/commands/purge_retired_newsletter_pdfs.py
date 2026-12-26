"""Delete retired newsletter PDFs that are past the recovery window.

``NewsletterIssue.apply_edits`` never deletes a replaced PDF in the request
path: it records the old object in ``RetiredNewsletterPDF`` (legacy-retained
objects and objects still referenced by another issue are never retired at
all). This command deletes the stored objects — and only then their rows —
once they are older than the recovery window (default
``RETIRED_PDF_RECOVERY_DAYS``).

Usage::

    manage.py purge_retired_newsletter_pdfs             # dry run: report only
    manage.py purge_retired_newsletter_pdfs --apply     # delete expired objects
    manage.py purge_retired_newsletter_pdfs --older-than-days 60

Dry-run mode (the default) modifies neither database records nor storage
objects. As a belt-and-braces check, any retired object that is (somehow)
still the current PDF of an issue is reported and skipped, never deleted.
"""

from datetime import timedelta

from django.core.files.storage import storages
from django.core.management.base import BaseCommand
from django.utils import timezone

from newsletters.models import (
    RETIRED_PDF_RECOVERY_DAYS,
    NewsletterIssue,
    RetiredNewsletterPDF,
)


class Command(BaseCommand):
    help = "Delete newsletter PDF objects retired before the recovery window (dry-run by default)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually delete expired objects and rows (default is a dry run).",
        )
        parser.add_argument(
            "--older-than-days",
            type=int,
            default=RETIRED_PDF_RECOVERY_DAYS,
            help=(
                "Recovery window in days (default: "
                f"{RETIRED_PDF_RECOVERY_DAYS}, models.RETIRED_PDF_RECOVERY_DAYS)."
            ),
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        days = options["older_than_days"]
        if days < 0:
            self.stderr.write("--older-than-days must not be negative.")
            return
        cutoff = timezone.now() - timedelta(days=days)
        mode = "APPLY" if apply else "DRY RUN"
        storage = storages["newsletters"]
        deleted = 0
        skipped = 0
        for retired in RetiredNewsletterPDF.objects.filter(retired_at__lte=cutoff):
            if NewsletterIssue.objects.filter(pdf=retired.object_name).exists():
                # Should be impossible (retirement checks references), but
                # never delete an object a current issue points at.
                self.stdout.write(
                    self.style.WARNING(
                        f"SKIP {retired.object_name}: still referenced by a current issue."
                    )
                )
                skipped += 1
                continue
            if not apply:
                self.stdout.write(
                    f"WOULD DELETE {retired.object_name} (retired {retired.retired_at:%Y-%m-%d})"
                )
                deleted += 1
                continue
            try:
                storage.delete(retired.object_name)
            except OSError as exc:
                # Keep the row so a later run can retry; a missing object is
                # already gone, which Storage.delete treats as success.
                self.stderr.write(
                    self.style.ERROR(f"DELETE FAILED {retired.object_name}: {exc}")
                )
                skipped += 1
                continue
            retired.delete()
            deleted += 1
            self.stdout.write(f"DELETED {retired.object_name}")
        total = (
            RetiredNewsletterPDF.objects.count()
            if not apply
            else "n/a (rows removed as deleted)"
        )
        self.stdout.write(
            f"{mode}: {'deleted' if apply else 'would delete'} {deleted}, skipped {skipped}; "
            f"{total} retirement row(s) remain."
        )
