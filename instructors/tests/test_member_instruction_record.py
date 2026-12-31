from datetime import timedelta
from html.parser import HTMLParser

import pytest
from django.urls import reverse
from django.utils import timezone

from instructors.models import (
    ClubQualificationType,
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    MemberQualification,
    TrainingLesson,
    TrainingPhase,
)
from members.models import Member
from siteconfig.models import MembershipStatus


class _PrintVisibilityParser(HTMLParser):
    """Record, per link href and per <h2>, whether an ancestor is print-hidden."""

    VOID_TAGS = {"br", "hr", "img", "input", "link", "meta"}

    def __init__(self):
        super().__init__()
        self._stack = []
        self.link_hidden = {}
        self.h2_hidden = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = "d-print-none" in (attrs.get("class") or "").split()
        inherited = bool(self._stack and self._stack[-1][1])
        if tag == "a" and attrs.get("href"):
            self.link_hidden[attrs["href"]] = hidden or inherited
        if tag == "h2":
            self.h2_hidden.append(hidden or inherited)
        if tag not in self.VOID_TAGS:
            self._stack.append((tag, hidden or inherited))

    def handle_endtag(self, tag):
        while self._stack:
            if self._stack.pop()[0] == tag:
                break


@pytest.mark.django_db
class TestMemberInstructionRecordDailyDedup:
    def setup_method(self):
        MembershipStatus.objects.update_or_create(
            name="Full Member", defaults={"is_active": True}
        )

        self.student = Member.objects.create_user(
            username="instruction_student",
            password="testpass123",
            first_name="Student",
            last_name="Pilot",
            membership_status="Full Member",
            is_active=True,
        )
        self.instructor = Member.objects.create_user(
            username="instruction_cfi",
            password="testpass123",
            first_name="Casey",
            last_name="Instructor",
            membership_status="Full Member",
            is_active=True,
            instructor=True,
        )
        self.instructor._sync_groups()

        phase = TrainingPhase.objects.create(number=1, name="Phase 1")
        self.lesson_a = TrainingLesson.objects.create(
            code="1.1",
            title="Intro Pattern",
            phase=phase,
        )
        self.lesson_b = TrainingLesson.objects.create(
            code="1.2",
            title="Crosswind",
            phase=phase,
        )

    def test_daily_syllabus_items_are_deduplicated_and_keep_best_score(self, client):
        report_date = timezone.localdate() - timedelta(days=2)

        report = InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=report_date,
        )
        LessonScore.objects.create(report=report, lesson=self.lesson_a, score="2")
        LessonScore.objects.create(report=report, lesson=self.lesson_b, score="3")

        ground = GroundInstruction.objects.create(
            student=self.student,
            instructor=self.instructor,
            date=report_date,
            location="Clubhouse",
        )
        # Same lesson appears again at a better score on the same day.
        GroundLessonScore.objects.create(
            session=ground, lesson=self.lesson_a, score="3"
        )
        # Duplicate lesson/score should not duplicate links in the daily summary.
        GroundLessonScore.objects.create(
            session=ground, lesson=self.lesson_b, score="3"
        )

        client.force_login(self.student)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        daily_blocks = response.context["daily_blocks"]
        assert len(daily_blocks) == 1

        score_groups = daily_blocks[0]["syllabus_score_groups"]
        groups_by_score = {group["score"]: group["lessons"] for group in score_groups}

        assert "2" not in groups_by_score
        solo_codes = [lesson["code"] for lesson in groups_by_score["3"]]
        assert sorted(solo_codes) == ["1.1", "1.2"]


