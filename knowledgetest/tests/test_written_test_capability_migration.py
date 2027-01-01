"""Regression tests for written-test capability migration ordering."""

import pytest
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse

from knowledgetest.models import Question, QuestionCategory, WrittenTestTemplate
from members.models import Member
from members.tests.role_fixtures import seed_operational_grant_roles
from siteconfig.models import MembershipStatus

WRITTEN_TEST_CAPABILITIES = {
    "start_unassigned_written_test",
    "delete_any_written_test_attempt",
    "view_recent_written_tests",
    "delete_any_pending_written_test_assignment",
}


def _instructor_admin_capabilities():
    group, _ = Group.objects.get_or_create(name="Instructor Admins")
    return (
        set(
            group.permissions.filter(
                content_type__app_label="knowledgetest"
            ).values_list("codename", flat=True)
        )
        & WRITTEN_TEST_CAPABILITIES
    )


@pytest.mark.django_db(transaction=True)
def test_fresh_migration_creates_and_grants_all_written_test_capabilities():
    """0008 repairs the grant when 0007 ran before post_migrate permissions."""
    seed_operational_grant_roles()
    executor = MigrationExecutor(connection)
    leaf_targets = executor.loader.graph.leaf_nodes()
    before = ("knowledgetest", "0007_grant_written_test_capabilities")
    after = (
        "knowledgetest",
        "0008_create_and_grant_written_test_capabilities",
    )

    try:
        executor.migrate([before])
        Permission.objects.filter(
            content_type__app_label="knowledgetest",
            codename__in=WRITTEN_TEST_CAPABILITIES,
        ).delete()

        MigrationExecutor(connection).migrate([after])

        assert _instructor_admin_capabilities() == WRITTEN_TEST_CAPABILITIES
        assert Permission.objects.filter(
            content_type__app_label="knowledgetest",
            codename__in=WRITTEN_TEST_CAPABILITIES,
        ).count() == len(WRITTEN_TEST_CAPABILITIES)
    finally:
        MigrationExecutor(connection).migrate(leaf_targets)


@pytest.mark.django_db(transaction=True)
def test_written_test_migration_rollback_preserves_existing_grant():
    seed_operational_grant_roles()
    executor = MigrationExecutor(connection)
    leaf_targets = executor.loader.graph.leaf_nodes()
    permission = Permission.objects.get(
        content_type__app_label="knowledgetest",
        codename="view_recent_written_tests",
    )
    group, _ = Group.objects.get_or_create(name="Instructor Admins")
    group.permissions.add(permission)
    before = ("knowledgetest", "0006_written_test_capability_permissions")

    try:
        executor.migrate([before])
        group = Group.objects.get(name="Instructor Admins")
        assert group.permissions.filter(pk=permission.pk).exists()
    finally:
        MigrationExecutor(connection).migrate(leaf_targets)


@pytest.mark.django_db(transaction=True)
def test_sequence_migration_seeds_counter_from_existing_questions():
    """0014 seeds the qnum counter with the highest qnum in existence.

    Regression: with an unseeded counter, deleting the highest question
    before the first create could re-allocate its qnum (the live MAX(qnum)
    had fallen back), letting an in-progress attempt snapshot reference a
    different question under the same id.
    """
    from knowledgetest.models import QuestionIdSequence

    seed_operational_grant_roles()
    executor = MigrationExecutor(connection)
    leaf_targets = executor.loader.graph.leaf_nodes()
    before = ("knowledgetest", "0013_create_and_grant_question_bank_capability")
    after = ("knowledgetest", "0014_questionidsequence")

    category = QuestionCategory.objects.create(code="SEQ", description="Seed")
    Question.objects.create(
        qnum=500,
        category=category,
        question_text="Seeded question?",
        option_a="A",
        option_b="B",
        option_c="C",
        option_d="D",
        correct_answer="A",
    )

    try:
        # Rolling back to 0013 drops the sequence table; re-applying 0014
        # must recreate it seeded from the surviving MAX(qnum), not 0.
        MigrationExecutor(connection).migrate([before])
        MigrationExecutor(connection).migrate([after])

        sequence = QuestionIdSequence.objects.get(id=1)
        assert sequence.last_allocated_qnum == 500
    finally:
        MigrationExecutor(connection).migrate(leaf_targets)


@pytest.mark.django_db
def test_instructor_admin_can_start_unassigned_written_test_after_migration(client):
    """The migrated group grant enables the actual instructor-facing flow."""
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    instructor = Member.objects.create_user(
        username="fresh-written-test-instructor",
        password="password",
        membership_status="Full Member",
    )
    instructor.groups.add(Group.objects.get(name="Instructor Admins"))

    category = QuestionCategory.objects.create(code="FRESH", description="Fresh")
    question = Question.objects.create(
        qnum=9901,
        category=category,
        question_text="Fresh-install question?",
        option_a="A",
        option_b="B",
        option_c="C",
        option_d="D",
        correct_answer="A",
    )
    template = WrittenTestTemplate.objects.create(name="Fresh-install test")
    template.questions.add(question, through_defaults={"order": 1})

    client.force_login(instructor)
    response = client.get(reverse("knowledgetest:quiz-start", args=[template.pk]))

    assert response.status_code == 200
