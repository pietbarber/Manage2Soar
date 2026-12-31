import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse

from knowledgetest.models import (
    Question,
    QuestionCategory,
    WrittenTestAssignment,
    WrittenTestTemplate,
)
from members.models import Member
from siteconfig.models import MembershipStatus


@pytest.mark.django_db
class TestCreateWrittenTestView(TestCase):
    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )

        cls.instructor = Member.objects.create_user(
            username="instructor_ctv",
            first_name="Test",
            last_name="Instructor",
            email="instructor_ctv@example.com",
            password="testpass123",
            membership_status="Full Member",
            instructor=True,
        )
        cls.instructor._sync_groups()
        cls.student = Member.objects.create_user(
            username="student_ctv",
            first_name="Test",
            last_name="Student",
            email="student_ctv@example.com",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.url = reverse("instructors:create-written-test")

    def test_get_includes_weight_fields_and_weight_inputs_when_categories_exist(self):
        QuestionCategory.objects.create(code="GF", description="Ground Fundamentals")
        QuestionCategory.objects.create(code="WX", description="Weather")

        self.client.force_login(self.instructor)
        response = self.client.get(self.url)

        assert response.status_code == 200
        assert "weight_fields" in response.context

        weight_field_names = [field.name for field in response.context["weight_fields"]]
        assert weight_field_names == ["weight_GF", "weight_WX"]

        content = response.content.decode("utf-8")
        assert 'name="weight_GF"' in content
        assert 'name="weight_WX"' in content

    def test_get_shows_empty_state_when_no_categories_exist(self):
        self.client.force_login(self.instructor)
        response = self.client.get(self.url)

        assert response.status_code == 200
        assert "weight_fields" in response.context
        assert list(response.context["weight_fields"]) == []
        assert b"No question categories are configured yet." in response.content

    def test_training_record_viewer_cannot_create_written_tests(self):
        viewer = Member.objects.create_user(
            username="viewer_ctv",
            password="testpass123",
            membership_status="Full Member",
        )
        permission = Permission.objects.get(
            content_type=ContentType.objects.get(
                app_label="instructors", model="instructionreport"
            ),
            codename="view_trainingrecord",
        )
        viewer.user_permissions.add(permission)
        self.client.force_login(viewer)

        response = self.client.get(self.url)

        assert response.status_code == 403

    def test_self_assigned_test_shows_practice_warning_and_no_assignment(self):
        category = QuestionCategory.objects.create(code="PRE", description="Pre-Solo")
        Question.objects.create(
            qnum=9001,
            category=category,
            question_text="Practice question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )

        self.client.force_login(self.instructor)
        response = self.client.post(
            self.url,
            {
                "student": self.instructor.pk,
                "pass_percentage": "100",
                "description": "Self practice",
                "must_include": "",
                "weight_PRE": "1",
            },
            follow=True,
        )

        assert response.status_code == 200
        template = WrittenTestTemplate.objects.latest("pk")
        assert not WrittenTestAssignment.objects.filter(
            template=template, student=self.instructor
        ).exists()

        messages = [m.message for m in response.context["messages"]]
        assert any("Practice test created for yourself" in msg for msg in messages)
        assert any(
            reverse("knowledgetest:quiz-start", args=[template.pk]) in msg
            for msg in messages
        )

    def test_post_without_weights_or_must_include_is_rejected(self):
        """A zero-question selection must re-render the form, not create a test.

        A retired-only must_include list can make the selector end up with an
        empty pool, and all-zero weights make the weight draw select nothing;
        either way the view must reject the submission instead of saving an
        empty written test.
        """
        category = QuestionCategory.objects.create(code="GF", description="Ground")
        Question.objects.create(
            qnum=9101,
            category=category,
            question_text="Only question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
            is_retired=True,
        )
        templates_before = WrittenTestTemplate.objects.count()

        self.client.force_login(self.instructor)
        response = self.client.post(
            self.url,
            {
                "student": self.student.pk,
                "pass_percentage": "80",
                "description": "Empty test?",
                "must_include": "9101",
                "weight_GF": "0",
            },
        )

        assert response.status_code == 200  # re-rendered form, not a redirect
        assert WrittenTestTemplate.objects.count() == templates_before
        assert b"No questions selected" in response.content
