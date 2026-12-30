"""Views for written tests: building, taking, results and the question bank.

Taking a test has two steps. ``WrittenTestStartView`` creates an in-progress
``WrittenTestAttempt`` holding a snapshot of the template's questions
(``build_question_snapshot``). ``WrittenTestSubmitView`` locks that attempt
and grades it against the snapshot, not the live question bank. Answers,
score, completion of a pending assignment and the ``InstructionReport`` entry
are written in one transaction; the entry is written when an assignment was
completed and the template has a creator. It is a new report, or a paragraph
added to the report that creator already has for the student that day.
Completion notifications are created after that transaction, and their
failures are logged.

``CreateWrittenTestView`` builds a template of at most 50 questions drawn
from non-retired questions. Unless the chosen student is the requesting user,
it also creates a ``WrittenTestAssignment`` and a ``Notification``, and sends
an assignment e-mail when the student has an address; notification and e-mail
failures are logged and leave the test in place. ``instructors.views`` defines
a separate view with the same class name and imports helpers from this module,
``get_presets`` among them.

Deleting a pending assignment also tries to delete its template when no
other assignment refers to it; an attempt on that template blocks both
deletions (``PROTECT``).

The question-bank views share ``QuestionBankAccessMixin``. A new question
takes its ``qnum`` from ``QuestionIdSequence`` under a row lock, an edit is
rejected with a 409 when ``last_updated`` no longer matches the token the
form was loaded with, and retiring sets ``is_retired`` instead of deleting.
Saving an edit, or changing the retired state, runs the ``post_save``
receiver in ``knowledgetest.signals``.
"""

