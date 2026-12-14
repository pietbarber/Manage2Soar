"""Add the persistent, monotonic ``Question.qnum`` allocator.

``MAX(qnum) + 1`` reused identifiers whenever the highest-numbered question
was deleted.  The singleton sequence row created here is locked with
``select_for_update()`` during allocation and never decreases, so allocated
qnums are never reused.  The counter is seeded from the existing
``MAX(qnum)`` in this migration, and ``Question.save()`` keeps it in step
for creation paths that do not allocate through the view (e.g. Django
admin), so a deleted highest question can never free its qnum again.
"""

from django.db import migrations, models
from django.db.models import Max


def seed_sequence_from_existing_questions(apps, schema_editor):
    """Seed the counter with the highest qnum that exists at migration time.

    Without this the counter starts at zero and is compared against the
    live ``MAX(qnum)`` at allocation time; if the highest question was
    deleted before the first create, ``MAX(qnum)`` would fall back and the
    deleted qnum could be re-allocated even though an in-progress attempt
    snapshot still references the old question.
    """
    Question = apps.get_model("knowledgetest", "Question")
    QuestionIdSequence = apps.get_model("knowledgetest", "QuestionIdSequence")
    max_qnum = Question.objects.aggregate(m=Max("qnum"))["m"] or 0
    QuestionIdSequence.objects.update_or_create(
        id=1, defaults={"last_allocated_qnum": max_qnum}
    )


def unseed_sequence(apps, schema_editor):
    QuestionIdSequence = apps.get_model("knowledgetest", "QuestionIdSequence")
    QuestionIdSequence.objects.filter(id=1).update(last_allocated_qnum=0)


class Migration(migrations.Migration):

    dependencies = [
        ("knowledgetest", "0013_create_and_grant_question_bank_capability"),
    ]

    operations = [
        migrations.CreateModel(
            name="QuestionIdSequence",
            fields=[
                (
                    "id",
                    models.PositiveIntegerField(
                        default=1, primary_key=True, serialize=False
                    ),
                ),
                (
                    "last_allocated_qnum",
                    models.PositiveIntegerField(
                        default=0,
                        help_text="Highest qnum ever allocated; never decreases.",
                    ),
                ),
            ],
            options={
                "verbose_name": "question ID sequence",
                "verbose_name_plural": "question ID sequence",
            },
        ),
        migrations.RunPython(
            seed_sequence_from_existing_questions,
            unseed_sequence,
        ),
    ]
