import json
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.shortcuts import resolve_url
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from instructors.models import InstructionReport
from knowledgetest.models import (
    Question,
    QuestionCategory,
    TestPreset,
    WrittenTestAnswer,
    WrittenTestAssignment,
    WrittenTestAttempt,
    WrittenTestTemplate,
)

try:
    from notifications.models import Notification
except ImportError:
    Notification = None

User = get_user_model()


class QuizFlowTests(TestCase):

    def begin_attempt(self, student):
        """Start a test the way the UI does: POST quiz-start, then return the
        created in-progress attempt (with its snapshot)."""
        start_url = reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        resp = self.client.post(start_url)
        self.assertEqual(
            resp.status_code, 302, "Expected start to redirect to the quiz"
        )
        return WrittenTestAttempt.objects.get(
            template=self.tmpl,
            student=student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        )

    def test_student_submission_records_attempt_and_scores(self):
        """
        Simulate a student submitting answers to a written test and verify:
        - Attempt is recorded
        - Score is 50% and marked as passed
        - Two answer records exist, one correct and one incorrect
        """
        # Log in as the student
        login_success = self.client.login(username="student", password="pass")
        self.assertTrue(login_success, "Login failed for test user")

        # Ensure the assignment exists and is incomplete
        from knowledgetest.models import WrittenTestAssignment

        assignment = WrittenTestAssignment.objects.filter(
            template=self.tmpl, student=self.student, completed=False
        ).first()
        self.assertIsNotNone(
            assignment, "Assignment does not exist or is already completed"
        )

        # Start the test (creates the in-progress attempt + snapshot), then
        # POST answers bound to that attempt (1 correct, 1 incorrect)
        attempt = self.begin_attempt(self.student)
        submit_url = reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk])
        payload = {
            "answers": json.dumps({"1": "A", "2": "C"}),
            "attempt_pk": attempt.pk,
        }
        resp = self.client.post(submit_url, payload)
        self.assertEqual(
            resp.status_code, 302, f"Expected redirect, got {resp.status_code}"
        )

        # Check WrittenTestAttempt
        from knowledgetest.models import WrittenTestAnswer, WrittenTestAttempt

        attempt = WrittenTestAttempt.objects.get(student=self.student)
        self.assertIsNotNone(attempt.score_percentage)
        score = (
            float(attempt.score_percentage)
            if attempt.score_percentage is not None
            else 0.0
        )
        self.assertAlmostEqual(score, 50.0)
        self.assertTrue(attempt.passed)

        # Check answer records
        answers = WrittenTestAnswer.objects.filter(attempt=attempt)
        self.assertEqual(answers.count(), 2)
        a1 = answers.get(question=self.q1)
        self.assertTrue(a1.is_correct)
        a2 = answers.get(question=self.q2)
        self.assertFalse(a2.is_correct)

    def setUp(self):
        # create a student user
        self.student = User.objects.create_user(username="student", password="pass")
        # Set membership_status to an allowed value for active_member_required
        self.student.membership_status = "Student Member"
        self.student.save()
        # create category & questions
        self.cat = QuestionCategory.objects.create(code="PRE", description="Pre-solo")
        self.q1 = Question.objects.create(
            qnum=1,
            category=self.cat,
            question_text="Q1?",
            option_a="A1",
            option_b="B1",
            option_c="C1",
            option_d="D1",
            correct_answer="A",
        )
        self.q2 = Question.objects.create(
            qnum=2,
            category=self.cat,
            question_text="Q2?",
            option_a="A2",
            option_b="B2",
            option_c="C2",
            option_d="D2",
            correct_answer="B",
        )
        # make a template and add questions in order
        self.tmpl = WrittenTestTemplate.objects.create(
            name="Pre-solo Test", pass_percentage=50
        )
        # through_defaults requires Django ≥3.2; otherwise set order manually
        self.tmpl.questions.add(self.q1, through_defaults={"order": 1})
        self.tmpl.questions.add(self.q2, through_defaults={"order": 2})

        self.client = Client(enforce_csrf_checks=False)
        self.client.login(username="student", password="pass")

        # Assign the test to the student so they can submit answers
        from knowledgetest.models import WrittenTestAssignment

        WrittenTestAssignment.objects.create(
            template=self.tmpl, student=self.student, instructor=None, completed=False
        )

    def test_start_view_renders_questions(self):
        # Ensure assignment exists
        from knowledgetest.models import WrittenTestAssignment

        self.assertTrue(
            WrittenTestAssignment.objects.filter(
                template=self.tmpl, student=self.student
            ).exists()
        )
        url = reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        # ensure questions context is present and valid
        questions = resp.context["questions"]
        self.assertEqual(len(questions), 2)
        self.assertIn("qnum", questions[0])
        self.assertIn("option_a", questions[0])

    def test_start_view_shows_assigner_and_no_one_sitting(self):
        """Issue #1130: the start page renders the test name and the
        assigning instructor, and no longer hints at a one-sitting
        requirement (there is no enforced time limit)."""
        instructor = User.objects.create_user(
            username="instr1130",
            password="pass",
            first_name="Ivy",
            last_name="Instructor",
        )
        instructor.membership_status = "Student Member"
        instructor.save()
        self.tmpl.created_by = instructor
        self.tmpl.save(update_fields=["created_by"])

        url = reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        # the template object is now available in the context
        self.assertEqual(resp.context["template"], self.tmpl)
        # the test name and the assigning instructor are rendered
        self.assertContains(resp, self.tmpl.name)
        self.assertContains(resp, "Ivy Instructor")
        # the misleading one-sitting requirement is gone
        self.assertNotContains(resp, "one sitting")

    def test_submit_creates_attempt_and_answers(self):
        attempt = self.begin_attempt(self.student)
        submit_url = reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk])
        # 1 correct (A), 1 wrong (C)
        payload = {
            "answers": json.dumps({"1": "A", "2": "C"}),
            "attempt_pk": attempt.pk,
        }
        resp = self.client.post(submit_url, payload)
        # should redirect to result page
        self.assertEqual(resp.status_code, 302)
        attempt = WrittenTestAttempt.objects.get(student=self.student)
        # score = 1/2 * 100 = 50 → passes (threshold=50)
        score = (
            float(attempt.score_percentage)
            if attempt.score_percentage is not None
            else 0.0
        )
        self.assertAlmostEqual(score, 50.0)
        self.assertTrue(attempt.passed)
        # two answer records
        answers = WrittenTestAnswer.objects.filter(attempt=attempt)
        self.assertEqual(answers.count(), 2)
        a1 = answers.get(question=self.q1)
        self.assertTrue(a1.is_correct)
        a2 = answers.get(question=self.q2)
        self.assertFalse(a2.is_correct)

    def test_invalid_payload_returns_error(self):
        attempt = self.begin_attempt(self.student)
        submit_url = reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk])
        # malformed JSON
        resp = self.client.post(
            submit_url, {"answers": "{bad json", "attempt_pk": attempt.pk}
        )
        # should render the quiz template with form errors, leaving the
        # attempt untouched and still in progress
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Invalid answer payload")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WrittenTestAttempt.STATUS_IN_PROGRESS)
        self.assertIsNone(attempt.score_percentage)


