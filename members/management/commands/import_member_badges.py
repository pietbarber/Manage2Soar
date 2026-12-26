"""Import badge awards and, optionally, SSA badge URLs from the legacy data.

Connects with ``psycopg2`` to ``settings.DATABASES["legacy"]`` and matches
legacy handles to ``Member.legacy_username``. Awards are read from
``badges_earned``. A row is skipped with a logged warning when its member is
not found or when no ``Badge`` matches its name (case-insensitively, after
``BADGE_NAME_MAP``); an award the member already has is left as it is.

With ``--update-ssa-urls`` the command first copies URLs from ``badge_link`` to
``Member.ssa_url`` and then stops without importing awards. If ``--dry-run`` is
given as well it does not stop there and goes on to the award dry run.

``--dry-run`` still connects to the legacy database, reads it and looks up
members and badges. It prints what would be written and saves nothing.
"""

import logging
from datetime import date

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand

from members.models import Badge, Member, MemberBadge

logger = logging.getLogger(__name__)

BADGE_NAME_MAP = {
    "A": "A Badge",
    "B": "B Badge",
    "C": "C Badge",
    "Silver Badge": "FAI Silver Badge",
    "Gold Badge": "FAI Gold Badge",
    "Diamond Badge": "FAI Diamond Badge",
    "Silver Distance": "Silver Distance",
    "Silver Altitude": "Silver Altitude",
    "Silver Duration": "Silver Duration",
    "Gold Distance": "Gold Distance",
    "Gold Altitude": "Gold Altitude",
    "Diamond Distance": "Diamond Distance",
    "Diamond Altitude": "Diamond Altitude",
    "Diamond Goal": "Diamond Goal",
    "Bronze Badge": "Bronze Badge",
}


class Command(BaseCommand):
    help = "Import earned member badges from the legacy 'badges_earned' table"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Run without saving changes"
        )
        parser.add_argument(
            "--update-ssa-urls",
            action="store_true",
            help="Import SSA badge URLs from legacy badge_link table",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        update_ssa_urls = options["update_ssa_urls"]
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

        if update_ssa_urls:
            with conn.cursor() as cursor:
                cursor.execute("SELECT handle, url FROM badge_link")
                url_rows = cursor.fetchall()

            updated = 0
            skipped = 0
            for handle, url in url_rows:
                handle = handle.strip()
                url = url.strip()
                try:
                    member = Member.objects.get(legacy_username=handle)
                except Member.DoesNotExist:
                    logger.warning(
                        f"No member found for handle '{handle}', skipping SSA URL"
                    )
                    skipped += 1
                    continue
                if dry_run:
                    self.stdout.write(
                        f"[DRY RUN] Would set SSA URL for {member} to {url}"
                    )
                else:
                    member.ssa_url = url
                    member.save(update_fields=["ssa_url"])
                    self.stdout.write(f"Set SSA URL for {member} to {url}")
                updated += 1
            self.stdout.write(
                self.style.SUCCESS(
                    f"SSA URL import complete. Total processed: {updated + skipped}, Updated: {updated}, Skipped: {skipped}"
                )
            )
            # If only updating SSA URLs, exit early
            if not dry_run:
                return

        # Continue with badge import as before
        with conn.cursor() as cursor:
            cursor.execute("SELECT handle, badge, earned_date FROM badges_earned")
            rows = cursor.fetchall()

        imported = 0
        skipped = 0

        for handle, badge_name, earned_date in rows:
            handle = handle.strip()
            badge_name = badge_name.strip()
            badge_name = BADGE_NAME_MAP.get(badge_name, badge_name)

            try:
                member = Member.objects.get(legacy_username=handle)
            except Member.DoesNotExist:
                logger.warning(
                    f"No member found for handle '{handle}', skipping badge '{badge_name}'"
                )
                skipped += 1
                continue

            try:
                badge = Badge.objects.get(name__iexact=badge_name)
            except Badge.DoesNotExist:
                logger.warning(f"Badge '{badge_name}' not found, skipping for {handle}")
                skipped += 1
                continue

            if dry_run:
                self.stdout.write(f"[DRY RUN] Would assign {badge_name} to {member}")
            else:
                mb, created = MemberBadge.objects.get_or_create(
                    member=member,
                    badge=badge,
                    defaults={"date_awarded": earned_date or date.today(), "notes": ""},
                )
                if created:
                    self.stdout.write(f"Assigned {badge_name} to {member}")
                else:
                    self.stdout.write(
                        f"{badge_name} already exists for {member}, skipping"
                    )
            imported += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Import complete. Total processed: {imported + skipped}, Imported: {imported}, Skipped: {skipped}"
            )
        )
