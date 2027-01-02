"""Import member biographies from the legacy ``bios`` table.

Connects with ``psycopg2`` to ``settings.DATABASES["legacy"]``, matches each
row's handle to ``Member.legacy_username`` and overwrites the content of that
member's ``Biography``, creating the row when there is none. Rows with no
matching member are skipped. ``Biography.updated_at`` is set by the save; the
legacy ``lastupdated`` value is not stored.

``--dry-run`` still connects to the legacy database, reads it and looks up
members. It prints the members it would update and saves nothing.
"""

import logging
from datetime import datetime

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand

from members.models import Biography, Member

logger = logging.getLogger(__name__)


def sanitize(text):
    if not text:
        return ""
    try:
        cleaned = text.encode("cp1252", errors="ignore").decode(
            "utf-8", errors="ignore"
        )
        return cleaned.replace("\r", "").strip()
    except Exception as e:
        logger.warning(f"Failed to sanitize text: {e}")
        return ""


class Command(BaseCommand):
    help = "Import member biographies from legacy 'bios' table using psycopg2"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Run without saving changes"
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        self.stdout.write(
            self.style.NOTICE(
                "Connecting to legacy database via settings.DATABASES['legacy']..."
            )
        )

        legacy = settings.DATABASES["legacy"]
        conn = psycopg2.connect(
            dbname=legacy["NAME"],
            user=legacy["USER"],
            password=legacy["PASSWORD"],
            host=legacy.get("HOST", ""),
            port=legacy.get("PORT", ""),
        )
        conn.set_client_encoding("WIN1252")

        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM bios")
            if cursor.description is None:
                # A freshly executed SELECT always carries column metadata;
                # the guard exists for the type checker and impossible states.
                raise RuntimeError("bios SELECT returned no column metadata")
            columns = [desc.name for desc in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

        imported = 0

        for row in rows:
            handle = row["handle"].strip()
            raw_bio = row.get("bio_body", "")
            raw_date = row.get("lastupdated")

            content = sanitize(raw_bio)
            last_updated = raw_date or datetime.now()

            try:
                member = Member.objects.get(legacy_username=handle)
            except Member.DoesNotExist:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping: No matching member for handle {handle}"
                    )
                )
                continue

            if dry_run:
                self.stdout.write(f"[DRY RUN] Would import bio for {member}")
            else:
                biography, _ = Biography.objects.get_or_create(member=member)
                biography.content = content
                biography.last_updated = last_updated
                biography.save()
                self.stdout.write(f"Imported biography for {member}")
            imported += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Import complete. Total biographies processed: {imported}"
            )
        )
