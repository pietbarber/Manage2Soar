"""Add the persistent, monotonic ``Question.qnum`` allocator.

``MAX(qnum) + 1`` reused identifiers whenever the highest-numbered question
was deleted.  The singleton sequence row created here is locked with
``select_for_update()`` during allocation and never decreases, so allocated
qnums are never reused.  It starts at zero and is compared against the live
``MAX(qnum)`` at allocation time, so existing questions cannot collide with
it and no data backfill is needed.
"""

from django.db import migrations, models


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
    ]