import json
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.http import (
    Http404,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.generic import DetailView, FormView, ListView, View

from instructors.models import InstructionReport
from instructors.utils import lock_student_progress_snapshot
from knowledgetest.forms import QuestionForm, TestBuilderForm, TestSubmissionForm
from knowledgetest.models import (
    Question,
    QuestionCategory,
    QuestionIdSequence,
    TestPreset,
    WrittenTestAnswer,
    WrittenTestAssignment,
    WrittenTestAttempt,
    WrittenTestTemplate,
    WrittenTestTemplateQuestion,
)
from knowledgetest.permissions import has_question_bank_management_access
from members.authorization import (
    has_webmaster_compatibility_access,
)
from members.decorators import active_member_required
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import build_absolute_url, get_canonical_url

try:
    from notifications.models import Notification
except ImportError:
    # Notifications app may be optional in some deployments; if it's not
    # available, fall back to None and make notification-related code
    # guarded by checks for Notification is not None.
    Notification = None

logger = logging.getLogger(__name__)


# Capabilities permit explicit delegation alongside existing staff and
# Webmaster compatibility access during the transition.
START_UNASSIGNED_TEST = "knowledgetest.start_unassigned_written_test"
DELETE_ANY_ATTEMPT = "knowledgetest.delete_any_written_test_attempt"
VIEW_RECENT_TESTS = "knowledgetest.view_recent_written_tests"
DELETE_ANY_ASSIGNMENT = "knowledgetest.delete_any_pending_written_test_assignment"


def _has_written_test_capability(user, permission):
    # Retain the existing staff workflow until its removal is explicitly
    # approved; a new capability also permits delegation to non-staff users.
    return bool(
        user.is_active
        and (
            user.is_staff
            or user.has_perm(permission)
            or has_webmaster_compatibility_access(user)
        )
    )


def _get_site_config():
    from siteconfig.models import SiteConfiguration

    return SiteConfiguration.objects.first()


def _send_written_test_assignment_email(assignment):
    """Send student-facing email when a written test is assigned."""
    student_email = getattr(assignment.student, "email", None)
    if not student_email:
        return

    config = _get_site_config()
    site_url = get_canonical_url(config=config)
    pending_tests_url = build_absolute_url(
        reverse("knowledgetest:quiz-pending"), canonical=site_url
    )
    student_name = getattr(
        assignment.student, "full_display_name", str(assignment.student)
    )
    assigned_by = (
        getattr(assignment.instructor, "full_display_name", None)
        if assignment.instructor
        else "your instructor"
    )
    club_name = config.club_name if config else "Soaring Club"

    context = {
        "student_name": student_name,
        "assigned_by": assigned_by,
        "test_name": assignment.template.name,
        "test_description": assignment.template.description,
        "pending_tests_url": pending_tests_url,
        "club_name": club_name,
        "club_logo_url": get_absolute_club_logo_url(config),
        "site_url": site_url,
    }

    html_message = render_to_string(
        "written_test/emails/written_test_assigned.html", context
    )
    text_message = render_to_string(
        "written_test/emails/written_test_assigned.txt", context
    )

    send_mail(
        subject=f"[{club_name}] New Written Test Assigned: {assignment.template.name}",
        message=text_message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[student_email],
        html_message=html_message,
        fail_silently=False,
    )


def generate_test_subject_breakdown(attempt):
    """
    Generate a human-readable breakdown of test subjects for a WrittenTestAttempt.

    Built from the attempt's snapshot when present, so the permanent report
    describes the categories the student actually saw (later edits to the
    question bank or its categories cannot rewrite history) and counts every
    question in the test, including unanswered ones.  Falls back to the live
    question bank for legacy attempts that predate snapshots.

    Args:
        attempt: WrittenTestAttempt instance

    Returns:
        str: Formatted breakdown like "Soaring Technique (5), Ground Fundamentals (10)"
    """
    snapshot_questions = (attempt.question_snapshot or {}).get("questions") or []
    if snapshot_questions:
        counts = {}
        for q in snapshot_questions:
            key = (q.get("category_code"), q.get("category_description"))
            counts[key] = counts.get(key, 0) + 1
        return ", ".join(
            f"{description} ({num})" for (_, description), num in counts.items()
        )

    from django.db.models import Count

    breakdown_qs = attempt.answers.values(
        "question__category__code", "question__category__description"
    ).annotate(num=Count("pk"))

    breakdown_list = [
        f"{entry['question__category__description']} ({entry['num']})"
        for entry in breakdown_qs
    ]

    return ", ".join(breakdown_list)


def get_presets():
    """Get test presets from database - maintains compatibility with existing code."""
    return TestPreset.get_presets_as_dict()


def can_access_written_test(template, user):
    """Shared authorization check for start and submit endpoints."""
    has_assignment = WrittenTestAssignment.objects.filter(
        template=template, student=user
    ).exists()
    is_creator = template.created_by_id == user.id
    return (
        _has_written_test_capability(user, START_UNASSIGNED_TEST)
        or has_assignment
        or is_creator
    )


# Fields safe to expose to the student taking the test. The full snapshot
# (with correct answers and explanations) must never reach the quiz payload.
STUDENT_VISIBLE_QUESTION_FIELDS = (
    "qnum",
    "question_text",
    "option_a",
    "option_b",
    "option_c",
    "option_d",
)


def restrict_question_fields(questions):
    """Project question dicts down to student-visible fields only."""
    return [
        {k: q[k] for k in STUDENT_VISIBLE_QUESTION_FIELDS if k in q} for q in questions
    ]


def build_question_snapshot(template):
    """Capture an immutable copy of a test's questions.

    Taken when the student starts the attempt so that later edits to the
    question bank cannot change what the student saw — or how the test is
    graded.  ``pass_percentage`` is stored as a float because the JSON
    encoder serializes Decimals as strings.
    """
    template_questions = (
        WrittenTestTemplateQuestion.objects.filter(template=template)
        .select_related("question", "question__category")
        .order_by("order", "question__qnum")
    )
    questions = []
    for tq in template_questions:
        q = tq.question
        questions.append(
            {
                "qnum": q.qnum,
                "order": tq.order,
                "category_code": q.category.code,
                "category_description": q.category.description,
                "question_text": q.question_text,
                "option_a": q.option_a,
                "option_b": q.option_b,
                "option_c": q.option_c,
                "option_d": q.option_d,
                "correct_answer": q.correct_answer,
                "explanation": q.explanation,
                "media_path": q.media.name if q.media else None,
            }
        )
    return {
        "created_at": timezone.now().isoformat(),
        "template_name": template.name,
        "pass_percentage": float(template.pass_percentage),
        "questions": questions,
    }


@method_decorator(active_member_required, name="dispatch")
class WrittenTestStartView(View):
    """Start or resume a written test.

    GET renders the page and never mutates state.  Two modes:

    - ``start``: no in-progress attempt exists yet — the page offers a
      "Start Test" button whose POST creates the attempt together with its
      question snapshot.
    - ``quiz``: an in-progress attempt exists (from a previous tab or an
      interrupted session) — the page renders the quiz directly from that
      attempt's snapshot, so a refresh never re-randomizes or re-captures
      the test.
    """

    template_name = "written_test/start.html"

    def _load_template(self, request, pk):
        tmpl = get_object_or_404(WrittenTestTemplate, pk=pk)
        if not can_access_written_test(tmpl, request.user):
            raise PermissionDenied("You are not allowed to take this test.")
        return tmpl

    def _render_start_mode(self, request, tmpl):
        # Landing page before the attempt exists: only restricted fields are
        # passed, so correct answers and explanations never reach the client.
        questions = list(tmpl.questions.all().values(*STUDENT_VISIBLE_QUESTION_FIELDS))
        return render(
            request,
            self.template_name,
            {
                "template": tmpl,
                "mode": "start",
                "questions": questions,
                "start_url": reverse("knowledgetest:quiz-start", args=[tmpl.pk]),
                "submit_url": reverse("knowledgetest:quiz-submit", args=[tmpl.pk]),
            },
        )

    def _render_quiz_mode(
        self, request, tmpl, attempt, answers=None, form=None, start_url=None
    ):
        snapshot = attempt.question_snapshot or {}
        quiz_questions = restrict_question_fields(snapshot.get("questions", []))
        ctx = {
            "template": tmpl,
            "attempt": attempt,
            "mode": "quiz",
            "questions": quiz_questions,
            "start_url": start_url
            or reverse("knowledgetest:quiz-start", args=[tmpl.pk]),
            "submit_url": reverse("knowledgetest:quiz-submit", args=[tmpl.pk]),
            "form": form,
        }
        if answers is not None:
            ctx["answers"] = answers
        return render(request, self.template_name, ctx)

    def get(self, request, pk):
        tmpl = self._load_template(request, pk)
        attempt = WrittenTestAttempt.objects.filter(
            template=tmpl,
            student=request.user,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        ).first()
        if attempt is not None:
            return self._render_quiz_mode(request, tmpl, attempt)
        return self._render_start_mode(request, tmpl)

    def post(self, request, pk):
        tmpl = self._load_template(request, pk)
        existing = WrittenTestAttempt.objects.filter(
            template=tmpl,
            student=request.user,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        ).first()
        if existing is not None:
            # Idempotent: reuse the in-progress attempt (refresh or a second
            # tab already started the test).
            return redirect("knowledgetest:quiz-start", tmpl.pk)
        try:
            with transaction.atomic():
                snapshot = build_question_snapshot(tmpl)
                if not snapshot.get("questions"):
                    # Refuse to start a question-less test: such an attempt
                    # could never be graded and would trap the student.  A
                    # template can end up empty when its questions are
                    # deleted from the bank (CASCADE on the link table).
                    messages.warning(
                        request,
                        "This test has no questions yet. "
                        "Please contact an instructor.",
                    )
                    return redirect("knowledgetest:quiz-start", tmpl.pk)
                WrittenTestAttempt.objects.create(
                    template=tmpl,
                    student=request.user,
                    question_snapshot=snapshot,
                )
        except IntegrityError:
            # A concurrent start won the partial-unique-constraint race;
            # reuse that attempt rather than creating a second one.
            if not WrittenTestAttempt.objects.filter(
                template=tmpl,
                student=request.user,
                status=WrittenTestAttempt.STATUS_IN_PROGRESS,
            ).exists():
                raise
        return redirect("knowledgetest:quiz-start", tmpl.pk)


# ################################################################
# Helper mixin to enforce “only the assigned student or staff”
# ################################################################


class AssignmentPermissionMixin:
    def dispatch(self, request, *args, **kwargs):
        # Must be logged in
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        template_id = kwargs.get("pk")
        # Check for an assignment
        is_owner = WrittenTestAssignment.objects.filter(
            template_id=template_id, student=request.user
        ).exists()
        if not is_owner and not _has_written_test_capability(
            request.user, START_UNASSIGNED_TEST
        ):
            return HttpResponseForbidden("You’re not allowed to take this test.")

        return super().dispatch(request, *args, **kwargs)


# ################################################################
# Secure the Start View
# ################################################################
@method_decorator(active_member_required, name="dispatch")
class CreateWrittenTestView(FormView):
    template_name = "written_test/create.html"
    form_class = TestBuilderForm

    def get_form_kwargs(self):
        kw = super().get_form_kwargs()
        preset = self.request.GET.get("preset")
        if preset:
            presets = get_presets()
            kw["preset"] = presets.get(preset)
        else:
            kw["preset"] = None  # Or a default preset if applicable
        return kw

    def get_context_data(self, **ctx):
        ctx = super().get_context_data(**ctx)
        # Load active presets from database
        active_presets = TestPreset.get_active_presets()
        ctx["presets"] = [preset.name for preset in active_presets]
        # For template access to descriptions, etc.
        ctx["preset_objects"] = active_presets
        form = ctx.get("form")
        ctx["weight_fields"] = (
            [field for field in form if field.name.startswith("weight_")]
            if form
            else []
        )
        return ctx

    def form_invalid(self, form):
        return super().form_invalid(form)

    def form_valid(self, form):
        data = form.cleaned_data
        # 1. Pull weights & must_include
        must = []
        if data["must_include"]:
            import re

            # Drop over-long digit runs before int(): qnum is an int32
            # IntegerField (at most 10 digits), so longer runs can never be
            # valid qnums, and runs past Python's int() conversion limit
            # would otherwise raise ValueError -> 500.
            raw = [
                int(n) for n in re.findall(r"\d+", data["must_include"]) if len(n) <= 10
            ]
            # Normalize to existing, non-retired question IDs and de-dup
            # (issue #969). Retired qnums take the same path as unknown ones:
            # dropped here, and if nothing usable remains the zero-question
            # guard below surfaces the existing validation error.
            valid_qnums = set(
                Question.objects.filter(is_retired=False).values_list("pk", flat=True)
            )
            must = list(dict.fromkeys(n for n in raw if n in valid_qnums))
        weights = {
            code: data[f"weight_{code}"]
            for code in QuestionCategory.objects.values_list("code", flat=True)
            if data[f"weight_{code}"] > 0
        }
        total = sum(weights.values())

        # Guard: prevent creation of zero-question tests (issue #969)
        if total == 0 and len(must) == 0:
            form.add_error(
                None,
                "No questions selected. Set weights for at least one category or specify must-include question numbers.",
            )
            return self.form_invalid(form)

        MAX_QUESTIONS = 50
        import random

        # If too many, randomly select down to 50 (must-includes always included)
        if total + len(must) > MAX_QUESTIONS:
            # de-dup was already done above when normalizing to existing IDs
            if len(must) >= MAX_QUESTIONS:
                must = must[:MAX_QUESTIONS]
                weights = {}
            else:
                # Build a pool of all possible (non-must, non-retired) questions
                pool = []
                for code, cnt in weights.items():
                    pool.extend(
                        list(
                            Question.objects.filter(
                                category__code=code, is_retired=False
                            ).exclude(qnum__in=must)
                        )
                        * cnt
                    )
                # Remove duplicates and already-included
                pool = list({q.qnum: q for q in pool}.values())
                needed = MAX_QUESTIONS - len(must)
                chosen = random.sample(pool, min(needed, len(pool)))
                # Overwrite weights to only include chosen
                weights = {}
                for q in chosen:
                    weights.setdefault(q.category.code, 0)
                    weights[q.category.code] += 1
                # Now must is capped, and weights is capped

        # 2. Build template, assignment, and question rows in one transaction.
        assignment = None
        is_self_practice = data["student"] == self.request.user
        with transaction.atomic():
            tmpl = WrittenTestTemplate.objects.create(
                name=f"Test by {self.request.user} on {timezone.now().date()}",
                description=data.get("description", ""),
                pass_percentage=data["pass_percentage"],
                created_by=self.request.user,
            )
            if not is_self_practice:
                assignment = WrittenTestAssignment.objects.create(
                    template=tmpl, student=data["student"], instructor=self.request.user
                )

            order = 1
            # 3. First, include forced questions.
            for qnum in must:
                try:
                    q = Question.objects.get(pk=qnum)
                    WrittenTestTemplateQuestion.objects.create(
                        template=tmpl, question=q, order=order
                    )
                    order += 1
                except Question.DoesNotExist:
                    continue

            # 4. Then, for each category, randomly choose unanswered ones.
            import random

            for code, cnt in weights.items():
                pool = list(
                    Question.objects.filter(
                        category__code=code, is_retired=False
                    ).exclude(qnum__in=must)
                )
                chosen = random.sample(pool, min(cnt, len(pool)))
                for q in chosen:
                    WrittenTestTemplateQuestion.objects.create(
                        template=tmpl, question=q, order=order
                    )
                    order += 1

        if is_self_practice:
            practice_url = build_absolute_url(
                reverse("knowledgetest:quiz-start", args=[tmpl.pk])
            )
            messages.warning(
                self.request,
                "Practice test created for yourself. No assignment was created, "
                "it will not appear on Pending Tests, and completion will not be "
                "added to your instruction record. "
                f"Use this URL to take it: {practice_url}",
            )
        else:
            # Create notification for the assigned student
            try:
                if Notification is not None:
                    Notification.objects.create(
                        user=data["student"],
                        message=f"You have been assigned a new written test: {tmpl.name}",
                        url=reverse("knowledgetest:quiz-pending"),
                    )
            except Exception as e:
                logging.warning(
                    f"Failed to create notification for test assignment: {e}"
                )

            # Send assignment email only after all test questions are created.
            if assignment is not None:
                try:
                    _send_written_test_assignment_email(assignment)
                except Exception:
                    logger.exception(
                        "Failed to send written test assignment email for assignment_id=%s",
                        assignment.pk,
                    )
        # 5. Redirect to the quiz start
        return redirect(reverse("knowledgetest:quiz-start", args=[tmpl.pk]))


# ################################################################
# Secure the Submit View
# ################################################################
@method_decorator(active_member_required, name="dispatch")
class WrittenTestSubmitView(View):
    """Finalize a written test attempt.

    Submissions are bound to a specific in-progress attempt (``attempt_pk``).
    The attempt is locked and re-validated (ownership, template association,
    in-progress status) inside a transaction, and grading uses the attempt's
    question snapshot — never live question-bank content.  Finalization
    (answers + score/status + assignment completion + instruction report)
    commits together; notifications are best-effort afterwards.
    """

    template_name = "written_test/start.html"

    def _resolve_attempt(self, request, tmpl):
        """Load the attempt this submission belongs to, or None."""
        raw_pk = request.POST.get("attempt_pk")
        if not raw_pk:
            return None
        try:
            attempt_pk = int(raw_pk)
        except (TypeError, ValueError):
            return None
        attempt = WrittenTestAttempt.objects.filter(pk=attempt_pk).first()
        if attempt is None:
            return None
        if attempt.student_id != request.user.id or attempt.template_id != tmpl.pk:
            # Reject without revealing whether the id exists: respond exactly
            # as for a nonexistent attempt (friendly restart redirect) and log
            # the violation server-side, so attempt ids cannot be enumerated
            # by probing response codes.
            logger.warning(
                "Submission rejected for user %s: attempt_pk=%s does not "
                "belong to them or to template %s.",
                request.user.pk,
                attempt_pk,
                tmpl.pk,
            )
            return None
        return attempt

    def _render_invalid(self, request, tmpl, attempt, form):
        """Re-render the quiz from the attempt's own snapshot, preserving
        any answers the client already entered."""
        snapshot_qnums = {
            str(q["qnum"])
            for q in (attempt.question_snapshot or {}).get("questions", [])
        }
        entered = {}
        try:
            raw = json.loads(request.POST.get("answers") or "")
            if isinstance(raw, dict):
                # Only echo back keys belonging to this attempt's snapshot:
                # quiz.js seeds its React state from this payload, so a key
                # for a question outside the test has no control that could
                # clear it and would fail validation on every resubmission.
                entered = {
                    str(k): str(v) for k, v in raw.items() if str(k) in snapshot_qnums
                }
        except (json.JSONDecodeError, TypeError, ValueError):
            entered = {}
        return WrittenTestStartView()._render_quiz_mode(
            request, tmpl, attempt, answers=entered, form=form
        )

    def post(self, request, pk):
        tmpl = get_object_or_404(WrittenTestTemplate, pk=pk)
        if not can_access_written_test(tmpl, request.user):
            return HttpResponseForbidden("You are not allowed to take this test.")

        form = TestSubmissionForm(request.POST)

        attempt = self._resolve_attempt(request, tmpl)
        if attempt is None:
            # Stale page or a quiz opened before the attempt-binding change
            # deployed: never grade silently against live content.
            messages.warning(
                request,
                "Your test session is no longer active. Please start the test again.",
            )
            return redirect("knowledgetest:quiz-start", tmpl.pk)

        with transaction.atomic():
            # Lock the attempt so concurrent submissions cannot double-finalize.
            # filter().first() (not .get()): the attempt may have been deleted
            # (e.g. by the student in another tab) between resolving and
            # locking it — route that into the friendly restart path, not a 500.
            attempt = (
                WrittenTestAttempt.objects.select_for_update()
                .filter(pk=attempt.pk)
                .first()
            )
            if attempt is None:
                messages.warning(
                    request,
                    "Your test session is no longer active. "
                    "Please start the test again.",
                )
                return redirect("knowledgetest:quiz-start", tmpl.pk)
            if attempt.student_id != request.user.id or attempt.template_id != tmpl.pk:
                raise PermissionDenied(
                    "This submission does not match your in-progress test."
                )
            if attempt.status != WrittenTestAttempt.STATUS_IN_PROGRESS:
                messages.error(request, "This test has already been submitted.")
                return redirect("knowledgetest:quiz-result", attempt.pk)

            snapshot = attempt.question_snapshot or {}
            snapshot_questions = {q["qnum"]: q for q in snapshot.get("questions", [])}
            if not snapshot_questions:
                # The snapshot captured no questions (e.g. every question was
                # deleted from the bank between start and submit).  Such an
                # attempt can never be graded, and leaving it in progress
                # would trap the student in a start/submit loop, so discard
                # it and let the next page load offer a fresh start.  Checked
                # before payload validation so recovery works for any POST.
                logger.warning(
                    "Attempt %s has an empty question snapshot; deleting it "
                    "so the student can start the test again.",
                    attempt.pk,
                )
                attempt.delete()
                messages.warning(
                    request,
                    "This test session has no recorded questions. "
                    "Please start the test again.",
                )
                return redirect("knowledgetest:quiz-start", tmpl.pk)

            if not form.is_valid():
                form.add_error(None, "Invalid answer payload")
                return self._render_invalid(request, tmpl, attempt, form)
            answers = form.cleaned_data["answers"]

            # Validate against the snapshot: every question must belong to
            # this test and every choice must be a populated option.
            validated = {}
            for qnum, sel in answers.items():
                snap_q = snapshot_questions.get(qnum)
                if snap_q is None:
                    form.add_error(None, f"Question {qnum} is not part of this test.")
                    continue
                if not snap_q.get(f"option_{sel.lower()}"):
                    form.add_error(
                        None,
                        f"Question {qnum}: choice {sel} is not a valid option.",
                    )
                    continue
                validated[qnum] = sel
            if form.errors:
                return self._render_invalid(request, tmpl, attempt, form)

            # Grade against the snapshot, not the live question bank.
            correct = 0
            total = len(snapshot_questions)
            for qnum, sel in validated.items():
                is_corr = sel == snapshot_questions[qnum]["correct_answer"]
                if is_corr:
                    correct += 1
                question = Question.objects.filter(pk=qnum).first()
                if question is not None:
                    WrittenTestAnswer.objects.create(
                        attempt=attempt,
                        question=question,
                        selected_answer=sel,
                        is_correct=is_corr,
                    )
                else:
                    # Question was deleted from the bank between start and
                    # submit; the snapshot still grades it, but the answer
                    # row cannot reference a deleted question (PROTECT FK).
                    logger.warning(
                        "Question %s was removed from the question bank during "
                        "attempt %s; answer row not recorded (snapshot still graded).",
                        qnum,
                        attempt.pk,
                    )
            score = (correct / total) * 100 if total else 0
            pass_percentage = snapshot.get("pass_percentage")
            if pass_percentage is None:
                pass_percentage = float(tmpl.pass_percentage)
            attempt.score_percentage = score
            attempt.passed = score >= float(pass_percentage)
            attempt.status = WrittenTestAttempt.STATUS_COMPLETED
            attempt.save(update_fields=["score_percentage", "passed", "status"])

            # 1) Mark any assignment complete (transactional with finalization)
            asn = WrittenTestAssignment.objects.filter(
                template=tmpl, student=request.user, completed=False
            ).first()
            if asn is not None:
                asn.attempt = attempt
                asn.completed = True
                asn.save(update_fields=["attempt", "completed"])

            # 2) Log into InstructionReport, using the creator of the test
            proctor = tmpl.created_by
            if proctor and asn is not None:
                breakdown_txt = generate_test_subject_breakdown(attempt)
                try:
                    notif_url = reverse("knowledgetest:quiz-result", args=[attempt.pk])
                except Exception:
                    notif_url = None
                link_html = (
                    format_html(' <a href="{}">View written test result</a>', notif_url)
                    if notif_url
                    else ""
                )
                entry = (
                    f'Written test "{tmpl.name}" completed: '
                    f"{attempt.score_percentage:.0f}% "
                    f'({"Passed" if attempt.passed else "Failed"}). '
                    f"Subject breakdown: {breakdown_txt}." + link_html
                )
                # There is one report per student, instructor and day. When
                # the proctor has already filed one today (a flight, or an
                # earlier written test), the result joins it as a new
                # paragraph; creating a second row would violate the unique
                # constraint and roll the whole submission back.
                #
                # The student's snapshot row is locked first, so that this
                # and the instructor's own save of this report
                # (instructors.views) take turns. That view locks the two
                # rows in this order, and every writer that takes both has
                # to. The snapshot itself is recomputed after this
                # transaction commits (instructors.signals).
                lock_student_progress_snapshot(request.user)
                (
                    report,
                    created,
                ) = InstructionReport.objects.select_for_update().get_or_create(
                    student=request.user,
                    instructor=proctor,
                    report_date=timezone.now().date(),
                    defaults={"report_text": entry},
                )
                if not created:
                    report.report_text = (
                        f"{report.report_text}<p>{entry}</p>"
                        if report.report_text
                        else entry
                    )
                    report.save(update_fields=["report_text", "updated_at"])

        # Best-effort notifications, outside the invariant transaction.
        if Notification is not None and asn is not None:
            self._notify_completion(request, tmpl, attempt, asn)

        return redirect("knowledgetest:quiz-result", attempt.pk)

    def _notify_completion(self, request, tmpl, attempt, asn):
        """Notify the assigning instructor and the test creator (best-effort)."""
        if Notification is None:
            # Notifications app not installed; nothing to notify.
            return
        try:
            student_name = getattr(request.user, "full_display_name", str(request.user))
            score_pct = (
                f"{attempt.score_percentage:.0f}%"
                if attempt.score_percentage is not None
                else "N/A"
            )
            status = "Passed" if attempt.passed else "Failed"
            notif_msg = (
                f"{student_name} has completed the written test "
                f"'{tmpl.name}': {score_pct} ({status})."
            )
            try:
                notif_url = reverse("knowledgetest:quiz-result", args=[attempt.pk])
            except Exception:
                notif_url = None

            if asn.instructor:
                try:
                    Notification.objects.create(
                        user=asn.instructor, message=notif_msg, url=notif_url
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to notify instructor about test completion: {e}"
                    )

            # Also notify the proctor/creator if different
            if tmpl.created_by and tmpl.created_by != asn.instructor:
                try:
                    Notification.objects.create(
                        user=tmpl.created_by, message=notif_msg, url=notif_url
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to notify test creator about completion: {e}"
                    )
        except Exception as e:
            # Log notification errors but don't break test submission
            logger.error(f"Failed to send test completion notifications: {e}")


# Question fields compared between an attempt's snapshot and the current
# question-bank version when rendering a completed result (issue #1193).
SNAPSHOT_COMPARISON_FIELDS = (
    "question_text",
    "option_a",
    "option_b",
    "option_c",
    "option_d",
    "correct_answer",
    "explanation",
    "media_path",
    "category_code",
)

_MISSING_QUESTION_MARKER = "missing"


def _comparison_value(value):
    """Normalize snapshot/live values so None and "" compare equal."""
    return "" if value is None else value


def _snapshot_question_entries(snapshot):
    """Parse one snapshot into ``(qnum, entry)`` pairs, skipping malformed ones.

    A corrupted or legacy ``question_snapshot`` (non-dict entries, missing
    or non-integer ``qnum`` keys, a null ``questions`` list) degrades to
    the entries it can interpret instead of raising a 500 on the result
    page.
    """
    if not isinstance(snapshot, dict):
        return []
    entries = []
    for entry in snapshot.get("questions") or []:
        if not isinstance(entry, dict):
            continue
        try:
            qnum = int(entry["qnum"])
        except (KeyError, TypeError, ValueError):
            continue
        entries.append((qnum, entry))
    return entries


def compare_snapshot_with_bank(snapshot):
    """Compare one attempt's snapshot against the current question bank.

    Returns a mapping of qnum -> list of changed field names; a qnum whose
    question no longer exists in the bank maps to ``["missing"]``.  The
    comparison is keyed on **this attempt's own snapshot** — never on the
    template/student pair, since retakes mean one pair can map to several
    historical attempts.
    """
    entries = _snapshot_question_entries(snapshot)
    qnums = [qnum for qnum, _ in entries]
    current = {}
    for row in Question.objects.filter(qnum__in=qnums).values(
        "qnum",
        "question_text",
        "option_a",
        "option_b",
        "option_c",
        "option_d",
        "correct_answer",
        "explanation",
        "media",
        "category__code",
    ):
        current[row["qnum"]] = {
            "question_text": row["question_text"],
            "option_a": row["option_a"],
            "option_b": row["option_b"],
            "option_c": row["option_c"],
            "option_d": row["option_d"],
            "correct_answer": row["correct_answer"],
            "explanation": row["explanation"],
            # FileField .values() yields the stored path, matching the
            # snapshot's media_path.
            "media_path": row["media"],
            "category_code": row["category__code"],
        }
    changes = {}
    for qnum, snap_q in entries:
        live = current.get(qnum)
        if live is None:
            changes[qnum] = [_MISSING_QUESTION_MARKER]
            continue
        changed = [
            field
            for field in SNAPSHOT_COMPARISON_FIELDS
            if _comparison_value(snap_q.get(field))
            != _comparison_value(live.get(field))
        ]
        if changed:
            changes[qnum] = changed
    return changes


@method_decorator(active_member_required, name="dispatch")
class WrittenTestResultView(DetailView):
    model = WrittenTestAttempt
    template_name = "written_test/result.html"
    context_object_name = "attempt"

    def dispatch(self, request, *args, **kwargs):
        attempt = get_object_or_404(WrittenTestAttempt, pk=kwargs["pk"])
        # In-progress attempts have no results: never render partial state.
        if attempt.status != WrittenTestAttempt.STATUS_COMPLETED:
            raise Http404("This test attempt is still in progress.")
        allowed = (
            request.user == attempt.student
            or request.user == attempt.instructor
            or request.user == getattr(attempt.template, "created_by", None)
            or _has_written_test_capability(request.user, VIEW_RECENT_TESTS)
        )
        if not allowed:
            return HttpResponseForbidden("You are not allowed to view this result.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attempt = self.object
        # Map answers by question id so the template can iterate every
        # snapshot question (including unanswered ones).  Question qnum is
        # the PK, so answer rows join by qnum.
        answers_by_qnum = {ans.question_id: ans for ans in attempt.answers.all()}
        context["answers_by_qnum"] = answers_by_qnum
        snapshot = attempt.question_snapshot or None
        if snapshot is not None and not isinstance(snapshot, dict):
            # Corrupted or hand-pasted non-dict snapshot: degrade to the
            # legacy banner path instead of raising on .get() below.
            snapshot = None
        context["snapshot"] = snapshot
        context["uses_snapshot"] = snapshot is not None
        # Contextual question editing (issue #1193): viewers with question
        # bank access get an Edit action per question; saving affects future
        # tests only and never touches this attempt's snapshot.
        can_manage_bank = has_question_bank_management_access(self.request.user)
        context["can_manage_bank"] = can_manage_bank
        snapshot_changes = {}
        if snapshot:
            # Per-attempt comparison of the snapshot against the current
            # bank — never keyed on the template/student pair.
            snapshot_changes = compare_snapshot_with_bank(snapshot)
            context["snapshot_changes"] = snapshot_changes
            # Combine every snapshot question with its answer (None = not
            # answered) so the template can render unanswered questions too.
            result_rows = []
            for qnum, q in _snapshot_question_entries(snapshot):
                changed_fields = snapshot_changes.get(qnum, [])
                # A question that no longer exists in the bank cannot be
                # edited — QuestionEditView would 404 — so no edit action
                # is offered for it (the snapshot row still renders).
                question_missing = _MISSING_QUESTION_MARKER in changed_fields
                result_rows.append(
                    {
                        "question": q,
                        "answer": answers_by_qnum.get(qnum),
                        "question_changed": qnum in snapshot_changes,
                        "changed_fields": changed_fields,
                        "edit_url": (
                            reverse("knowledgetest:question-edit", args=[qnum])
                            if can_manage_bank and not question_missing
                            else None
                        ),
                    }
                )
            context["result_rows"] = result_rows
            context["snapshot_pass_percentage"] = snapshot.get(
                "pass_percentage", float(attempt.template.pass_percentage)
            )
        else:
            # Legacy attempt without a snapshot: the live question content is
            # shown under the existing banner.  No comparison is possible.
            context["result_rows"] = [
                {
                    "question": ans.question,
                    "answer": ans,
                    "question_changed": False,
                    "changed_fields": [],
                    "edit_url": (
                        reverse("knowledgetest:question-edit", args=[ans.question_id])
                        if can_manage_bank
                        else None
                    ),
                }
                for ans in attempt.answers.select_related("question").all()
            ]
        return context


@method_decorator(active_member_required, name="dispatch")
class WrittenTestAttemptDeleteView(View):
    """Allow staff, students (own attempts), or the grading instructor/template creator to delete an attempt."""

    template_name = "written_test/delete_confirm.html"

    def _check_permission(self, user, attempt):
        """Check if user can delete this attempt"""
        # Allow the explicit test-admin capability, the grading instructor, the template creator, or the
        # student who took the attempt to delete their own attempt. Tests rely
        # on students being able to remove their own records in several flows.
        return (
            _has_written_test_capability(user, DELETE_ANY_ATTEMPT)
            or user == attempt.student
            or (attempt.instructor and attempt.instructor == user)
            or (attempt.template and attempt.template.created_by == user)
        )

    def get(self, request, pk):
        # Allow GET confirmation only for the student who took the test when
        # there is an associated completed assignment (this matches older
        # tests that expect a confirmation page for students). For all other
        # users (including staff), GET is not allowed and should return 405.
        attempt = get_object_or_404(WrittenTestAttempt, pk=pk)
        # Student may view confirmation only when an assignment exists and is completed
        owns_completed_assignment = WrittenTestAssignment.objects.filter(
            template=attempt.template,
            student=request.user,
            attempt=attempt,
            completed=True,
        ).exists()
        if request.user == attempt.student and owns_completed_assignment:
            return render(request, self.template_name, {"attempt": attempt})
        return HttpResponseNotAllowed(["POST"])

    def post(self, request, pk):
        attempt = get_object_or_404(WrittenTestAttempt, pk=pk)
        if not self._check_permission(request.user, attempt):
            return HttpResponseForbidden("Not allowed to delete this attempt")
        student_pk = attempt.student.pk
        attempt.delete()
        # Redirect to the student's instruction record where the report lived
        return redirect(
            reverse("instructors:member_instruction_record", args=[student_pk])
        )


@method_decorator(active_member_required, name="dispatch")
class PendingTestsView(ListView):
    template_name = "written_test/pending.html"
    context_object_name = "assignments"

    def get_queryset(self):
        return WrittenTestAssignment.objects.filter(
            student=self.request.user, completed=False
        ).select_related("template")


@method_decorator(active_member_required, name="dispatch")
class MemberWrittenTestHistoryView(ListView):
    """Shows all completed written tests for the current member."""

    template_name = "written_test/member_history.html"
    context_object_name = "attempts"
    paginate_by = 20

    def get_queryset(self):
        return (
            WrittenTestAttempt.objects.filter(
                student=self.request.user,
                status=WrittenTestAttempt.STATUS_COMPLETED,
            )
            .select_related("template", "instructor")
            .prefetch_related("answers__question")
            .order_by("-date_taken")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Add summary stats
        attempts = self.get_queryset()
        context.update(
            {
                "total_tests": attempts.count(),
                "passed_tests": attempts.filter(passed=True).count(),
                "failed_tests": attempts.filter(passed=False).count(),
            }
        )
        return context


@method_decorator(active_member_required, name="dispatch")
class InstructorRecentTestsView(ListView):
    """Shows recently completed written tests for all students - instructor view."""

    template_name = "written_test/instructor_recent.html"
    context_object_name = "attempts"
    paginate_by = 50
    period_days = 30

    def dispatch(self, request, *args, **kwargs):
        # Instructors retain contextual access through their instruction reports.
        if not (
            _has_written_test_capability(request.user, VIEW_RECENT_TESTS)
            or InstructionReport.objects.filter(instructor=request.user).exists()
        ):
            return HttpResponseForbidden("Access restricted to instructors and staff")
        return super().dispatch(request, *args, **kwargs)

    def _get_cutoff_date(self):
        return timezone.now() - timedelta(days=self.period_days)

    def get_queryset(self):
        # Show tests from the last N days, most recent first
        cutoff_date = self._get_cutoff_date()

        return (
            WrittenTestAttempt.objects.filter(
                date_taken__gte=cutoff_date,
                status=WrittenTestAttempt.STATUS_COMPLETED,
            )
            .select_related("student", "template", "instructor")
            .order_by("-date_taken")
        )

    def _get_pending_assignments_queryset(self):
        cutoff_date = self._get_cutoff_date()
        return (
            WrittenTestAssignment.objects.filter(
                completed=False,
                assigned_at__gte=cutoff_date,
            )
            .select_related("student", "template", "instructor")
            .order_by("-assigned_at")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Add summary stats for the period
        attempts = self.get_queryset()
        pending_assignments = list(self._get_pending_assignments_queryset())
        today = timezone.localdate()

        for assignment in pending_assignments:
            assigned_date = timezone.localtime(assignment.assigned_at).date()
            assignment.days_pending = max((today - assigned_date).days, 0)

        context.update(
            {
                "total_recent": attempts.count(),
                "recent_passed": attempts.filter(passed=True).count(),
                "recent_failed": attempts.filter(passed=False).count(),
                "assigned_pending_recent": len(pending_assignments),
                "assigned_pending_tests": pending_assignments,
                "period_days": self.period_days,
            }
        )
        return context


# ################################################################
# Delete pending test assignment
# ################################################################


@method_decorator(active_member_required, name="dispatch")
class WrittenTestAssignmentDeleteView(View):
    """Allow the assigning instructor (or explicit test admins) to delete a pending assignment."""

    template_name = "written_test/delete_assignment_confirm.html"

    def _check_permission(self, user, asn):
        """Check if user can delete this assignment.

        Allowed if:
        - User has the explicit pending-assignment capability, OR
        - User is the instructor who created the assignment, OR
        - User is the student assigned AND no attempt has been made yet
        """
        return (
            _has_written_test_capability(user, DELETE_ANY_ASSIGNMENT)
            or (asn.instructor and asn.instructor == user)
            or (asn.student == user and asn.attempt is None)
        )

    def get(self, request, pk):
        asn = get_object_or_404(WrittenTestAssignment, pk=pk)
        if not self._check_permission(request.user, asn):
            return HttpResponseForbidden("Not allowed to delete this assignment.")
        # Guard against deleting assignments that have been attempted
        if asn.attempt is not None:
            messages.error(
                request,
                "This test has already been attempted and cannot be deleted. "
                "Contact staff if you need it removed.",
            )
            return redirect(reverse("knowledgetest:quiz-pending"))
        # Never silently orphan a live (in-progress) attempt.
        if WrittenTestAttempt.objects.filter(
            template=asn.template,
            student=asn.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        ).exists():
            messages.error(
                request,
                "The student has an in-progress attempt at this test. It must "
                "be completed or removed before the assignment can be deleted.",
            )
            return redirect(reverse("knowledgetest:quiz-pending"))
        return render(
            request,
            self.template_name,
            {
                "assignment": asn,
            },
        )

    def post(self, request, pk):
        asn = get_object_or_404(WrittenTestAssignment, pk=pk)
        if not self._check_permission(request.user, asn):
            return HttpResponseForbidden("Not allowed to delete this assignment.")
        # Guard against deleting assignments that have been attempted
        if asn.attempt is not None:
            messages.error(
                request,
                "This test has already been attempted and cannot be deleted.",
            )
            return redirect(reverse("knowledgetest:quiz-pending"))
        # Never silently orphan a live (in-progress) attempt (mirrors GET).
        if WrittenTestAttempt.objects.filter(
            template=asn.template,
            student=asn.student,
            status=WrittenTestAttempt.STATUS_IN_PROGRESS,
        ).exists():
            messages.error(
                request,
                "The student has an in-progress attempt at this test. It must "
                "be completed or removed before the assignment can be deleted.",
            )
            return redirect(reverse("knowledgetest:quiz-pending"))
        with transaction.atomic():
            # Capture name before deleting the assignment
            tmpl = asn.template
            # Delete the assignment. If this was the last assignment for the template,
            # also delete the template (which CASCADES to WrittenTestTemplateQuestion rows).
            asn.delete()
            if not WrittenTestAssignment.objects.filter(template_id=tmpl.pk).exists():
                # No remaining assignments for this template, delete it too
                tmpl.delete()
        messages.success(
            request,
            f"Test assignment '{tmpl.name}' has been deleted.",
        )
        return redirect(reverse("knowledgetest:quiz-pending"))


# ---------------------------------------------------------------------------
# Question bank management (issue #1193)
# ---------------------------------------------------------------------------

# Bounded retry count for insert-only qnum allocation under concurrency.
QNUM_ALLOCATION_RETRIES = 5

STALE_EDIT_MESSAGE = (
    "This question was modified by another instructor since you opened the "
    "editor. Reload the question bank and re-apply your changes."
)


def _isoformat_or_empty(value):
    """ISO-8601 round-trip helper for the stale-edit revision token."""
    return value.isoformat() if value else ""


def _parse_qnum(search):
    """Return ``int(search)`` for a plain ASCII digit string, else ``None``.

    ``str.isdigit()`` is True for unicode digits (e.g. ``"²"``) and for
    digit strings longer than ``sys.get_int_max_str_digits()``, all of
    which make ``int()`` raise ``ValueError`` — that would surface as an
    unhandled HTTP 500 on the question-bank search.
    """
    if search and search.isascii() and search.isdigit():
        try:
            return int(search)
        except ValueError:
            return None
    return None


class QuestionBankAccessMixin:
    """Capability gate for the question-bank views (issue #1193).

    Stricter than :func:`_has_written_test_capability`: ``is_staff`` alone
    does **not** confer question-bank access, and CFI role-preview sessions
    are deliberately excluded (preview is read-only).  Every new
    GET/mutation endpoint — direct URL or forged POST alike — runs through
    this gate; menu visibility is cosmetic.
    """

    def dispatch(self, request, *args, **kwargs):
        if not has_question_bank_management_access(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


@method_decorator(active_member_required, name="dispatch")
class QuestionBankListView(QuestionBankAccessMixin, ListView):
    """Question-bank list with search, category/retirement filters.

    The ``q`` query parameter doubles as the notification deep link: when
    it is all digits it also matches the question number, and the matching
    row is highlighted so instructors arriving from a notification land on
    the edited question.
    """

    template_name = "written_test/question_bank.html"
    context_object_name = "questions"
    paginate_by = 25

    def get_queryset(self):
        qs = Question.objects.select_related("category", "updated_by").order_by("qnum")
        status = self.request.GET.get("status", "active")
        if status == "retired":
            qs = qs.filter(is_retired=True)
        elif status != "all":
            # Default view hides retired questions; they remain in the bank
            # (never deleted) and are reachable via the filter.
            qs = qs.filter(is_retired=False)
        category = (self.request.GET.get("category") or "").strip()
        if category:
            qs = qs.filter(category__code=category)
        search = (self.request.GET.get("q") or "").strip()
        if search:
            qnum = _parse_qnum(search)
            if qnum is not None:
                qs = qs.filter(Q(qnum=qnum) | Q(question_text__icontains=search))
            else:
                qs = qs.filter(question_text__icontains=search)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = (self.request.GET.get("q") or "").strip()
        context["categories"] = QuestionCategory.objects.all()
        context["status_filter"] = self.request.GET.get("status", "active")
        context["selected_category"] = self.request.GET.get("category") or ""
        context["search_query"] = search
        context["highlight_qnum"] = _parse_qnum(search)
        context["create_url"] = reverse("knowledgetest:question-create")
        # Numbered pagination range (issue #1223).  Computed here because
        # Django templates cannot call methods with arguments.  The explicit
        # on_each_side=2 / on_ends=1 are tighter than Django's 3/2 defaults,
        # so elision engages for banks of roughly eight pages or more; small
        # result sets still show every number.  Materialised as a list
        # defensively: get_elided_page_range returns a single-use generator.
        # The paginator/page_obj guard keeps this safe if paginate_by is
        # ever removed -- the template hides the nav via is_paginated.
        paginator = context.get("paginator")
        page_obj = context.get("page_obj")
        if paginator is not None and page_obj is not None:
            context["page_range"] = list(
                paginator.get_elided_page_range(
                    page_obj.number, on_each_side=2, on_ends=1
                )
            )
        else:
            context["page_range"] = []
        return context


@method_decorator(active_member_required, name="dispatch")
class QuestionPreviewFragmentView(QuestionBankAccessMixin, View):
    """Read-only question preview fragment for the question bank (issue #1223).

    GET-only: there is no ``post`` handler, so authorized mutation attempts
    get a 405 (unauthorized ones are rejected earlier by the access gates),
    and nothing here can change a question or its editor metadata.
    Access runs through the same :class:`QuestionBankAccessMixin` gate as
    the rest of the bank, so answer choices are never exposed to
    unauthorized users.
    """

    template_name = "written_test/includes/question_preview_fragment.html"

    def get(self, request, qnum):
        question = get_object_or_404(
            Question.objects.select_related("category"), qnum=qnum
        )
        return render(request, self.template_name, {"q": question})


@method_decorator(active_member_required, name="dispatch")
class QuestionCreateView(QuestionBankAccessMixin, View):
    """Create a question-bank question (GET = editor fragment, POST = save).

    ``qnum`` is allocated insert-only: a persistent high-water mark
    (``QuestionIdSequence``) inside a transaction with a bounded retry on
    ``IntegrityError``, so concurrent creators never collide and numbers
    are never reused — not even after the highest-numbered question is
    deleted (see ``QuestionIdSequence``).
    """

    template_name = "written_test/includes/question_edit_form.html"

    def get(self, request):
        form = QuestionForm()
        return render(
            request,
            self.template_name,
            {
                "form": form,
                # The form has a model field named "media" (Question.media
                # FileField), which shadows form.media (the asset bundle)
                # in template variable lookup, so the bundle is passed
                # explicitly.
                "form_media": form.media,
                "question": None,
                "mode": "create",
                "form_action_url": reverse("knowledgetest:question-create"),
                "retire_url": None,
            },
        )

    def post(self, request):
        form = QuestionForm(request.POST, request.FILES)
        if not form.is_valid():
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
        try:
            question = self._save_with_allocated_qnum(form, request.user)
        except IntegrityError:
            logger.exception(
                "Question creation failed: qnum allocation retries exhausted"
            )
            return JsonResponse(
                {
                    "errors": {
                        "__all__": [
                            {
                                "message": "Another question was saved at the "
                                "same time. Please try again.",
                                "code": "qnum-contention",
                            }
                        ]
                    }
                },
                status=503,
            )
        return JsonResponse(
            {
                "success": True,
                "message": f"Question Q{question.qnum} created.",
                "qnum": question.qnum,
            }
        )

    @staticmethod
    def _save_with_allocated_qnum(form, user):
        """Insert a new question with a freshly allocated qnum.

        Each attempt runs in its own transaction so a failed insert rolls
        back cleanly before the next allocation (the sequence advance is
        part of the same transaction, so a rolled-back attempt does not
        burn a number).  ``Storage.save`` resets uploaded files to
        position zero, so re-saving media across retries is safe.
        """
        last_error = None
        for _attempt in range(QNUM_ALLOCATION_RETRIES):
            try:
                with transaction.atomic():
                    # Lock the persistent counter row so concurrent creators
                    # cannot allocate the same qnum.  The live MAX(qnum) is
                    # still consulted so legacy questions created before the
                    # counter existed cannot collide with it.  If the insert
                    # below fails, the whole transaction (including the
                    # counter bump) rolls back and the retry starts fresh.
                    QuestionIdSequence.objects.get_or_create(id=1)
                    sequence = QuestionIdSequence.objects.select_for_update().get(id=1)
                    max_qnum = Question.objects.aggregate(m=Max("qnum"))["m"] or 0
                    next_qnum = max(sequence.last_allocated_qnum, max_qnum) + 1
                    sequence.last_allocated_qnum = next_qnum
                    sequence.save(update_fields=["last_allocated_qnum"])
                    question = form.save(commit=False)
                    question.qnum = next_qnum
                    question.updated_by = user
                    question.last_updated = timezone.now()
                    # force_insert: Django >= 5.2 save() tries UPDATE first
                    # when the pk is already set, which would silently
                    # overwrite a question another creator inserted with the
                    # same qnum instead of raising IntegrityError.
                    # Trade-off: the sequence lock taken above is held
                    # while save() writes any attachment to storage.
                    # Question creation is rare, so the brief serialisation
                    # (attempt saves wait on Question.save()'s UPDATE of
                    # the same row) is accepted rather than splitting the
                    # transaction and widening the allocation race.
                    question.save(force_insert=True)
                    return question
            except IntegrityError as exc:
                # Another creator took the same qnum concurrently; retry with
                # a freshly allocated number.
                last_error = exc
                continue
        # The loop body either returns or records an IntegrityError on every
        # pass, so last_error is always set here; the fallback only guards a
        # hypothetical zero-retry configuration.
        if last_error is None:  # pragma: no cover
            last_error = IntegrityError("qnum allocation exhausted retries")
        raise last_error


@method_decorator(active_member_required, name="dispatch")
class QuestionEditView(QuestionBankAccessMixin, View):
    """Edit an existing question (GET = editor fragment, POST = save).

    The save performs an atomic stale-edit check (optimistic concurrency):
    the row is locked with ``select_for_update()`` inside the save
    transaction and the stored ``last_updated`` is compared against the
    revision token the form was loaded with.  Two concurrent savers cannot
    both win; the loser receives a 409 and is asked to reload and re-apply.
    """

    template_name = "written_test/includes/question_edit_form.html"

    def get(self, request, qnum):
        question = get_object_or_404(Question, pk=qnum)
        form = QuestionForm(
            instance=question,
            initial={
                "original_last_updated": _isoformat_or_empty(question.last_updated)
            },
        )
        return render(
            request,
            self.template_name,
            {
                "form": form,
                # See QuestionCreateView.get — form.media is shadowed by
                # the form's "media" file field, so it is passed explicitly.
                "form_media": form.media,
                "question": question,
                "mode": "edit",
                "form_action_url": reverse("knowledgetest:question-edit", args=[qnum]),
                "retire_url": reverse("knowledgetest:question-retire", args=[qnum]),
            },
        )

    def post(self, request, qnum):
        question = get_object_or_404(Question, pk=qnum)
        form = QuestionForm(request.POST, request.FILES, instance=question)
        if not form.is_valid():
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
        original_token = form.cleaned_data.get("original_last_updated")
        with transaction.atomic():
            locked = Question.objects.select_for_update().get(pk=qnum)
            if locked.last_updated != original_token:
                return JsonResponse(
                    {
                        "errors": {
                            "__all__": [
                                {"message": STALE_EDIT_MESSAGE, "code": "stale-edit"}
                            ]
                        }
                    },
                    status=409,
                )
            question = form.save(commit=False)
            question.qnum = qnum
            question.updated_by = request.user
            question.last_updated = timezone.now()
            question.save()
        return JsonResponse(
            {
                "success": True,
                "message": f"Question Q{qnum} updated.",
                "qnum": qnum,
            }
        )


@method_decorator(active_member_required, name="dispatch")
class QuestionRetireToggleView(QuestionBankAccessMixin, View):
    """Retire/reactivate a question (POST only, CSRF-protected).

    Retirement excludes the question from new-test generation and the
    default bank view.  It is never deleted here, so existing templates and
    historical attempts remain intact — the new instructor interface has no
    hard-delete action at all.
    """

    RETIRE_TARGET_RETIRED = "retired"
    RETIRE_TARGET_ACTIVE = "active"

    def post(self, request, qnum):
        # An explicit target state (not a toggle) so a stale page — e.g. an
        # editor opened before another manager changed the state — cannot
        # flip the question back the wrong way.
        target = request.POST.get("target_state", "")
        if target not in (self.RETIRE_TARGET_RETIRED, self.RETIRE_TARGET_ACTIVE):
            return HttpResponseBadRequest(
                "Missing or invalid target_state; expected 'retired' or 'active'."
            )
        desired_retired = target == self.RETIRE_TARGET_RETIRED
        with transaction.atomic():
            # get_object_or_404 on the locked queryset: a stale bank page (or
            # a question deleted via admin meanwhile) yields 404 instead of an
            # uncaught DoesNotExist 500, while the transaction and row lock
            # are preserved.
            question = get_object_or_404(Question.objects.select_for_update(), pk=qnum)
            # Idempotent: applying an already-current state is a no-op, not
            # an inversion.
            if question.is_retired != desired_retired:
                question.is_retired = desired_retired
                question.updated_by = request.user
                question.last_updated = timezone.now()
                question.save(
                    update_fields=["is_retired", "updated_by", "last_updated"]
                )
        verb = "retired" if desired_retired else "reactivated"
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse(
                {
                    "success": True,
                    "message": f"Question Q{qnum} {verb}.",
                    "qnum": qnum,
                    "is_retired": question.is_retired,
                }
            )
        messages.success(request, f"Question Q{qnum} {verb}.")
        return redirect(reverse("knowledgetest:question-bank"))
