"""Tests for the instructor question bank UI (issue #1193, PR 2/3).

Covers the permission matrix for ``can_manage_question_bank``, the
bank list/create/edit/retire endpoints, concurrency-safe qnum allocation
and stale-edit detection, HTML sanitization, retirement-aware test
generation, and audit-field stamping.
"""

from unittest import mock
from urllib.parse import urlencode

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.shortcuts import resolve_url
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

# Aliased so pytest does not try to collect the imported form class
# (its name starts with "Test").
from knowledgetest.forms import QuestionForm
from knowledgetest.forms import TestBuilderForm as BuilderForm
from knowledgetest.models import (
    Question,
    QuestionCategory,
    QuestionIdSequence,
    WrittenTestAttempt,
    WrittenTestTemplate,
)
from knowledgetest.permissions import (
    has_question_bank_management_access,
    has_written_test_admin_access,
)
from members.models import Member
from siteconfig.models import MembershipStatus

BANK_URL = reverse("knowledgetest:question-bank")
CREATE_URL = reverse("knowledgetest:question-create")


def _question_perm(codename):
    return Permission.objects.get(
        content_type=ContentType.objects.get(
            app_label="knowledgetest", model="question"
        ),
        codename=codename,
    )


def _preset_perm():
    return Permission.objects.get(
        content_type=ContentType.objects.get(
            app_label="knowledgetest", model="testpreset"
        ),
        codename="can_manage_test_presets",
    )


def _make_question(qnum, category, *, retired=False, text=None):
    return Question.objects.create(
        qnum=qnum,
        category=category,
        question_text=text or f"Question {qnum}?",
        option_a="A",
        option_b="B",
        option_c="C",
        option_d="D",
        correct_answer="A",
        is_retired=retired,
    )