class WrittenTestDeleteTests(TestCase):
    """Test cases for written test deletion functionality"""

    def setUp(self):
        # Create test users
        self.student = User.objects.create_user(username="student", password="pass")
        self.student.membership_status = "Student Member"
        self.student.save()

        self.instructor = User.objects.create_user(
            username="instructor", password="pass"
        )
        self.instructor.membership_status = "Full Member"
        self.instructor.is_staff = True
        self.instructor.save()

        self.other_user = User.objects.create_user(username="other", password="pass")
        self.other_user.membership_status = "Full Member"
        self.other_user.save()

        # Create test data
        self.cat = QuestionCategory.objects.create(code="PRE", description="Pre-solo")
        self.q1 = Question.objects.create(
            qnum=1,
            category=self.cat,
            question_text="Q1?",
            option_a="A1",
            option_b="B1",
            option_c="C1",
            option_d="D1",
            correct_answer="A",
        )

        self.tmpl = WrittenTestTemplate.objects.create(
            name="Test Template", pass_percentage=70
        )
        self.tmpl.questions.add(self.q1, through_defaults={"order": 1})

        # Create attempt (a graded record under the current lifecycle is final)
        self.attempt = WrittenTestAttempt.objects.create(
            student=self.student,
            template=self.tmpl,
            instructor=self.instructor,
            score_percentage=80.0,
            passed=True,
            status=WrittenTestAttempt.STATUS_COMPLETED,
        )

        self.assignment = WrittenTestAssignment.objects.create(
            template=self.tmpl,
            student=self.student,
            instructor=self.instructor,
            completed=True,
            attempt=self.attempt,
        )

        # Create instruction report
        self.instruction_report = InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date="2024-01-01",
            report_text="Test instruction",
        )

    def test_anonymous_user_cannot_delete(self):
        """Anonymous users should be redirected to login"""
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_student_can_delete_own_attempt(self):
        """Students should be able to delete their own attempts"""
        self.client.login(username="student", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_instructor_can_delete_student_attempt(self):
        """Instructors should be able to delete their students' attempts"""
        self.client.login(username="instructor", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_other_student_cannot_delete(self):
        """Other students should not be able to delete attempts"""
        self.client.login(username="other", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_staff_can_delete_any_attempt(self):
        """Staff users should be able to delete any attempt"""
        staff_user = User.objects.create_user(
            username="staff", password="pass", membership_status="Full Member"
        )
        staff_user.is_staff = True
        staff_user.save()
        staff_user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="knowledgetest",
                codename="delete_any_written_test_attempt",
            )
        )

        self.client.login(username="staff", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_delete_cascades_to_answers(self):
        """Deleting an attempt should cascade to delete related answers"""
        # Create an answer for the attempt
        WrittenTestAnswer.objects.create(
            attempt=self.attempt, question=self.q1, selected_answer="A", is_correct=True
        )

        self.client.login(username="student", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())
        self.assertFalse(
            WrittenTestAnswer.objects.filter(attempt=self.attempt).exists()
        )

    def test_instruction_report_persists_after_attempt_deletion(self):
        """InstructionReport should remain valid after attempt deletion (independent entities)"""
        self.client.login(username="student", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.post(url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=self.attempt.pk).exists())

        # Instruction report should still exist (they are independent)
        self.instruction_report.refresh_from_db()
        self.assertIsNotNone(self.instruction_report)

    def test_get_request_shows_confirmation_page(self):
        """GET request should show confirmation page"""
        self.client.login(username="student", password="pass")
        url = reverse("knowledgetest:quiz-attempt-delete", args=[self.attempt.pk])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Are you sure")
        self.assertContains(response, self.attempt.template.name)

    def test_completion_creates_test_attempt(self):
        """Test that completing a test creates a WrittenTestAttempt correctly"""
        # Create a fresh student and assignment for this test
        new_student = User.objects.create_user(username="newstudent", password="pass")
        new_student.membership_status = "Student Member"
        new_student.save()

        assignment = WrittenTestAssignment.objects.create(
            template=self.tmpl,
            student=new_student,
            instructor=self.instructor,
            completed=False,
        )

        # Login as the new student
        self.client.login(username="newstudent", password="pass")

        # Start the test, then submit bound to the in-progress attempt
        start_url = reverse("knowledgetest:quiz-start", args=[self.tmpl.pk])
        start_response = self.client.post(start_url)
        self.assertEqual(start_response.status_code, 302)
        attempt = WrittenTestAttempt.objects.get(
            template=self.tmpl, student=new_student
        )
        submit_url = reverse("knowledgetest:quiz-submit", args=[self.tmpl.pk])
        payload = {
            "answers": json.dumps({"1": "A"}),
            "attempt_pk": attempt.pk,
        }
        response = self.client.post(submit_url, payload)

        # Check that attempt was created
        attempt = WrittenTestAttempt.objects.get(student=new_student)
        self.assertIsNotNone(attempt)
        self.assertTrue(attempt.passed)  # Should pass with 100% correct

        # Now delete the attempt and verify it's gone
        delete_url = reverse("knowledgetest:quiz-attempt-delete", args=[attempt.pk])
        delete_response = self.client.post(delete_url)
        self.assertEqual(delete_response.status_code, 302)

        # Attempt should be deleted
        self.assertFalse(WrittenTestAttempt.objects.filter(pk=attempt.pk).exists())


class TestPresetTests(TestCase):
    """Test cases for TestPreset model and functionality"""

    def setUp(self):
        # Clear existing presets from migration data for clean testing
        TestPreset.objects.all().delete()

        # Create test categories
        self.cat_gf = QuestionCategory.objects.create(
            code="GF", description="Ground Fundamentals"
        )
        self.cat_st = QuestionCategory.objects.create(
            code="ST", description="Soaring Technique"
        )
        self.cat_wx = QuestionCategory.objects.create(code="WX", description="Weather")

    def test_create_test_preset(self):
        """Test creating a basic test preset"""
        preset = TestPreset.objects.create(
            name="Test Preset",
            description="A test preset for unit testing",
            category_weights={"GF": 5, "ST": 3, "WX": 2},
            is_active=True,
            sort_order=50,
        )

        self.assertEqual(preset.name, "Test Preset")
        self.assertEqual(preset.description, "A test preset for unit testing")
        self.assertEqual(preset.category_weights, {"GF": 5, "ST": 3, "WX": 2})
        self.assertTrue(preset.is_active)
        self.assertEqual(preset.sort_order, 50)

    def test_preset_unique_name(self):
        """Test that preset names must be unique"""
        TestPreset.objects.create(name="Unique Test", is_active=True)

        with self.assertRaises(Exception):  # Should raise IntegrityError
            TestPreset.objects.create(name="Unique Test", is_active=False)

    def test_preset_str_method(self):
        """Test the string representation of TestPreset"""
        preset = TestPreset.objects.create(name="String Test", is_active=True)
        self.assertEqual(str(preset), "String Test")

    def test_preset_defaults(self):
        """Test default values for TestPreset fields"""
        preset = TestPreset.objects.create(name="Default Test")

        self.assertTrue(preset.is_active)  # Default should be True
        self.assertEqual(preset.sort_order, 100)  # Default should be 100
        self.assertEqual(preset.description, "")  # Default should be empty string
        self.assertEqual(preset.category_weights, {})  # Default should be empty dict
        self.assertIsNotNone(preset.created_at)
        self.assertIsNotNone(preset.updated_at)

    def test_preset_ordering(self):
        """Test that presets are ordered by sort_order then name"""
        preset_c = TestPreset.objects.create(name="C Preset", sort_order=30)
        preset_a = TestPreset.objects.create(name="A Preset", sort_order=10)
        preset_b = TestPreset.objects.create(name="B Preset", sort_order=20)

        presets = list(TestPreset.objects.all())
        self.assertEqual(presets[0], preset_a)
        self.assertEqual(presets[1], preset_b)
        self.assertEqual(presets[2], preset_c)

    def test_preset_ordering_by_name(self):
        """Test that presets with same sort_order are ordered by name"""
        preset_z = TestPreset.objects.create(name="Z Preset", sort_order=10)
        preset_a = TestPreset.objects.create(name="A Preset", sort_order=10)
        preset_m = TestPreset.objects.create(name="M Preset", sort_order=10)

        presets = list(TestPreset.objects.all())
        self.assertEqual(presets[0], preset_a)
        self.assertEqual(presets[1], preset_m)
        self.assertEqual(presets[2], preset_z)

    def test_get_active_presets(self):
        """Test the get_active_presets class method"""
        TestPreset.objects.create(name="Active 1", is_active=True, sort_order=10)
        TestPreset.objects.create(name="Active 2", is_active=True, sort_order=20)
        TestPreset.objects.create(name="Inactive 1", is_active=False, sort_order=15)
        TestPreset.objects.create(name="Inactive 2", is_active=False, sort_order=25)

        active_presets = list(TestPreset.get_active_presets())
        self.assertEqual(len(active_presets), 2)
        self.assertEqual(active_presets[0].name, "Active 1")
        self.assertEqual(active_presets[1].name, "Active 2")

    def test_get_presets_as_dict(self):
        """Test the get_presets_as_dict class method"""
        TestPreset.objects.create(
            name="Dict Test 1",
            is_active=True,
            sort_order=10,
            category_weights={"GF": 5, "ST": 3},
        )
        TestPreset.objects.create(
            name="Dict Test 2",
            is_active=True,
            sort_order=20,
            category_weights={"WX": 2},
        )
        TestPreset.objects.create(
            name="Inactive Dict", is_active=False, category_weights={"GF": 10}
        )

        presets_dict = TestPreset.get_presets_as_dict()

        self.assertEqual(len(presets_dict), 2)
        self.assertIn("Dict Test 1", presets_dict)
        self.assertIn("Dict Test 2", presets_dict)
        self.assertNotIn("Inactive Dict", presets_dict)
        self.assertEqual(presets_dict["Dict Test 1"], {"GF": 5, "ST": 3})
        self.assertEqual(presets_dict["Dict Test 2"], {"WX": 2})

    def test_get_total_questions(self):
        """Test the get_total_questions method"""
        preset_with_questions = TestPreset.objects.create(
            name="Questions Test", category_weights={"GF": 10, "ST": 5, "WX": 3}
        )
        preset_empty = TestPreset.objects.create(name="Empty Test", category_weights={})

        self.assertEqual(preset_with_questions.get_total_questions(), 18)
        self.assertEqual(preset_empty.get_total_questions(), 0)

    def test_preset_deletion_no_protection(self):
        """Test that presets can be deleted (no automatic protection)"""
        # Create a preset and a template that might reference it
        preset = TestPreset.objects.create(name="Deletable Preset", is_active=True)
        WrittenTestTemplate.objects.create(
            name="Test using Deletable Preset data", pass_percentage=70
        )

        # Deletion should succeed - no automatic protection
        preset.delete()

        # Preset should be gone
        self.assertFalse(TestPreset.objects.filter(name="Deletable Preset").exists())

    def test_preset_deletion_success(self):
        """Test that unused presets can be deleted successfully"""
        preset = TestPreset.objects.create(
            name="Another Deletable Preset", is_active=True
        )

        # Should be able to delete without error
        preset.delete()

        # Preset should be gone
        self.assertFalse(
            TestPreset.objects.filter(name="Another Deletable Preset").exists()
        )

    def test_bulk_delete_optimization(self):
        """Test that bulk delete uses values_list for efficiency"""
        # Create multiple test presets
        for i in range(3):
            TestPreset.objects.create(
                name=f"Bulk Delete Test {i}",
                description=f"Test preset {i} for bulk deletion",
                is_active=True,
            )

        # Verify they exist
        self.assertEqual(
            TestPreset.objects.filter(name__startswith="Bulk Delete Test").count(), 3
        )

        # Test that we can efficiently get names and delete
        queryset = TestPreset.objects.filter(name__startswith="Bulk Delete Test")

        # This is the optimized approach used in delete_queryset
        deleted_names = list(queryset.values_list("name", flat=True))
        self.assertEqual(len(deleted_names), 3)
        self.assertIn("Bulk Delete Test 0", deleted_names)
        self.assertIn("Bulk Delete Test 1", deleted_names)
        self.assertIn("Bulk Delete Test 2", deleted_names)

        # Test the delete operation
        count_deleted, _ = queryset.delete()
        self.assertEqual(count_deleted, 3)

        # Verify all were deleted
        self.assertEqual(
            TestPreset.objects.filter(name__startswith="Bulk Delete Test").count(), 0
        )


class TestPresetViewIntegrationTests(TestCase):
    """Test integration between TestPreset and views"""

    def setUp(self):
        # Clear existing presets from migration data for clean testing
        TestPreset.objects.all().delete()

        self.user = User.objects.create_user(username="testuser", password="pass")
        self.user.membership_status = "Full Member"
        self.user.is_staff = True
        self.user.save()

        # Create test categories
        self.cat_gf = QuestionCategory.objects.create(
            code="GF", description="Ground Fundamentals"
        )
        self.cat_st = QuestionCategory.objects.create(
            code="ST", description="Soaring Technique"
        )

        # Create test presets
        self.preset_active = TestPreset.objects.create(
            name="Active Test",
            description="Active preset for testing",
            category_weights={"GF": 5, "ST": 3},
            is_active=True,
            sort_order=10,
        )
        self.preset_inactive = TestPreset.objects.create(
            name="Inactive Test",
            description="Inactive preset for testing",
            category_weights={"GF": 2},
            is_active=False,
            sort_order=20,
        )

        # Add questions so POST create requests can build real tests.
        Question.objects.create(
            qnum=7001,
            category=self.cat_gf,
            question_text="GF integration question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
        Question.objects.create(
            qnum=7002,
            category=self.cat_st,
            question_text="ST integration question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="B",
        )
        # Seed extra questions so the "Active Test" preset weights
        # (GF=5, ST=3) stay within per-category availability: the builder
        # clamps preset weights to the active (non-retired) question count.
        for qnum in range(7003, 7007):
            Question.objects.create(
                qnum=qnum,
                category=self.cat_gf,
                question_text=f"GF integration question {qnum}?",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_answer="A",
            )
        for qnum in range(7007, 7009):
            Question.objects.create(
                qnum=qnum,
                category=self.cat_st,
                question_text=f"ST integration question {qnum}?",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_answer="B",
            )

        self.other_member = User.objects.create_user(
            username="integration-student",
            password="pass",
            membership_status="Full Member",
            email="integration-student@example.com",
        )

    def test_get_presets_function(self):
        """Test that get_presets() returns active presets from database"""
        from knowledgetest.views import get_presets

        presets = get_presets()

        # Should include active preset but not inactive
        self.assertIn("Active Test", presets)
        self.assertNotIn("Inactive Test", presets)
        self.assertEqual(presets["Active Test"], {"GF": 5, "ST": 3})

    def test_create_test_view_context(self):
        """Test that CreateWrittenTestView loads presets correctly"""
        self.client.login(username="testuser", password="pass")

        url = reverse("knowledgetest:create")
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("presets", response.context)
        self.assertIn("preset_objects", response.context)

        # Should have active presets
        preset_names = response.context["presets"]
        self.assertIn("Active Test", preset_names)
        self.assertNotIn("Inactive Test", preset_names)

    def test_create_test_with_preset_parameter(self):
        """Test that preset parameter correctly loads preset data"""
        self.client.login(username="testuser", password="pass")

        # Use the "Active Test" preset we created in setUp
        url = reverse("knowledgetest:create") + "?preset=Active%20Test"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]

        # Check that preset weights are loaded into form fields
        # Active Test preset has GF=5, ST=3 according to setUp
        weight_gf_field = form.fields.get("weight_GF")
        weight_st_field = form.fields.get("weight_ST")

        # The form should have the initial values from our preset
        self.assertIsNotNone(weight_gf_field)
        self.assertIsNotNone(weight_st_field)
        self.assertEqual(weight_gf_field.initial, 5)
        self.assertEqual(weight_st_field.initial, 3)

    def test_create_test_renders_question_weight_slots(self):
        """Create page should provide and render dynamic weight_* fields."""
        self.client.login(username="testuser", password="pass")

        url = reverse("knowledgetest:create")
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        weight_fields = response.context.get("weight_fields")
        if weight_fields is None:
            weight_fields = []
        self.assertGreaterEqual(len(weight_fields), 2)
        self.assertContains(response, 'name="weight_GF"')
        self.assertContains(response, 'name="weight_ST"')

    def test_create_self_practice_skips_assignment_and_notification(self):
        self.client.login(username="testuser", password="pass")
        mail.outbox = []
        if Notification is not None:
            Notification.objects.all().delete()

        response = self.client.post(
            reverse("knowledgetest:create"),
            {
                "student": self.user.pk,
                "pass_percentage": "100",
                "description": "Self practice integration",
                "must_include": "",
                "weight_GF": "1",
                "weight_ST": "0",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        template = WrittenTestTemplate.objects.latest("pk")
        self.assertFalse(
            WrittenTestAssignment.objects.filter(
                template=template, student=self.user
            ).exists()
        )
        if Notification is not None:
            self.assertFalse(Notification.objects.filter(user=self.user).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_create_assigned_member_creates_assignment_and_notification(self):
        self.client.login(username="testuser", password="pass")
        mail.outbox = []
        if Notification is not None:
            Notification.objects.all().delete()

        with override_settings(EMAIL_DEV_MODE_REDIRECT_TO="dev-null@example.com"):
            response = self.client.post(
                reverse("knowledgetest:create"),
                {
                    "student": self.other_member.pk,
                    "pass_percentage": "100",
                    "description": "Assigned integration",
                    "must_include": "",
                    "weight_GF": "1",
                    "weight_ST": "0",
                },
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        template = WrittenTestTemplate.objects.latest("pk")
        self.assertTrue(
            WrittenTestAssignment.objects.filter(
                template=template,
                student=self.other_member,
                instructor=self.user,
            ).exists()
        )
        if Notification is not None:
            self.assertTrue(
                Notification.objects.filter(
                    user=self.other_member,
                    message__icontains="assigned a new written test",
                ).exists()
            )

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        # EMAIL_DEV_MODE can redirect recipients in staging-like test configs.
        self.assertTrue(
            self.other_member.email in sent.to
            or self.other_member.email in sent.subject
        )
        self.assertIn("New Written Test Assigned", sent.subject)
        self.assertIn("Open Pending Tests", sent.alternatives[0][0])


class InstructorRecentTestsViewTests(TestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(
            username="recent-instructor",
            password="pass",
            membership_status="Full Member",
        )
        self.student = User.objects.create_user(
            username="recent-student",
            password="pass",
            membership_status="Student Member",
        )
        self.other_student = User.objects.create_user(
            username="recent-student-2",
            password="pass",
            membership_status="Full Member",
        )

        # Instructor access gate relies on at least one instruction report.
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=timezone.localdate(),
            report_text="Gate access report",
        )

        category = QuestionCategory.objects.create(code="RVT", description="Recent")
        question = Question.objects.create(
            qnum=9101,
            category=category,
            question_text="Recent test question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )

        self.template = WrittenTestTemplate.objects.create(
            name="Recent Template",
            pass_percentage=70,
            created_by=self.instructor,
        )
        self.template.questions.add(question, through_defaults={"order": 1})

        # One passed and one failed attempt (used by existing summary cards)
        WrittenTestAttempt.objects.create(
            template=self.template,
            student=self.student,
            instructor=self.instructor,
            score_percentage=90,
            passed=True,
            status=WrittenTestAttempt.STATUS_COMPLETED,
        )
        WrittenTestAttempt.objects.create(
            template=self.template,
            student=self.other_student,
            instructor=self.instructor,
            score_percentage=40,
            passed=False,
            status=WrittenTestAttempt.STATUS_COMPLETED,
        )

        # In-window pending assignment
        self.pending_assignment = WrittenTestAssignment.objects.create(
            template=self.template,
            student=self.student,
            instructor=self.instructor,
            completed=False,
        )

        # Completed assignment should not appear in pending table
        WrittenTestAssignment.objects.create(
            template=WrittenTestTemplate.objects.create(
                name="Completed Assignment Template",
                pass_percentage=70,
                created_by=self.instructor,
            ),
            student=self.other_student,
            instructor=self.instructor,
            completed=True,
        )

        # Old pending assignment should be excluded by 30-day window
        old_assignment = WrittenTestAssignment.objects.create(
            template=WrittenTestTemplate.objects.create(
                name="Old Assignment Template",
                pass_percentage=70,
                created_by=self.instructor,
            ),
            student=self.other_student,
            instructor=self.instructor,
            completed=False,
        )
        WrittenTestAssignment.objects.filter(pk=old_assignment.pk).update(
            assigned_at=timezone.now() - timedelta(days=45)
        )

        self.client.login(username="recent-instructor", password="pass")

    def test_recent_viewer_cannot_delete_unrelated_pending_assignment(self):
        viewer = User.objects.create_user(
            username="recent-viewer", membership_status="Full Member"
        )
        viewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="knowledgetest",
                codename="view_recent_written_tests",
            )
        )
        self.client.force_login(viewer)
        response = self.client.get(reverse("knowledgetest:instructor-recent-tests"))
        self.assertNotContains(
            response,
            reverse(
                "knowledgetest:assignment-delete", args=[self.pending_assignment.pk]
            ),
        )

    def test_instructor_recent_context_includes_pending_assignment_metrics(self):
        response = self.client.get(reverse("knowledgetest:instructor-recent-tests"))
        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context["total_recent"], 2)
        self.assertEqual(response.context["recent_passed"], 1)
        self.assertEqual(response.context["recent_failed"], 1)
        self.assertEqual(response.context["assigned_pending_recent"], 1)

        pending = list(response.context["assigned_pending_tests"])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].pk, self.pending_assignment.pk)
        self.assertGreaterEqual(pending[0].days_pending, 0)

    def test_pending_table_renders_above_recent_completions(self):
        response = self.client.get(reverse("knowledgetest:instructor-recent-tests"))
        self.assertEqual(response.status_code, 200)

        content = response.content.decode("utf-8")
        self.assertIn("Assigned Tests Not Yet Taken", content)
        self.assertIn("Recent Test Completions", content)
        self.assertTrue(
            content.index("Assigned Tests Not Yet Taken")
            < content.index("Recent Test Completions")
        )


class PendingTestsViewAccessTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username="pending-student",
            password="pass",
            membership_status="Student Member",
        )
        category = QuestionCategory.objects.create(code="PND", description="Pending")
        question = Question.objects.create(
            qnum=9201,
            category=category,
            question_text="Pending question?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
        template = WrittenTestTemplate.objects.create(
            name="Pending Template",
            pass_percentage=70,
            created_by=self.student,
        )
        template.questions.add(question, through_defaults={"order": 1})
        WrittenTestAssignment.objects.create(
            template=template,
            student=self.student,
            completed=False,
        )

    def test_pending_view_redirects_anonymous_users(self):
        pending_url = reverse("knowledgetest:quiz-pending")
        response = self.client.get(pending_url)
        expected_redirect = (
            f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': pending_url})}"
        )
        self.assertRedirects(response, expected_redirect, fetch_redirect_response=False)

    def test_pending_view_shows_assignments_for_logged_in_student(self):
        self.client.login(username="pending-student", password="pass")
        response = self.client.get(reverse("knowledgetest:quiz-pending"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["assignments"]), 1)


# ################################################################
# Issue #969 Tests: Delete pending test & zero-question prevention
# ################################################################


class ZeroQuestionTestPreventionTests(TestCase):
    """Tests for preventing zero-question test creation (issue #969)."""

    def setUp(self):
        self.cat = QuestionCategory.objects.create(code="ZZZ", description="Test Cat")
        # Create a couple of questions so weight-based selection and must-include Q-numbers are valid
        Question.objects.create(
            qnum=5,
            category=self.cat,
            question_text="Q5",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
        Question.objects.create(
            qnum=42,
            category=self.cat,
            question_text="Q42",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
        self.student = User.objects.create_user(
            username="student-test", password="pass"
        )
        self.student.membership_status = "Full Member"
        self.student.save()
        self.client.login(username="student-test", password="pass")

    def test_all_zero_weights_prevented(self):
        """Setting all weights to zero should prevent test creation."""
        # Get the categories that exist
        code_list = list(QuestionCategory.objects.values_list("code", flat=True))
        # Build form data with all weights at 0
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "",
        }
        for code in code_list:
            data[f"weight_{code}"] = 0

        url = reverse("knowledgetest:create")
        resp = self.client.post(url, data)
        # Should re-render the form with an error
        self.assertEqual(resp.status_code, 200)
        self.assertIn(
            "No questions selected",
            str(resp.content),
        )

    def test_must_include_only_allows_creation(self):
        """Only must-include question numbers should allow creation."""
        code_list = list(QuestionCategory.objects.values_list("code", flat=True))
        # Add a valid Q-number via must_include
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "5, 42",
        }
        for code in code_list:
            data[f"weight_{code}"] = 0

        url = reverse("knowledgetest:create")
        resp = self.client.post(url, data)
        # Should redirect (success) because must-include provides questions
        self.assertEqual(resp.status_code, 302)
        # Verify template was created with the must-include questions
        tmpl = WrittenTestTemplate.objects.filter(created_by=self.student).last()
        self.assertIsNotNone(tmpl)

    def test_non_zero_weight_allows_creation(self):
        """At least one non-zero weight should allow creation."""
        code_list = list(QuestionCategory.objects.values_list("code", flat=True))
        # Set at least one weight > 0
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "",
        }
        for code in code_list:
            data[f"weight_{code}"] = 0
        # Pick the first category and give it weight > 0
        if code_list:
            data[f"weight_{code_list[0]}"] = 1

        url = reverse("knowledgetest:create")
        resp = self.client.post(url, data)
        # Should redirect (success)
        self.assertEqual(resp.status_code, 302)

    def test_must_include_nonexistent_ids_prevented(self):
        """Must-include with only non-existent question IDs must be rejected."""
        code_list = list(QuestionCategory.objects.values_list("code", flat=True))
        # Use invalid Q-numbers that don't match any existing question
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "999",
        }
        for code in code_list:
            data[f"weight_{code}"] = 0

        url = reverse("knowledgetest:create")
        resp = self.client.post(url, data)
        # Should re-render the form with an error (no real questions to include)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(
            "No questions selected",
            str(resp.content),
        )

    def test_must_include_partial_invalid_ids_still_works(self):
        """Must-include with some valid and some invalid IDs must still work."""
        code_list = list(QuestionCategory.objects.values_list("code", flat=True))
        # Mix valid (5) with invalid (999) Q-numbers
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "5, 999",
        }
        for code in code_list:
            data[f"weight_{code}"] = 0

        url = reverse("knowledgetest:create")
        resp = self.client.post(url, data)
        # Should redirect (success) because at least one valid question exists
        self.assertEqual(resp.status_code, 302)