@pytest.mark.django_db
class TestMemberInstructionRecordQualificationVisibility:
    def setup_method(self):
        MembershipStatus.objects.update_or_create(
            name="Full Member", defaults={"is_active": True}
        )

        self.student = Member.objects.create_user(
            username="qual_visibility_student",
            password="testpass123",
            first_name="Student",
            last_name="Pilot",
            membership_status="Full Member",
            is_active=True,
        )

    def test_hides_obsolete_qualifications(self, client):
        current = ClubQualificationType.objects.create(
            code="SAFE2026",
            name="Safety Meeting 2026",
            is_obsolete=False,
        )
        obsolete = ClubQualificationType.objects.create(
            code="SAFE2025",
            name="Safety Meeting 2025",
            is_obsolete=True,
        )

        MemberQualification.objects.create(
            member=self.student,
            qualification=current,
            is_qualified=True,
            date_awarded=timezone.localdate(),
        )
        MemberQualification.objects.create(
            member=self.student,
            qualification=obsolete,
            is_qualified=True,
            date_awarded=timezone.localdate(),
        )

        client.force_login(self.student)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        visible = response.context["visible_qualifications"]
        codes = {mq.qualification.code for mq in visible}
        assert "SAFE2026" in codes
        assert "SAFE2025" not in codes


@pytest.mark.django_db
class TestMemberInstructionRecordEmptyEssayEdit:
    def setup_method(self):
        MembershipStatus.objects.update_or_create(
            name="Full Member", defaults={"is_active": True}
        )

        self.student = Member.objects.create_user(
            username="empty_essay_student",
            password="testpass123",
            first_name="Alice",
            last_name="Student",
            membership_status="Full Member",
            is_active=True,
        )
        self.instructor = Member.objects.create_user(
            username="empty_essay_instructor",
            password="testpass123",
            first_name="Bob",
            last_name="Instructor",
            membership_status="Full Member",
            is_active=True,
            instructor=True,
        )
        self.instructor._sync_groups()
        self.other_instructor = Member.objects.create_user(
            username="other_empty_essay_instructor",
            password="testpass123",
            first_name="Charlie",
            last_name="Instructor",
            membership_status="Full Member",
            is_active=True,
            instructor=True,
        )
        self.other_instructor._sync_groups()

    def test_owner_sees_edit_link_for_empty_essay_within_7_days(self, client):
        report_date = timezone.localdate() - timedelta(days=2)
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=report_date,
            report_text="",
        )

        client.force_login(self.instructor)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        content = response.content.decode()
        edit_url = reverse(
            "instructors:fill_instruction_report",
            args=[self.student.pk, report_date.strftime("%Y-%m-%d")],
        )
        assert edit_url in content
        assert "No essay written yet." in content

    def test_owner_does_not_see_edit_link_for_empty_essay_after_7_days(self, client):
        report_date = timezone.localdate() - timedelta(days=8)
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=report_date,
            report_text="",
        )

        client.force_login(self.instructor)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        content = response.content.decode()
        edit_url = reverse(
            "instructors:fill_instruction_report",
            args=[self.student.pk, report_date.strftime("%Y-%m-%d")],
        )
        assert edit_url not in content

    def test_non_owner_does_not_see_edit_link_for_empty_essay(self, client):
        report_date = timezone.localdate() - timedelta(days=2)
        InstructionReport.objects.create(
            student=self.student,
            instructor=self.instructor,
            report_date=report_date,
            report_text="",
        )

        client.force_login(self.other_instructor)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        content = response.content.decode()
        edit_url = reverse(
            "instructors:fill_instruction_report",
            args=[self.student.pk, report_date.strftime("%Y-%m-%d")],
        )
        assert edit_url not in content

    def test_header_navigation_is_hidden_when_printing(self, client):
        """Issue #1234: header buttons are screen-only; the title still prints."""
        client.force_login(self.instructor)
        response = client.get(
            reverse("instructors:member_instruction_record", args=[self.student.pk])
        )

        assert response.status_code == 200
        content = response.content.decode()
        parser = _PrintVisibilityParser()
        parser.feed(content)

        nav_urls = [
            reverse("instructors:log_ground_instruction")
            + f"?student_id={self.student.pk}",
            reverse("instructors:member_training_grid", args=[self.student.pk]),
            reverse("instructors:member_logbook_member", args=[self.student.pk]),
        ]
        for url in nav_urls:
            assert parser.link_hidden.get(url) is True, url

        assert "Instruction Record for" in content
        assert parser.h2_hidden and parser.h2_hidden[0] is False