def _valid_question_data(category, **overrides):
    data = {
        "category": str(category.pk),
        "question_text": "Brand new bank question?",
        "option_a": "Alpha",
        "option_b": "Beta",
        "option_c": "Gamma",
        "option_d": "Delta",
        "correct_answer": "A",
        "explanation": "",
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
class QuestionBankAccessHelperTests(TestCase):
    """Unit tests for has_question_bank_management_access (plan item 3)."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )

    def _member(self, username, **kwargs):
        return Member.objects.create_user(
            username=username,
            password="testpass123",
            membership_status="Full Member",
            **kwargs,
        )

    def test_capability_without_is_staff_grants_access(self):
        member = self._member("bank-cap-no-staff")
        member.user_permissions.add(_question_perm("can_manage_question_bank"))
        member = Member.objects.get(pk=member.pk)
        assert member.is_staff is False
        assert has_question_bank_management_access(member)

    def test_superuser_grants_access(self):
        member = self._member("bank-super", is_superuser=True)
        assert has_question_bank_management_access(member)

    def test_webmaster_compat_grants_access(self):
        member = self._member("bank-webmaster")
        member.webmaster = True
        assert has_question_bank_management_access(member)

    def test_is_staff_without_capability_denied(self):
        member = self._member("bank-staff-only", is_staff=True)
        assert not has_question_bank_management_access(member)

    def test_ordinary_member_denied(self):
        member = self._member("bank-plain")
        assert not has_question_bank_management_access(member)

    def test_cfi_role_preview_denied(self):
        # The CFI preview group confers written-test *admin* access but is
        # deliberately excluded from question-bank management (read-only).
        member = self._member("bank-cfi-preview")
        member._role_preview_group_name = "Chief Flight Instructor"
        assert has_written_test_admin_access(member)
        assert not has_question_bank_management_access(member)

    def test_cfi_real_group_denied(self):
        member = self._member("bank-cfi-group")
        group, _created = Group.objects.get_or_create(name="Chief Flight Instructor")
        member.groups.add(group)
        assert not has_question_bank_management_access(member)

    def test_disabled_account_denied(self):
        member = self._member("bank-disabled", is_active=False)
        member.user_permissions.add(_question_perm("can_manage_question_bank"))
        member = Member.objects.get(pk=member.pk)
        assert not has_question_bank_management_access(member)

    def test_inactive_membership_denied(self):
        member = self._member("bank-inactive-member")
        member.membership_status = "Not an active status"
        member.save(update_fields=["membership_status"])
        member.user_permissions.add(_question_perm("can_manage_question_bank"))
        member = Member.objects.get(pk=member.pk)
        assert not has_question_bank_management_access(member)

    def test_anonymous_denied(self):
        assert not has_question_bank_management_access(AnonymousUser())


@pytest.mark.django_db
class QuestionBankCrossGrantIsolationTests(TestCase):
    """Question-bank grants confer no preset access and vice versa."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )

    def test_bank_capability_does_not_confer_preset_access(self):
        member = Member.objects.create_user(
            username="bank-only-cross",
            password="testpass123",
            membership_status="Full Member",
        )
        member.user_permissions.add(_question_perm("can_manage_question_bank"))
        member = Member.objects.get(pk=member.pk)
        assert has_question_bank_management_access(member)
        assert not has_written_test_admin_access(member)

    def test_preset_capability_does_not_confer_bank_access(self):
        member = Member.objects.create_user(
            username="preset-only-cross",
            password="testpass123",
            membership_status="Full Member",
        )
        member.user_permissions.add(_preset_perm())
        member = Member.objects.get(pk=member.pk)
        assert has_written_test_admin_access(member)
        assert not has_question_bank_management_access(member)


@pytest.mark.django_db
class QuestionBankViewAccessTests(TestCase):
    """Every new endpoint enforces the capability, direct URL and POST alike."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="QBK", description="Question bank"
        )
        cls.question = _make_question(5001, cls.category)
        cls.question.last_updated = timezone.now()
        cls.question.save(update_fields=["last_updated"])
        cls.manager = Member.objects.create_user(
            username="qb-manager",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.manager.user_permissions.add(_question_perm("can_manage_question_bank"))
        cls.manager = Member.objects.get(pk=cls.manager.pk)
        cls.plain_member = Member.objects.create_user(
            username="qb-plain",
            password="testpass123",
            membership_status="Student Member",
        )
        cls.staff_only = Member.objects.create_user(
            username="qb-staff",
            password="testpass123",
            membership_status="Full Member",
            is_staff=True,
        )

    def test_capability_holder_gets_full_access_without_is_staff(self):
        self.client.force_login(self.manager)
        assert self.manager.is_staff is False

        assert self.client.get(BANK_URL).status_code == 200
        assert self.client.get(CREATE_URL).status_code == 200
        edit_url = reverse("knowledgetest:question-edit", args=[5001])
        assert self.client.get(edit_url).status_code == 200

        created = self.client.post(CREATE_URL, _valid_question_data(self.category))
        assert created.status_code == 200
        assert created.json()["success"] is True

        edited = self.client.post(
            edit_url,
            {
                **_valid_question_data(self.category, question_text="Edited via test"),
                "original_last_updated": self.question.last_updated.isoformat(),
            },
        )
        assert edited.status_code == 200
        assert edited.json()["success"] is True

        retire_url = reverse("knowledgetest:question-retire", args=[5001])
        retired = self.client.post(retire_url, {"target_state": "retired"})
        assert retired.status_code == 302
        self.question.refresh_from_db()
        assert self.question.is_retired is True

    def test_ordinary_member_gets_403_on_all_endpoints(self):
        self.client.force_login(self.plain_member)
        edit_url = reverse("knowledgetest:question-edit", args=[5001])
        retire_url = reverse("knowledgetest:question-retire", args=[5001])
        assert self.client.get(BANK_URL).status_code == 403
        assert self.client.get(CREATE_URL).status_code == 403
        assert self.client.get(edit_url).status_code == 403
        # Forged POSTs are rejected too, and nothing changes.
        assert (
            self.client.post(
                CREATE_URL, _valid_question_data(self.category)
            ).status_code
            == 403
        )
        assert (
            self.client.post(
                edit_url, _valid_question_data(self.category, question_text="Forged")
            ).status_code
            == 403
        )
        assert self.client.post(retire_url).status_code == 403

        self.question.refresh_from_db()
        assert self.question.is_retired is False
        assert self.question.question_text == "Question 5001?"
        assert not Question.objects.filter(question_text="Forged").exists()

    def test_is_staff_without_capability_gets_403(self):
        self.client.force_login(self.staff_only)
        assert self.client.get(BANK_URL).status_code == 403
        assert self.client.get(CREATE_URL).status_code == 403

    def test_cfi_preview_group_gets_403(self):
        previewer = Member.objects.create_user(
            username="qb-cfi",
            password="testpass123",
            membership_status="Full Member",
        )
        group, _created = Group.objects.get_or_create(name="Chief Flight Instructor")
        previewer.groups.add(group)
        self.client.force_login(previewer)
        assert self.client.get(BANK_URL).status_code == 403
        assert (
            self.client.post(
                reverse("knowledgetest:question-retire", args=[5001])
            ).status_code
            == 403
        )

    def test_anonymous_redirects_to_login(self):
        response = self.client.get(BANK_URL)
        assert response.status_code == 302
        expected = f"{resolve_url(settings.LOGIN_URL)}?next={BANK_URL}"
        assert response.url == expected


@pytest.mark.django_db
class QuestionCreateViewTests(TestCase):
    """Create endpoint: allocation, stamping, validation, sanitization."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="QCC", description="Create tests"
        )
        cls.manager = Member.objects.create_user(
            username="qcc-manager",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.manager.user_permissions.add(_question_perm("can_manage_question_bank"))
        cls.manager = Member.objects.get(pk=cls.manager.pk)

    def test_create_allocates_next_qnum_and_stamps_audit_fields(self):
        _make_question(6001, self.category)
        _make_question(6005, self.category)
        self.client.force_login(self.manager)

        response = self.client.post(CREATE_URL, _valid_question_data(self.category))
        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["qnum"] == 6006

        question = Question.objects.get(qnum=6006)
        assert question.updated_by == self.manager
        assert question.last_updated is not None
        assert question.is_retired is False

    def test_create_with_invalid_data_returns_400_json_errors(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL, _valid_question_data(self.category, question_text="")
        )
        assert response.status_code == 400
        errors = response.json()["errors"]
        assert "question_text" in errors

    def test_create_requires_selected_option_populated(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL,
            _valid_question_data(self.category, correct_answer="C", option_c=""),
        )
        assert response.status_code == 400

    def test_create_accepts_question_with_two_options(self):
        # Only option_a is required: unused slots b/c/d are optional
        # (regression: the model's blank=False made the generated form
        # require all four options).
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL,
            _valid_question_data(self.category, option_b="", option_c="", option_d=""),
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        question = Question.objects.get(qnum=response.json()["qnum"])
        assert question.option_a == "Alpha"
        assert question.option_b == ""

    def test_create_rejects_nbsp_only_correct_option(self):
        # Regression: strip_tags leaves "&nbsp;" as literal truthy text, so a
        # non-breaking-space-only option (typical of pasted Word/TinyMCE
        # content) passed validation — but the quiz renderer filters such
        # options out, making the question unanswerable.
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL,
            _valid_question_data(
                self.category, correct_answer="B", option_b="<p>&nbsp;</p>"
            ),
        )
        assert response.status_code == 400
        assert "correct_answer" in response.json()["errors"]
        assert not Question.objects.filter(option_b__contains="&nbsp;").exists()

    def test_create_rejects_nbsp_only_question_text(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL,
            _valid_question_data(self.category, question_text="<p>&nbsp;</p>"),
        )
        assert response.status_code == 400
        assert "question_text" in response.json()["errors"]

    def test_create_sanitizes_member_html(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            CREATE_URL,
            _valid_question_data(
                self.category,
                question_text="<script>alert('xss')</script>Real question?",
                option_a="<img src=x onerror=alert(1)>Alpha",
            ),
        )
        assert response.status_code == 200
        question = Question.objects.get(qnum=response.json()["qnum"])
        assert "<script" not in question.question_text.lower()
        assert "Real question?" in question.question_text
        assert "onerror" not in question.option_a.lower()


