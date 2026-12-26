"""Set members' profile photo paths from ``member_photos.csv``.

Reads the file that ``export_member_photos`` writes, from the current working
directory, and assigns each non-empty ``profile_photo`` path to the member with
that username. It sets the path only: the images are assumed to be in media
storage already, and no thumbnails are created. Each change is a full
``Member.save()``, and there is no ``--dry-run`` option.
"""

import csv

from django.core.management.base import BaseCommand

from members.models import Member


class Command(BaseCommand):
    help = "Import member profile photos from CSV. Assumes images are already in the correct media directory."

    def handle(self, *args, **kwargs):
        with open("member_photos.csv", newline="") as csvfile:
            reader = csv.DictReader(csvfile)
            for row in reader:
                if row["profile_photo"]:
                    try:
                        m = Member.objects.get(username=row["username"])
                        m.profile_photo = row["profile_photo"]
                        m.save()
                        self.stdout.write(
                            self.style.SUCCESS(f"Set photo for {m.username}")
                        )
                    except Member.DoesNotExist:
                        self.stdout.write(
                            self.style.WARNING(f"Member {row['username']} not found.")
                        )