class WrittenTestAssignmentDeleteTests(TestCase):
    """Tests for deleting pending test assignments (issue #969)."""

    def setUp(self):
        self.instructor_user = User.objects.create_user(
            username="instr-test", password="pass"
        )
        self.instructor_user.membership_status = "Full Member"
        self.instructor_user.save()

        self.staff_user = User.objects.create_user(
            username="staff-test",
            password="pass",
            is_staff=True,
            membership_status="Full Member",
        )
        self.staff_user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="knowledgetest",
                codename="delete_any_pending_written_test_assignment",
            )
        )
        self.student = User.objects.create_user(
            username="student-delete", password="pass"
        )
        self.student.membership_status = "Full Member"
        self.student.save()

        # Create a test template and assignment
        self.tmpl = WrittenTestTemplate.objects.create(
            name="Test to Delete",
            pass_percentage=Decimal("100"),
            created_by=self.instructor_user,
        )
        self.assignment = WrittenTestAssignment.objects.create(
            template=self.tmpl,
            student=self.student,
            instructor=self.instructor_user,
        )
        self.delete_url = reverse(
            "knowledgetest:assignment-delete", args=[self.assignment.pk]
        )

    def test_instructor_can_delete_own_assignment(self):
        """The assigning instructor should be able to delete their pending assignment."""
        self.client.login(username="instr-test", password="pass")

        # First GET the confirmation page
        resp = self.client.get(self.delete_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Confirm Deletion")

        # POST to confirm deletion
        resp = self.client.post(self.delete_url)
        self.assertEqual(resp.status_code, 302)

        # Assignment should be gone
        self.assertFalse(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )
        # Template should also be gone (no remaining assignments)
        self.assertFalse(WrittenTestTemplate.objects.filter(pk=self.tmpl.pk).exists())

    def test_staff_can_delete_any_assignment(self):
        """Staff users should be able to delete any pending assignment."""
        self.client.login(username="staff-test", password="pass")

        resp = self.client.post(self.delete_url)
        self.assertEqual(resp.status_code, 302)

        # Assignment and template should be deleted
        self.assertFalse(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )
        self.assertFalse(WrittenTestTemplate.objects.filter(pk=self.tmpl.pk).exists())

    def test_non_instructor_cannot_delete(self):
        """A non-instructor, non-staff user should get 403."""
        other_user = User.objects.create_user(username="other-test", password="pass")
        # Ensure the user has an active membership so we can test _check_permission specifically
        other_user.membership_status = "Full Member"
        other_user.save()

        self.client.login(username="other-test", password="pass")
        resp = self.client.post(self.delete_url)
        self.assertEqual(resp.status_code, 403)

        # Assignment should still exist
        self.assertTrue(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )

    def test_attempt_prevents_deletion(self):
        """Assignments with attempts cannot be deleted."""
        # Create an attempt tied to the template
        attempt = WrittenTestAttempt.objects.create(
            template=self.tmpl, student=self.student
        )
        self.assignment.attempt = attempt
        self.assignment.save(update_fields=["attempt"])

        self.client.login(username="instr-test", password="pass")

        resp = self.client.post(self.delete_url)
        # Should redirect back to pending (not delete)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/pending/", resp.url)

        # Assignment should still exist (cannot delete with active attempt)
        self.assertTrue(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )
        # Template should also still exist
        self.assertTrue(WrittenTestTemplate.objects.filter(pk=self.tmpl.pk).exists())

    def test_delete_redirects_to_pending(self):
        """Successful deletion redirects to the Pending Tests page."""
        self.client.login(username="instr-test", password="pass")

        resp = self.client.post(self.delete_url)
        self.assertRedirects(
            resp, reverse("knowledgetest:quiz-pending"), fetch_redirect_response=False
        )

    def test_student_can_delete_own_pending_assignment(self):
        """The student who is assigned should be able to delete their own pending (unattempted) assignment."""
        # Reset the assignment's attempt so it's still pending
        self.assignment.attempt = None
        self.assignment.save(update_fields=["attempt"])

        self.client.login(username="student-delete", password="pass")

        resp = self.client.post(self.delete_url)
        self.assertEqual(resp.status_code, 302)

        # Assignment and template should be deleted
        self.assertFalse(
            WrittenTestAssignment.objects.filter(pk=self.assignment.pk).exists()
        )