@pytest.mark.django_db(transaction=True)
class QnumAllocationTests(TestCase):
    """Insert-only qnum allocation with bounded IntegrityError retries."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="QAL", description="Allocation"
        )
        cls.manager = Member.objects.create_user(
            username="qal-manager",
            password="testpass123",
            membership_status="Full Member",
        )

    def test_qnum_not_reused_after_deletion(self):
        # Deleting the highest-numbered question must not free its qnum for
        # reuse: a persistent monotonic counter allocates the next number.
        # (Regression: MAX(qnum)+1 reused the deleted qnum, which could rebind
        # historical answers to the unrelated new question.)
        #
        # The questions are allocated through the real path (which bumps the
        # counter) rather than created directly, so the deleted qnum is
        # recorded in the counter the way production questions are.
        from knowledgetest.views import QuestionCreateView

        def _allocate():
            form = QuestionForm(data=_valid_question_data(self.category))
            assert form.is_valid(), form.errors
            return QuestionCreateView._save_with_allocated_qnum(form, self.manager)

        first = _allocate()
        second = _allocate()
        assert second.qnum == first.qnum + 1

        Question.objects.filter(qnum=second.qnum).delete()

        third = _allocate()
        assert third.qnum == second.qnum + 1
        assert not Question.objects.filter(qnum=second.qnum).exists()

    def test_orm_insert_path_keeps_counter_in_step(self):
        # A question created through the ORM save path (e.g. Django admin)
        # must also record its qnum in the counter, so deleting it does not
        # free the identifier for re-allocation.
        from knowledgetest.views import QuestionCreateView

        _make_question(7001, self.category)
        Question.objects.filter(qnum=7001).delete()

        form = QuestionForm(data=_valid_question_data(self.category))
        assert form.is_valid(), form.errors
        question = QuestionCreateView._save_with_allocated_qnum(form, self.manager)
        assert question.qnum == 7002

    def test_save_path_advances_but_never_regresses_counter(self):
        # Question.save() syncs the counter with a conditional UPDATE
        # (``last_allocated_qnum__lt`` guard), so saving a lower qnum after a
        # higher one cannot move the counter backwards.
        _make_question(7010, self.category)
        assert QuestionIdSequence.objects.get(id=1).last_allocated_qnum == 7010

        _make_question(7005, self.category)
        assert QuestionIdSequence.objects.get(id=1).last_allocated_qnum == 7010

    def test_primary_key_change_still_advances_counter(self):
        # Editing an existing question's qnum in Django admin makes Django
        # try an UPDATE that affects no rows and fall back to an INSERT
        # under the new pk while ``_state.adding`` stays False.  The counter
        # sync must not be gated on inserts, or the new qnum would go
        # unrecorded and be re-allocated after the renamed question is
        # deleted (rebinding snapshot-only answer references to it).
        from knowledgetest.views import QuestionCreateView

        _make_question(7020, self.category)
        question = Question.objects.get(qnum=7020)
        question.qnum = 7021  # simulate the admin pk change
        question.save()

        assert Question.objects.filter(qnum=7021).exists()
        assert QuestionIdSequence.objects.get(id=1).last_allocated_qnum == 7021

        # Deleting the renamed question must not free 7021 for reuse.
        Question.objects.filter(qnum=7021).delete()
        form = QuestionForm(data=_valid_question_data(self.category))
        assert form.is_valid(), form.errors
        allocated = QuestionCreateView._save_with_allocated_qnum(form, self.manager)
        assert allocated.qnum == 7022
        assert not Question.objects.filter(qnum=7021).exists()

    def test_retry_after_integrity_error_allocates_distinct_qnum(self):
        # Simulate a concurrent creator that took qnum 12 between our first
        # aggregate read and our insert: the first allocation returns a stale
        # max (11), colliding with the concurrently-inserted qnum 12; the
        # retry must re-read and take 13.
        #
        # Question.save() now keeps the counter in step on every insert, so
        # a stale aggregate read only matters when the counter itself lags
        # the live max (e.g. rows inserted bypassing save()).  Rewind the
        # counter to recreate that situation.
        for qnum in range(11, 13):
            _make_question(qnum, self.category)
        QuestionIdSequence.objects.filter(id=1).update(last_allocated_qnum=10)

        from knowledgetest.views import QuestionCreateView

        original_aggregate = Question.objects.aggregate
        state = {"calls": 0}

        def flaky_aggregate(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                return {"m": 11}  # stale: qnum 12 already exists
            return original_aggregate(*args, **kwargs)

        form = QuestionForm(data=_valid_question_data(self.category))
        assert form.is_valid(), form.errors

        with mock.patch.object(
            Question.objects, "aggregate", side_effect=flaky_aggregate
        ):
            question = QuestionCreateView._save_with_allocated_qnum(form, self.manager)

        assert state["calls"] == 2
        assert question.qnum == 13
        assert Question.objects.filter(qnum=13).exists()
        assert Question.objects.filter(qnum=12).count() == 1

    def test_deleting_highest_question_does_not_free_its_qnum(self):
        # The high-water mark must survive deletion: if the highest
        # allocated question is deleted, the next creation must NOT reuse
        # its number (historical snapshots reference qnums).
        from knowledgetest.views import QuestionCreateView

        form = QuestionForm(data=_valid_question_data(self.category))
        assert form.is_valid(), form.errors

        first = QuestionCreateView._save_with_allocated_qnum(form, self.manager)
        first_qnum = first.qnum
        Question.objects.filter(qnum=first_qnum).delete()
        # Fresh form: BaseModelForm.save(commit=False) returns the same
        # cached instance on subsequent calls.
        second_form = QuestionForm(data=_valid_question_data(self.category))
        assert second_form.is_valid(), second_form.errors
        second = QuestionCreateView._save_with_allocated_qnum(second_form, self.manager)

        assert second.qnum > first_qnum
        assert not Question.objects.filter(qnum=first_qnum).exists()
        assert Question.objects.filter(qnum=second.qnum).exists()

    def _snapshot_attempt_for(self, questions, username="qal-snapshot-student"):
        """Template + completed attempt whose snapshot references questions.

        Returns the attempt; the snapshot keeps the qnums alive after the
        question rows are deleted.
        """
        template = WrittenTestTemplate.objects.create(
            name=f"Snapshot attempt {username}", created_by=self.manager
        )
        for order, question in enumerate(questions, start=1):
            template.questions.add(question, through_defaults={"order": order})
        student = Member.objects.create_user(
            username=username,
            password="testpass123",
            membership_status="Full Member",
        )
        from knowledgetest.views import build_question_snapshot

        return WrittenTestAttempt.objects.create(
            template=template,
            student=student,
            status=WrittenTestAttempt.STATUS_COMPLETED,
            question_snapshot=build_question_snapshot(template),
        )

    def _allocate(self):
        from knowledgetest.views import QuestionCreateView

        form = QuestionForm(data=_valid_question_data(self.category))
        assert form.is_valid(), form.errors
        return QuestionCreateView._save_with_allocated_qnum(form, self.manager)

    def test_qnum_retained_only_in_snapshot_is_not_reused(self):
        # Review scenario: a question inserted outside the allocator
        # (direct row, e.g. fixture/legacy), referenced by a retained
        # attempt snapshot, then deleted before the first UI creation.
        # Question.save() folds its qnum into QuestionIdSequence on
        # insert, so deleting the row does not free the number.
        deleted_qnum = 650
        question = _make_question(deleted_qnum, self.category)
        self._snapshot_attempt_for([question])
        question.delete()  # through-row cascades; the snapshot survives
        assert not Question.objects.filter(qnum=deleted_qnum).exists()

        created = self._allocate()

        assert created.qnum > deleted_qnum
        assert Question.objects.filter(qnum=created.qnum).exists()

    def test_legacy_import_advances_sequence_and_blocks_reuse(self):
        # The legacy import is the supported non-UI insert path: it must
        # advance the high-water mark, and an imported question deleted
        # before the first UI creation must not have its number reused.
        from django.core.management import call_command

        category_rows = [("QAL", "Allocation")]
        question_rows = [
            (
                900,  # qnum
                "QAL",  # code
                "Imported legacy question?",
                "A",
                "B",
                "C",
                "D",
                "A",  # answer
                "Because.",  # explanation
                None,  # lastupdated
                None,  # updatedby
            )
        ]
        with mock.patch(
            "knowledgetest.management.commands.import_legacy_tests.psycopg2.connect"
        ) as fake_connect:
            cursor = (
                fake_connect.return_value.cursor.return_value.__enter__.return_value
            )
            cursor.fetchall.side_effect = [category_rows, question_rows]
            call_command("import_legacy_tests")

        assert Question.objects.filter(qnum=900).exists()
        assert QuestionIdSequence.objects.get(id=1).last_allocated_qnum >= 900

        Question.objects.filter(qnum=900).delete()
        created = self._allocate()
        assert created.qnum > 900

    def test_legacy_import_locks_sequence_before_touching_questions(self):
        # Deadlock avoidance: the import and the UI allocator must take
        # locks in the same order (sequence -> question).  Record the
        # order of DB operations and assert the sequence row lock is
        # acquired before the first question upsert.
        from django.core.management import call_command

        category_rows = [("QAL", "Allocation")]
        question_rows = [
            (
                901,  # qnum
                "QAL",  # code
                "Imported legacy question?",
                "A",
                "B",
                "C",
                "D",
                "A",  # answer
                "Because.",  # explanation
                None,  # lastupdated
                None,  # updatedby
            )
        ]

        events = []
        real_lock = QuestionIdSequence.objects.select_for_update
        real_question_get_or_create = Question.objects.get_or_create

        def spy_lock(*args, **kwargs):
            events.append("seq_lock")
            return real_lock(*args, **kwargs)

        def spy_question_get_or_create(*args, **kwargs):
            events.append("question_upsert")
            return real_question_get_or_create(*args, **kwargs)

        with mock.patch(
            "knowledgetest.management.commands.import_legacy_tests.psycopg2.connect"
        ) as fake_connect, mock.patch.object(
            QuestionIdSequence.objects, "select_for_update", side_effect=spy_lock
        ), mock.patch.object(
            Question.objects, "get_or_create", side_effect=spy_question_get_or_create
        ):
            cursor = (
                fake_connect.return_value.cursor.return_value.__enter__.return_value
            )
            cursor.fetchall.side_effect = [category_rows, question_rows]
            call_command("import_legacy_tests")

        assert "seq_lock" in events
        assert events.index("seq_lock") < events.index("question_upsert")


@pytest.mark.django_db
class QuestionEditViewTests(TestCase):
    """Edit endpoint: stale-edit detection and audit stamping."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="QED", description="Edit tests"
        )
        cls.question = _make_question(7001, cls.category)
        cls.manager = Member.objects.create_user(
            username="qed-manager",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.manager.user_permissions.add(_question_perm("can_manage_question_bank"))
        cls.manager = Member.objects.get(pk=cls.manager.pk)

    def _edit_url(self):
        return reverse("knowledgetest:question-edit", args=[7001])

    def _stamp_revision(self):
        self.question.last_updated = timezone.now()
        self.question.save(update_fields=["last_updated"])
        return self.question.last_updated.isoformat()

    def test_get_fragment_carries_revision_token(self):
        token = self._stamp_revision()
        self.client.force_login(self.manager)
        response = self.client.get(self._edit_url())
        assert response.status_code == 200
        content = response.content.decode()
        assert 'name="original_last_updated"' in content
        assert token in content

    def test_fragment_loads_tinymce_wrapper_after_core(self):
        """Regression: modal editors must get the project TinyMCE wrapper
        (insertpdf button, PDF-embed sandboxing, YouTube fix), loaded after
        the TinyMCE core so it can wrap ``tinymce.init`` beforehand."""
        self.client.force_login(self.manager)
        response = self.client.get(self._edit_url())
        assert response.status_code == 200
        content = response.content.decode()
        assert "js/tinymce-youtube-fix.js" in content
        # form.media renders the TinyMCE core before the wrapper: the modal
        # loader (question-editor-modal.js) loads fragment scripts in
        # document order, so the wrapper must appear after the core.
        assert content.index("js/tinymce-youtube-fix.js") > content.index("tinymce")

    def test_fresh_token_save_succeeds_and_stamps_audit_fields(self):
        token = self._stamp_revision()
        self.client.force_login(self.manager)
        response = self.client.post(
            self._edit_url(),
            {
                **_valid_question_data(self.category, question_text="Fresh edit"),
                "original_last_updated": token,
            },
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        self.question.refresh_from_db()
        assert self.question.question_text == "Fresh edit"
        assert self.question.updated_by == self.manager
        assert self.question.last_updated is not None

    def test_concurrent_saves_exactly_one_wins(self):
        self.client.force_login(self.manager)
        self.question.last_updated = timezone.now()
        self.question.save(update_fields=["last_updated"])
        stale_token = self.question.last_updated.isoformat()

        # First saver wins.
        winner = self.client.post(
            self._edit_url(),
            {
                **_valid_question_data(self.category, question_text="Winner edit"),
                "original_last_updated": stale_token,
            },
        )
        assert winner.status_code == 200
        assert winner.json()["success"] is True

        # Second saver, still holding the pre-edit revision, is rejected 409.
        loser = self.client.post(
            self._edit_url(),
            {
                **_valid_question_data(self.category, question_text="Loser edit"),
                "original_last_updated": stale_token,
            },
        )
        assert loser.status_code == 409
        errors = loser.json()["errors"]
        assert errors["__all__"][0]["code"] == "stale-edit"

        self.question.refresh_from_db()
        assert self.question.question_text == "Winner edit"
        assert self.question.updated_by == self.manager


@pytest.mark.django_db
class QuestionRetireToggleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="QRT", description="Retire tests"
        )
        cls.question = _make_question(8001, cls.category)
        cls.manager = Member.objects.create_user(
            username="qrt-manager",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.manager.user_permissions.add(_question_perm("can_manage_question_bank"))
        cls.manager = Member.objects.get(pk=cls.manager.pk)

    def _retire_url(self):
        return reverse("knowledgetest:question-retire", args=[8001])

    def test_post_sets_explicit_target_state(self):
        self.client.force_login(self.manager)

        response = self.client.post(
            self._retire_url(),
            {"target_state": "retired"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        assert response.status_code == 200
        assert response.json()["is_retired"] is True
        self.question.refresh_from_db()
        assert self.question.is_retired is True
        assert self.question.updated_by == self.manager

        response = self.client.post(
            self._retire_url(),
            {"target_state": "active"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        assert response.json()["is_retired"] is False
        self.question.refresh_from_db()
        assert self.question.is_retired is False

    def test_repeat_target_state_is_idempotent(self):
        # Applying the same target twice is a no-op, not an inversion: a
        # stale page (or a double-clicked button) cannot flip the state.
        self.client.force_login(self.manager)
        for _ in range(2):
            response = self.client.post(
                self._retire_url(),
                {"target_state": "retired"},
                headers={"x-requested-with": "XMLHttpRequest"},
            )
            assert response.status_code == 200
            assert response.json()["is_retired"] is True
        self.question.refresh_from_db()
        assert self.question.is_retired is True

    def test_missing_or_invalid_target_state_is_rejected(self):
        self.client.force_login(self.manager)
        for payload in ({}, {"target_state": "toggle"}, {"target_state": ""}):
            response = self.client.post(
                self._retire_url(),
                payload,
                headers={"x-requested-with": "XMLHttpRequest"},
            )
            assert response.status_code == 400
        self.question.refresh_from_db()
        assert self.question.is_retired is False

    def test_plain_post_redirects_to_bank_with_message(self):
        self.client.force_login(self.manager)
        response = self.client.post(
            self._retire_url(), {"target_state": "retired"}, follow=True
        )
        assert response.status_code == 200
        assert response.redirect_chain[0][0] == BANK_URL

    def test_get_is_not_allowed(self):
        self.client.force_login(self.manager)
        assert self.client.get(self._retire_url()).status_code == 405


@pytest.mark.django_db
class QuestionBankListFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.cat_a = QuestionCategory.objects.create(code="LFA", description="Cat A")
        cls.cat_b = QuestionCategory.objects.create(code="LFB", description="Cat B")
        cls.active_a = _make_question(9001, cls.cat_a, text="Wind shear basics?")
        cls.active_b = _make_question(9002, cls.cat_b, text="Thermal dynamics?")
        cls.retired_a = _make_question(
            9003, cls.cat_a, retired=True, text="Old wind Q?"
        )
        cls.manager = Member.objects.create_user(
            username="lf-manager",
            password="testpass123",
            membership_status="Full Member",
        )
        cls.manager.user_permissions.add(_question_perm("can_manage_question_bank"))
        cls.manager = Member.objects.get(pk=cls.manager.pk)

    def test_default_view_hides_retired(self):
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL)
        assert response.status_code == 200
        qnums = {q.qnum for q in response.context["questions"]}
        assert qnums == {9001, 9002}

    def test_status_filters(self):
        self.client.force_login(self.manager)
        retired_only = self.client.get(BANK_URL, {"status": "retired"})
        assert {q.qnum for q in retired_only.context["questions"]} == {9003}
        everything = self.client.get(BANK_URL, {"status": "all"})
        assert {q.qnum for q in everything.context["questions"]} == {9001, 9002, 9003}

    def test_category_filter(self):
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL, {"category": "LFA", "status": "all"})
        assert {q.qnum for q in response.context["questions"]} == {9001, 9003}

    def test_numeric_search_highlights_matching_row(self):
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL, {"q": "9001", "status": "all"})
        assert {q.qnum for q in response.context["questions"]} == {9001}
        assert response.context["highlight_qnum"] == 9001

    def test_text_search_matches_question_text(self):
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL, {"q": "thermal"})
        assert {q.qnum for q in response.context["questions"]} == {9002}
        assert response.context["highlight_qnum"] is None

    def test_category_labels_show_code_and_description(self):
        # QuestionCategory has no `name` field; the table and filter must
        # render code + description instead of a silently-blank attribute.
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL)
        self.assertContains(response, "LFA (Cat A)")
        self.assertContains(response, "LFB (Cat B)")

    def test_unparseable_digit_search_does_not_crash(self):
        # "²".isdigit() is True but int("²") raises ValueError; likewise
        # digit strings beyond Python's int conversion limit.  The view
        # must fall back to a text search instead of raising a 500.
        self.client.force_login(self.manager)
        for q in ("²", "9" * 5000):
            response = self.client.get(BANK_URL, {"q": q})
            assert response.status_code == 200
            assert response.context["highlight_qnum"] is None

    def test_retired_question_deep_link_with_status_all(self):
        # Notification deep links carry status=all so a retired question's
        # row is visible and highlighted (issue #1193).
        self.client.force_login(self.manager)
        response = self.client.get(BANK_URL, {"q": "9003", "status": "all"})
        assert {q.qnum for q in response.context["questions"]} == {9003}
        assert response.context["highlight_qnum"] == 9003


@pytest.mark.django_db
class TestBuilderFormRetirementTests(TestCase):
    """Per-category counts exclude retired questions; presets clamp."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="TBR", description="Builder retirement"
        )
        for qnum in (9101, 9102, 9103):
            _make_question(qnum, cls.category)
        _make_question(9104, cls.category, retired=True)

    def test_available_count_and_choices_exclude_retired(self):
        form = BuilderForm(data={})
        field = form.fields["weight_TBR"]
        assert field.max_value == 3
        assert len(field.widget.choices) == 4  # 0..3

    def test_preset_above_available_is_clamped(self):
        form = BuilderForm(data={}, preset={"TBR": 5})
        assert form.fields["weight_TBR"].initial == 3

    def test_malformed_preset_weight_is_coerced_to_zero(self):
        # category_weights is unvalidated admin-editable JSON; a non-integer
        # value must not raise TypeError in the clamping min() (or render a
        # 500 on the create-test page).
        for bad in (None, "3", True):
            form = BuilderForm(data={}, preset={"TBR": bad})
            assert form.fields["weight_TBR"].initial == 0

    def test_weight_above_available_fails_validation(self):
        member = Member.objects.create_user(
            username="tbr-student",
            password="testpass123",
            membership_status="Full Member",
        )
        data = {
            "student": str(member.pk),
            "pass_percentage": "100",
            "description": "",
            "must_include": "",
            "weight_TBR": "4",
        }
        form = BuilderForm(data=data)
        assert not form.is_valid()
        assert "weight_TBR" in form.errors


@pytest.mark.django_db
class RetirementAwareGenerationTests(TestCase):
    """Retired questions never enter newly generated tests (issue #1193)."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="RAG", description="Retirement-aware generation"
        )
        cls.active_1 = _make_question(9201, cls.category)
        cls.active_2 = _make_question(9202, cls.category)
        cls.retired = _make_question(9203, cls.category, retired=True)
        cls.student = Member.objects.create_user(
            username="rag-student",
            password="testpass123",
            membership_status="Full Member",
        )

    def _post_create(self, **overrides):
        data = {
            "student": self.student.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "",
        }
        for code in QuestionCategory.objects.values_list("code", flat=True):
            data[f"weight_{code}"] = 0
        data.update(overrides)
        self.client.force_login(self.student)
        return self.client.post(reverse("knowledgetest:create"), data)

    def test_random_pool_excludes_retired_questions(self):
        response = self._post_create(weight_RAG="2")
        assert response.status_code == 302
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9201, 9202}

    def test_must_include_with_retired_qnum_still_creates(self):
        # Retired qnums take the same path as unknown ones (issue #969):
        # dropped, with the remaining valid question still usable.
        response = self._post_create(must_include="9201, 9203")
        assert response.status_code == 302
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9201}

    def test_must_include_overlong_digit_run_does_not_crash(self):
        # Digit runs past Python's int() conversion limit (and any run
        # longer than 10 digits, since qnum is int32) must be dropped
        # instead of raising ValueError -> 500.
        response = self._post_create(must_include="9" * 5000, weight_RAG="2")
        assert response.status_code == 302
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9201, 9202}

    def test_must_include_only_retired_hits_zero_question_guard(self):
        response = self._post_create(must_include="9203")
        assert response.status_code == 200
        assert "No questions selected" in response.content.decode()
        assert not WrittenTestTemplate.objects.filter(created_by=self.student).exists()


