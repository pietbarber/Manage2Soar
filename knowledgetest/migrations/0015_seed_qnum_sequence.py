# Data migration: seed the QuestionQnumSequence high-water mark from
# pre-existing data.  Migration 0014 created the sequence row with
# last_allocated=0, which would let the UI allocator reuse qnums of
# questions imported before the sequence existed (and, once deleted, of
# questions retained only in attempt snapshots).  The logic is
# duplicated from knowledgetest.models on purpose: data migrations must
# stay self-contained so later model changes cannot break re-runs.

from django.db import migrations
from django.db.models import Max


def _max_snapshot_qnum(attempt_model):
    max_qnum = 0
    # chunked iteration: each snapshot embeds the full question HTML, so
    # materializing the whole attempt table at once would spike memory on
    # large deployments during migrate.
    snapshots = (
        attempt_model.objects.exclude(question_snapshot=None)
        .values_list("question_snapshot", flat=True)
        .iterator(chunk_size=200)
    )
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        for entry in snapshot.get("questions") or []:
            if not isinstance(entry, dict):
                continue
            try:
                qnum = int(entry["qnum"])
            except (KeyError, TypeError, ValueError):
                continue
            if qnum > max_qnum:
                max_qnum = qnum
    return max_qnum


def seed_qnum_sequence(apps, schema_editor):
    Question = apps.get_model("knowledgetest", "Question")
    WrittenTestAttempt = apps.get_model("knowledgetest", "WrittenTestAttempt")
    QuestionQnumSequence = apps.get_model("knowledgetest", "QuestionQnumSequence")

    max_qnum = Question.objects.aggregate(m=Max("qnum"))["m"] or 0
    max_qnum = max(max_qnum, _max_snapshot_qnum(WrittenTestAttempt))

    seq, _created = QuestionQnumSequence.objects.get_or_create(pk=1)
    if max_qnum > seq.last_allocated:
        seq.last_allocated = max_qnum
        seq.save(update_fields=["last_allocated"])


class Migration(migrations.Migration):
    dependencies = [
        ("knowledgetest", "0014_questionqnumsequence"),
    ]

    operations = [
        migrations.RunPython(seed_qnum_sequence, migrations.RunPython.noop),
    ]