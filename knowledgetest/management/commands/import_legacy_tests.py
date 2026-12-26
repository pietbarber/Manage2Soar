"""Import written-test categories and questions from the legacy database.

Connects with ``psycopg2`` to ``settings.DATABASES["legacy"]``, using client
encoding ``WIN1252``, and reads the ``qcodes`` and ``test_contents`` tables.
The command defines no options of its own and has no dry-run mode.

Categories are created when missing, before the transaction opens. Questions
are then handled in one ``transaction.atomic()`` block that first locks the
``QuestionIdSequence`` row and, at the end, raises its counter to the highest
``qnum`` handled if the counter is lower. A row whose category is unknown is
skipped with a message. A question whose ``qnum`` already exists keeps its
content, but its ``updated_by`` is reset to the member whose
``legacy_username`` matches, or to null when none does; that save runs the
``post_save`` receiver in ``knowledgetest.signals``.

"Legacy import complete." is written from a ``finally`` block, so it is also
printed when an error is raised while reading or importing.
"""

# knowledgetest/management/commands/import_legacy_tests.py
from datetime import datetime, time, timezone

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from knowledgetest.models import Question, QuestionCategory, QuestionIdSequence
from members.models import Member


class Command(BaseCommand):
    help = "Import legacy written-test questions and categories from the legacy DB"

    def handle(self, *args, **options):
        self.stdout.write(
            "Connecting to legacy database via settings.DATABASES['legacy']..."
        )
        legacy_conf = settings.DATABASES["legacy"]
        conn = psycopg2.connect(
            dbname=legacy_conf["NAME"],
            user=legacy_conf["USER"],
            password=legacy_conf["PASSWORD"],
            host=legacy_conf.get("HOST", ""),
            port=legacy_conf.get("PORT", ""),
        )
        # Ensure correct decoding of Windows-1252 content
        conn.set_client_encoding("WIN1252")

        try:
            with conn.cursor() as cursor:
                # Import categories from qcodes
                cursor.execute("SELECT qcode, description FROM qcodes;")
                for qcode, desc in cursor.fetchall():
                    cat, created = QuestionCategory.objects.get_or_create(
                        code=qcode, defaults={"description": desc}
                    )
                    status = "created" if created else "exists"
                    self.stdout.write(f"Category {qcode}: {status}")

                # Import questions from test_contents
                cursor.execute(
                    """
                    SELECT qnum, code, question, a, b, c, d, answer,
                           explanation, lastupdated, updatedby
                    FROM test_contents
                    ORDER BY qnum;
                    """
                )
                rows = cursor.fetchall()

                with transaction.atomic():
                    # Acquire the qnum sequence lock BEFORE touching any
                    # question rows, so this import and the UI allocator
                    # always take locks in the same order (sequence ->
                    # question).  Taking the sequence lock only at the
                    # end (via the conditional update below) could
                    # deadlock against a concurrent question creation:
                    # the allocator holds the sequence lock while
                    # inserting a question row this import waits to
                    # upsert, while the import waits for the sequence
                    # lock the allocator holds.
                    QuestionIdSequence.objects.get_or_create(id=1)
                    QuestionIdSequence.objects.select_for_update().get(id=1)

                    max_imported_qnum = 0
                    for row in rows:
                        (
                            qnum,
                            code,
                            question_text,
                            a,
                            b,
                            c,
                            d,
                            answer,
                            explanation,
                            lastupdated,
                            updatedby,
                        ) = row

                        # Lookup category
                        try:
                            cat = QuestionCategory.objects.get(code=code)
                        except QuestionCategory.DoesNotExist:
                            self.stdout.write(
                                self.style.ERROR(
                                    f"Skipping Q{qnum}: unknown category '{code}'"
                                )
                            )
                            continue

                        # Map legacy_username to Member
                        member = None
                        if updatedby:
                            try:
                                member = Member.objects.get(legacy_username=updatedby)
                            except Member.DoesNotExist:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Member with legacy_username '{updatedby}' not found; leaving updated_by NULL for Q{qnum}"
                                    )
                                )

                        # Create or get question
                        q, created = Question.objects.get_or_create(
                            qnum=qnum,
                            defaults={
                                "category": cat,
                                "question_text": question_text,
                                "option_a": a,
                                "option_b": b,
                                "option_c": c,
                                "option_d": d,
                                "correct_answer": answer.strip()[0] if answer else "",
                                "explanation": explanation or "",
                                # Legacy lastupdated is date-only; coerce
                                # explicitly to aware UTC midnight instead of
                                # relying on silent date->datetime adaptation.
                                "last_updated": (
                                    datetime.combine(
                                        lastupdated, time.min, tzinfo=timezone.utc
                                    )
                                    if lastupdated
                                    else None
                                ),
                                # set FK via member instance
                                "updated_by": member,
                            },
                        )
                        action = "imported" if created else "exists"

                        # Always update the updated_by field on reimport
                        if not created:
                            q.updated_by = member
                            q.save(update_fields=["updated_by"])
                            action = "updated"

                        max_imported_qnum = max(max_imported_qnum, q.qnum)
                        self.stdout.write(f"Question {qnum}: {action}")

                    if rows:
                        # This is a supported non-UI insert path: qnums
                        # assigned here bypass the allocator, so advance
                        # the persistent high-water mark to cover them
                        # (a number is never burned by a rolled-back
                        # import because this runs in the same
                        # transaction).  The __lt guard keeps the mark
                        # monotonic, matching Question.save()'s contract.
                        QuestionIdSequence.objects.filter(
                            id=1, last_allocated_qnum__lt=max_imported_qnum
                        ).update(last_allocated_qnum=max_imported_qnum)
        finally:
            conn.close()
            self.stdout.write(self.style.SUCCESS("Legacy import complete."))