@pytest.mark.django_db
class InstructorCreateWrittenTestRetirementTests(TestCase):
    """The duplicated instructors create view excludes retired too."""

    @classmethod
    def setUpTestData(cls):
        MembershipStatus.objects.get_or_create(
            name="Full Member", defaults={"is_active": True}
        )
        cls.category = QuestionCategory.objects.create(
            code="ICW", description="Instructor create retirement"
        )
        cls.active_1 = _make_question(9301, cls.category)
        cls.active_2 = _make_question(9302, cls.category)
        cls.retired = _make_question(9303, cls.category, retired=True)
        cls.instructor = Member.objects.create_user(
            username="icw-instructor",
            password="testpass123",
            membership_status="Full Member",
            instructor=True,
        )

    def _post_create(self, **overrides):
        data = {
            "student": self.instructor.pk,
            "pass_percentage": "100",
            "description": "",
            "must_include": "",
        }
        for code in QuestionCategory.objects.values_list("code", flat=True):
            data[f"weight_{code}"] = 0
        data.update(overrides)
        self.client.force_login(self.instructor)
        return self.client.post(reverse("instructors:create-written-test"), data)

    def test_random_pool_excludes_retired_questions(self):
        response = self._post_create(weight_ICW="2")
        assert response.status_code in (200, 302)
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9301, 9302}

    def test_must_include_with_retired_qnum_is_dropped(self):
        # The instructor view adds pool questions on top of must_include, so
        # keep the pool weight at zero to isolate must-include handling.
        response = self._post_create(must_include="9301, 9303", weight_ICW="0")
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9301}

    def test_must_include_overlong_digit_run_does_not_crash(self):
        # Mirrors the knowledgetest view: over-long digit runs are dropped
        # instead of raising ValueError -> 500.
        response = self._post_create(must_include="9" * 5000, weight_ICW="2")
        tmpl = WrittenTestTemplate.objects.latest("pk")
        qnums = set(tmpl.questions.values_list("qnum", flat=True))
        assert qnums == {9301, 9302}
