"""Views for the instruction pages: syllabus, reports, records and logbooks.

Besides the URLs in ``instructors.urls``, this module supplies the public
syllabus views routed from ``manage2soar.urls`` and
``WrittenTestReviewView``, routed from ``knowledgetest.urls``.

Things to know before editing:

- ``fill_instruction_report`` identifies a report by student, date and the
  requesting user as instructor. A GET does not create one. A valid POST
  saves the report first and only then deletes and recreates that report's
  ``LessonScore`` rows from the formset; later it creates or updates a
  ``MemberQualification`` if one was submitted and calls
  ``send_instruction_report_email``. None of this is wrapped in a
  transaction.
- ``log_ground_instruction`` likewise saves the session, then its score
  rows, and any submitted qualification; it sends no e-mail of its own.
- Saving reports, sessions and qualifications from these views fires the
  receivers in ``instructors.signals``.
- Solo standard is a score of 3 or 4 and checkride standard a score of 4.
  ``member_instruction_record``, ``needed_for_solo`` and
  ``needed_for_checkride`` work that out from the score rows on each
  request, while ``progress_dashboard`` reads ``StudentProgressSnapshot``.
- The logbook page and both CSV exports classify each flight with
  ``instructors.utils.classify_logbook_flight_minutes``. The ForeFlight
  export takes its layout from ``instructors.foreflight_export`` and writes
  tow flights as per-day, per-towplane rows from
  ``logsheet.utils.tow_logbook.get_tow_logbook_data``.
- ``CreateWrittenTestView`` creates a ``WrittenTestTemplate`` and its
  questions: the must-include numbers first, then random picks for each
  category weight, trimmed beforehand to 50 questions in total. When the
  chosen student is someone other than the requesting user it also creates
  a ``WrittenTestAssignment`` and a notification for the student. The
  ``atomic`` block there covers the template row alone.
"""

import csv
import json
import random
from collections import OrderedDict, defaultdict, namedtuple
from datetime import date, datetime, time, timedelta
from io import BytesIO

import qrcode
from dateutil.relativedelta import relativedelta
from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Max, Q, Sum, Value
from django.db.models.functions import Coalesce, Trim
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render

# Intermediate loading page for logbook
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.timezone import now
from django.views import View as DjangoView
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import FormView

from instructors import foreflight_export as ff
from instructors.decorators import (
    ground_instruction_required,
    instructor_or_safety_officer_required,
    instructor_required,
    syllabus_document_edit_required,
    syllabus_overview_required,
    training_record_action_required,
)
from instructors.forms import (
    BulkQualificationAssignForm,
    GroundInstructionForm,
    GroundLessonScoreFormSet,
    InstructionReportForm,
    LessonScoreSimpleFormSet,
    QualificationAssignForm,
    SyllabusDocumentForm,
)
from instructors.models import (
    SCORE_CHOICES,
    ClubQualificationType,
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    MemberQualification,
    StudentProgressSnapshot,
    SyllabusDocument,
    TrainingLesson,
    TrainingPhase,
)
from instructors.utils import (
    classify_logbook_flight_minutes,
    get_flight_summary_for_member,
    get_logbook_glider_time_summary,
    get_student_lesson_max_scores,
    has_logbook_instructor_context,
    lock_student_progress_snapshot,
    send_instruction_report_email,
    update_student_progress_snapshot,
)
from knowledgetest.forms import TestBuilderForm
from knowledgetest.models import (
    Question,
    QuestionCategory,
    WrittenTestAssignment,
    WrittenTestTemplate,
    WrittenTestTemplateQuestion,
)
from knowledgetest.views import (
    VIEW_RECENT_TESTS,
    _has_written_test_capability,
    get_presets,
)
from logsheet.eligibility import get_eligibility_context
from logsheet.models import Flight, Towplane
from logsheet.utils.finalization_email import html_to_text_preserve_links
from logsheet.utils.tow_logbook import get_tow_logbook_data
from members.authorization import (
    has_qualification_assignment_access,
    has_training_record_access,
)
from members.decorators import active_member_required
from members.models import Member
from utils.csv import sanitize_csv_cell as _sanitize_csv_cell
from utils.url_helpers import build_absolute_url

try:
    from notifications.models import Notification
except ImportError:
    # Notifications app may be optional in some deployments; if it's not
    # available, fall back to None and make notification-related code
    # guarded by checks for Notification is not None.
    Notification = None

# The only score values that can be ranked as the "Max" score in training grids.
# Derived from the model choices so this stays in sync with SCORE_CHOICES
# (currently "1"–"4" and "!"). Out-of-scale values (e.g. a legacy "5" from
# an older scoring scale) must never win the Max cell. The template has a
# defensive fallback that renders unexpected values as escaped text rather
# than silently displaying them as blank. This constraint ensures only valid
# scores compete for the Max ranking (see Issue #1001).
VALID_SCORE_VALUES = frozenset(value for value, _label in SCORE_CHOICES)


@active_member_required
@require_POST
def logbook_loading(request):
    # Redirect to logbook with show_all_years=1
    member_id = request.POST.get("member_id")
    if member_id and member_id.isdigit():
        target_url = (
            reverse("instructors:member_logbook_member", args=[int(member_id)])
            + "?show_all_years=1"
        )
    else:
        target_url = reverse("instructors:member_logbook") + "?show_all_years=1"
    return render(
        request, "instructors/logbook_loading.html", {"target_url": target_url}
    )


####################################################
# public_syllabus_overview
#
# Renders a grouped view of all training phases and associated
# syllabus documents ('header', 'materials') for public access.
# No login required.
#
# Context:
# - phases: Queryset of TrainingPhase with prefetch 'lessons'.
# - header: SyllabusDocument with slug 'header'.
# - materials: SyllabusDocument with slug 'materials'.
####################################################


# Training Syllabus links available to the public, no instructor login required.


def public_syllabus_overview(request):
    phases = TrainingPhase.objects.prefetch_related("lessons").all()
    header = SyllabusDocument.objects.filter(slug="header").first()
    materials = SyllabusDocument.objects.filter(slug="materials").first()

    return render(
        request,
        "instructors/syllabus_grouped.html",
        {
            "phases": phases,
            "header": header,
            "materials": materials,
            "public": True,
        },
    )


####################################################
# public_syllabus_detail
#
# Displays detailed HTML content for a single lesson identified
# by its code. Accessible without authentication.
#
# Parameters:
# - code: TrainingLesson.code
#
# Context:
# - lesson: Retrieved TrainingLesson instance.
# - public: True flag for template logic.
####################################################


def public_syllabus_detail(request, code):
    lesson = get_object_or_404(TrainingLesson, code=code)
    # Get all lessons ordered by sort_key (natural sort order)
    lessons = list(TrainingLesson.objects.order_by("sort_key"))
    idx = next((i for i, lesson in enumerate(lessons) if lesson.code == code), None)
    prev_lesson = lessons[idx - 1] if idx is not None and idx > 0 else None
    next_lesson = (
        lessons[idx + 1] if idx is not None and idx < len(lessons) - 1 else None
    )
    return render(
        request,
        "instructors/syllabus_detail.html",
        {
            "lesson": lesson,
            "public": True,
            "prev_lesson": prev_lesson,
            "next_lesson": next_lesson,
        },
    )


####################################################
# instructors_home
#
# Dashboard landing page for instructors.
# Requires instructor login.
####################################################


@instructor_required
def instructors_home(request):
    return render(request, "instructors/instructors_home.html")


####################################################
# syllabus_overview
#
# Lists all TrainingLesson entries in code order.
# For authenticated instructors.
####################################################


@instructor_required
def syllabus_overview(request):
    lessons = TrainingLesson.objects.all().order_by("sort_key")
    return render(request, "instructors/syllabus_overview.html", {"lessons": lessons})


####################################################
# syllabus_overview_grouped
#
# Grouped syllabus view by phase, includes header/materials.
# For authenticated instructors.
####################################################


@syllabus_overview_required
def syllabus_overview_grouped(request):
    phases = TrainingPhase.objects.prefetch_related("lessons").all()
    header = SyllabusDocument.objects.filter(slug="header").first()
    materials = SyllabusDocument.objects.filter(slug="materials").first()

    return render(
        request,
        "instructors/syllabus_grouped.html",
        {
            "phases": phases,
            "header": header,
            "materials": materials,
            "can_view_training": has_training_record_access(request.user),
            "can_edit_training_lessons": request.user.is_staff
            and request.user.has_perm("instructors.change_traininglesson"),
        },
    )


####################################################
# syllabus_detail
#
# Shows HTML content for a specific lesson code.
# Accessible to instructors only.
####################################################


@instructor_required
def syllabus_detail(request, code):
    lesson = get_object_or_404(TrainingLesson, code=code)
    return render(request, "instructors/syllabus_detail.html", {"lesson": lesson})


def _report_version(report):
    """The value the report form carries to say which saved text it shows."""
    return report.updated_at.isoformat() if report and report.pk else ""


@transaction.atomic
def _save_report_form_unless_stale(report_form, loaded_version):
    """Save the form, unless the report changed after the form was opened.

    ``loaded_version`` is the ``_report_version`` the form was rendered with
    ("" for a report that did not exist yet). The stored row is locked and
    compared before saving, so a change made in between (a written-test
    result appended by ``knowledgetest``, or the same report saved from
    another tab) is not overwritten: the stored report is returned and
    nothing is saved. Returns ``None`` when the form was saved. A stored
    report that already holds exactly what the form submits is not a
    conflict, so pressing Save twice saves twice, as it did before. A
    request without the value (``None``) is saved unchecked.
    """
    if loaded_version is not None:
        draft = report_form.instance
        stored = (
            InstructionReport.objects.select_for_update()
            .filter(
                student=draft.student,
                instructor=draft.instructor,
                report_date=draft.report_date,
            )
            .first()
        )
        if (
            stored is not None
            and _report_version(stored) != loaded_version
            and (
                stored.report_text != report_form.cleaned_data["report_text"]
                or stored.simulator != report_form.cleaned_data["simulator"]
            )
        ):
            return stored
    report_form.save()
    return None


####################################################
# fill_instruction_report
#
# GET: Presents a form for an existing or new InstructionReport
#       for a student on a given date.
# POST: Validates and saves report and associated LessonScores.
#       With form_type=qualification ("Add Qualification Only") it assigns
#       the posted qualification instead and saves no report.
#
# Parameters:
# - student_id: Member PK of the student.
# - report_date: String YYYY-MM-DD.
#
# Template: instructors/fill_instruction_report.html
####################################################


@training_record_action_required
def fill_instruction_report(request, student_id, report_date):
    try:
        report_date = datetime.strptime(report_date, "%Y-%m-%d").date()
    except ValueError:
        return HttpResponseBadRequest("Invalid report date format.")

    student = get_object_or_404(Member, pk=student_id)
    instructor = request.user

    # 1) On GET: only retrieve, do NOT create a stub
    try:
        report = InstructionReport.objects.get(
            student=student, instructor=instructor, report_date=report_date
        )
        is_existing_report = True
    except InstructionReport.DoesNotExist:
        report = None
        is_existing_report = False

    if report_date > now().date():
        return HttpResponseBadRequest("Report date cannot be in the future.")

    lessons = TrainingLesson.objects.all().order_by("sort_key")

    # What the form says it was opened on; see _save_report_form_unless_stale.
    report_version = request.POST.get("report_version", _report_version(report))
    changed_report = None
    qualification_not_saved = False

    # "Add Qualification Only" posts the qualification card by itself, with
    # form_type=qualification: it assigns the qualification and files no
    # report. When the card is invalid the page is built as for a GET, so the
    # report form shows the stored report and not an empty one.
    qualification_only = (
        request.method == "POST" and request.POST.get("form_type") == "qualification"
    )
    can_assign_qualification = has_qualification_assignment_access(request.user)
    submitted_qualification_form = None
    if qualification_only:
        if not can_assign_qualification:
            raise PermissionDenied("Qualification assignment access is required.")
        submitted_qualification_form = QualificationAssignForm(
            request.POST, instructor=request.user, student=student
        )
        if submitted_qualification_form.is_valid():
            submitted_qualification_form.save()
            messages.success(request, "Qualification assigned successfully.")
            return redirect(
                "instructors:fill_instruction_report",
                student_id=student.id,
                report_date=report_date.isoformat(),
            )
        messages.error(request, "Please correct the qualification form errors.")

    if request.method == "POST" and not qualification_only:
        # Track if this is an update to an existing report
        if request.POST.get("qual_qualification") and not can_assign_qualification:
            raise PermissionDenied("Qualification assignment access is required.")
        is_update = is_existing_report
        new_qualification = None  # Track newly awarded qualification

        # 2) Now *create* if it didn't exist
        if report is None:
            report = InstructionReport(
                student=student, instructor=instructor, report_date=report_date
            )

        report_form = InstructionReportForm(request.POST, instance=report)
        formset = LessonScoreSimpleFormSet(request.POST)

        forms_valid = report_form.is_valid() and formset.is_valid()
        if forms_valid:
            # The report, its scores and the snapshot refresh are one unit:
            # if any of them fails, none is kept, so a retry starts clean.
            # The lock is taken first so that two instructors recording the
            # same student take turns (Issue #1257). The e-mail further down
            # stays outside the transaction.
            with transaction.atomic():
                lock_student_progress_snapshot(student)

                # save the InstructionReport (new or existing), unless it
                # changed after this form was opened
                changed_report = _save_report_form_unless_stale(
                    report_form, request.POST.get("report_version")
                )
                if changed_report is None:
                    report = report_form.instance

                    # clear & recreate the LessonScores
                    LessonScore.objects.filter(report=report).delete()
                    for form in formset.cleaned_data:
                        lesson = form.get("lesson")
                        score = form.get("score")
                        if lesson and score:
                            LessonScore.objects.create(
                                report=report, lesson=lesson, score=score
                            )

                    # Refresh the progress snapshot now that the scores are
                    # final, inside the transaction, so that a failure here
                    # keeps none of the save. The receivers in
                    # instructors.signals recompute it once more after the
                    # commit (Issue #1335), to the same values.
                    update_student_progress_snapshot(student)

        if changed_report is not None:
            # Nothing was saved. The page is shown again with the
            # instructor's text and scores still in it, next to what is
            # stored now; saving from that page is then their decision.
            # The page itself explains (see the template); the qualification
            # card is the one part of the form that comes back empty.
            report_version = _report_version(changed_report)
            qualification_not_saved = bool(request.POST.get("qual_qualification"))
        elif forms_valid:
            # Check if qualification data was included and process it
            qual_qualification_id = request.POST.get("qual_qualification")
            if qual_qualification_id and student:
                try:
                    qualification = ClubQualificationType.objects.get(
                        pk=qual_qualification_id
                    )
                    is_qualified = request.POST.get("qual_is_qualified") == "on"
                    date_awarded = request.POST.get("qual_date_awarded") or None
                    expiration_date = request.POST.get("qual_expiration_date") or None
                    notes = request.POST.get("qual_notes", "")

                    # Parse dates if provided
                    if date_awarded:
                        try:
                            date_awarded = datetime.strptime(
                                date_awarded, "%Y-%m-%d"
                            ).date()
                        except ValueError:
                            date_awarded = None
                    if expiration_date:
                        try:
                            expiration_date = datetime.strptime(
                                expiration_date, "%Y-%m-%d"
                            ).date()
                        except ValueError:
                            expiration_date = None

                    # Create or update qualification
                    # First, check if there's an existing record and if it's currently unqualified
                    was_previously_qualified = False
                    try:
                        existing = MemberQualification.objects.get(
                            member=student, qualification=qualification
                        )
                        was_previously_qualified = existing.is_qualified
                    except MemberQualification.DoesNotExist:
                        # No existing qualification found; will create a new one below
                        pass

                    mq, created = MemberQualification.objects.update_or_create(
                        member=student,
                        qualification=qualification,
                        defaults={
                            "is_qualified": is_qualified,
                            "instructor": request.user,
                            "date_awarded": date_awarded,
                            "expiration_date": expiration_date,
                            "notes": notes,
                        },
                    )
                    # Track the qualification for email notification
                    # Include if newly created OR if updated from unqualified to qualified
                    newly_qualified = (created and is_qualified) or (
                        not created and is_qualified and not was_previously_qualified
                    )
                    if newly_qualified:
                        new_qualification = mq
                    messages.success(
                        request,
                        "Flight instruction and qualification saved successfully.",
                    )
                except ClubQualificationType.DoesNotExist:
                    messages.warning(
                        request,
                        "Flight instruction saved, but qualification assignment failed.",
                    )
            else:
                messages.success(request, "Flight instruction logged successfully.")

            # Send instruction report email to student (and CC instructors if configured)
            new_qualifications = [new_qualification] if new_qualification else None
            email_sent = send_instruction_report_email(
                report,
                is_update=is_update,
                new_qualifications=new_qualifications,
            )
            if not email_sent:
                messages.warning(
                    request,
                    "Instruction report saved, but email could not be sent to student.",
                )

            return redirect(
                "instructors:member_instruction_record", member_id=student.id
            )
        else:
            messages.error(
                request,
                "There were errors in the form. Please review and correct them.",
            )
    else:
        # GET, or an invalid "Add Qualification Only" post: build the
        # form/formset from the stored report (report may be None)
        report_form = InstructionReportForm(instance=report)
        existing_scores = (
            dict(report.lesson_scores.values_list("lesson_id", "score"))
            if report
            else {}
        )
        initial_data = []
        for lesson in lessons:
            initial_data.append(
                {"lesson": lesson.id, "score": existing_scores.get(lesson.id, "")}
            )

        formset = LessonScoreSimpleFormSet(initial=initial_data)

    # Calculate max scores for each lesson for this student
    score_maxima = get_student_lesson_max_scores(student)
    max_scores = [score_maxima.get(lesson.id, "") for lesson in lessons]

    form_rows = list(zip(formset.forms, lessons, max_scores))

    # Get existing qualifications and create qualification form
    existing_qualifications = (
        MemberQualification.objects.filter(
            member=student,
            qualification__is_obsolete=False,
        )
        .select_related("qualification")
        .order_by("-date_awarded")
    )
    # Without assignment access there is no form, and the template then leaves
    # out the qualification card and the "Add Qualification Only" button.
    qualification_form = None
    if can_assign_qualification:
        qualification_form = submitted_qualification_form or QualificationAssignForm(
            instructor=request.user, student=student
        )

    # Get all qualifications for the dropdown
    all_qualifications = ClubQualificationType.objects.filter(
        is_obsolete=False
    ).order_by("name")

    return render(
        request,
        "instructors/fill_instruction_report.html",
        {
            "student": student,
            "report_form": report_form,
            "report_version": report_version,
            "changed_report": changed_report,
            "qualification_not_saved": qualification_not_saved,
            "formset": formset,
            "form_rows": form_rows,
            "report_date": report_date,
            "existing_qualifications": existing_qualifications,
            "qualification_form": qualification_form,
            "all_qualifications": all_qualifications,
        },
    )


####################################################
# select_instruction_date
#
# Displays dates of recent flights (last 30 days) for selecting
# an instruction report to fill. Requires active member status.
####################################################


@active_member_required
def select_instruction_date(request, student_id):
    instructor = request.user
    student = get_object_or_404(Member, pk=student_id)
    today = timezone.now().date()
    cutoff = today - timedelta(days=30)  # ✨ Only show flights in last 30 days

    recent_flights = Flight.objects.filter(
        instructor=instructor,
        pilot=student,
        logsheet__log_date__gte=cutoff,  # 💥 date filtering here
        logsheet__log_date__lte=today,
    ).select_related("logsheet")

    # Group by date
    flights_by_date = defaultdict(list)
    for flight in recent_flights:
        flights_by_date[flight.logsheet.log_date].append(flight)

    sorted_dates = sorted(flights_by_date.items(), reverse=True)

    context = {
        "student": student,
        "flights_by_date": sorted_dates,
        "today": today,
    }
    return render(request, "instructors/select_instruction_date.html", context)


# instructors/views.py (continued)

####################################################
# get_instructor_initials
#
# Utility function to derive two-letter uppercase initials
# from a Member's first and last names. Returns '??' if
# either name part is missing.
#
# Parameters:
# - member: Member instance
#
# Returns:
# - String of two uppercase letters or '??'
####################################################


def get_instructor_initials(member):
    # Remove suffixes from last name (e.g., Jr, Sr, III)
    suffixes = {"jr", "sr", "ii", "iii", "iv", "v"}
    first = member.first_name.split()[0] if member.first_name else ""
    last_parts = member.last_name.split() if member.last_name else []
    last = ""
    for part in last_parts:
        if part.lower().strip(".,") not in suffixes:
            last = part
            break
    if first and last:
        initials = f"{first[0]}{last[0]}"
    else:
        initials = "??"
    return initials.upper()


####################################################
# member_training_grid
#
# Displays a grid of lesson progress for a given student,
# combining flight-based InstructionReport data and ground
# instruction sessions into a unified training grid.
#
# Requires the requester to be the student or an instructor.
#
# Parameters:
# - request: HttpRequest
# - member_id: PK of the student Member
#
# Context:
# - member: Member instance whose grid is shown
# - lesson_data: List of dicts with 'label', 'phase', 'scores',
#   'max_score', 'lesson_id', 'num_flights'
# - report_dates: Ordered list of dates for grid columns
# - column_metadata: List of dicts with 'date', 'initials', 'days_ago'
####################################################


@active_member_required
def member_training_grid(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    # Fetch all reports and prefetch lesson scores and instructors
    reports = (
        InstructionReport.objects.filter(student=member)
        .order_by("report_date", "id")
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
    )
    if request.user != member and not has_training_record_access(request.user):
        raise PermissionDenied

    # Keep one grid column per saved report and add a pending column for
    # any flight instructor/date pair that does not yet have a report.
    report_entries = list(reports)
    lessons = TrainingLesson.objects.all().order_by("sort_key")

    def score_rank(score):
        if score and score.isdigit() and score in VALID_SCORE_VALUES:
            return (2, int(score))
        if score == "!":
            return (1, 0)
        if score:
            return (0, 1)
        return (0, 0)

    def pick_best_score(current_score, candidate_score):
        if score_rank(candidate_score) > score_rank(current_score):
            return candidate_score
        return current_score

    # Build lookup for report scores by (lesson_id, report_id)
    scores_lookup = {
        (sc.lesson_id, rep.id): sc.score
        for rep in report_entries
        for sc in rep.lesson_scores.all()
    }

    # Build lookup for ground scores by (lesson_id, date, instructor_id),
    # keeping best score when multiple ground sessions exist on the same day.
    ground_scores_lookup = defaultdict(str)
    ground_sessions = (
        GroundInstruction.objects.filter(student=member)
        .select_related("instructor")
        .prefetch_related("lesson_scores")
        .order_by("date", "id")
    )
    for session in ground_sessions:
        for score in session.lesson_scores.all():
            key = (score.lesson_id, session.date, session.instructor_id)
            ground_scores_lookup[key] = pick_best_score(
                ground_scores_lookup[key], score.score
            )

    today = now().date()
    pending_cutoff = today - timedelta(days=30)

    report_entries_by_date = defaultdict(list)
    existing_report_keys = set()
    for report in report_entries:
        report_entries_by_date[report.report_date].append(report)
        existing_report_keys.add((report.report_date, report.instructor_id))

    # Build pending columns from distinct instructor/date flight pairs, bounded to
    # a recent window to avoid scanning/loading a student's full flight history.
    pending_candidate_pairs = (
        Flight.objects.filter(pilot=member, instructor__isnull=False)
        .filter(logsheet__log_date__gte=pending_cutoff, logsheet__log_date__lte=today)
        .values_list("logsheet__log_date", "instructor_id")
        .distinct()
        .order_by("logsheet__log_date", "instructor_id")
    )

    pending_entries_by_date = defaultdict(list)
    pending_instructor_ids = set()

    for report_date, instructor_id in pending_candidate_pairs:
        pending_key = (report_date, instructor_id)
        if pending_key in existing_report_keys:
            continue

        pending_instructor_ids.add(instructor_id)
        pending_entries_by_date[report_date].append(
            {
                "date": report_date,
                "instructor_id": instructor_id,
                "is_pending": True,
                "report_id": None,
            }
        )

    pending_instructors_by_id = Member.objects.filter(
        id__in=pending_instructor_ids
    ).in_bulk()
    for report_date, pending_entries in pending_entries_by_date.items():
        resolved_entries = []
        for entry in pending_entries:
            instructor = pending_instructors_by_id.get(entry["instructor_id"])
            if not instructor:
                continue
            resolved_entries.append(
                {
                    "date": report_date,
                    "instructor": instructor,
                    "instructor_id": entry["instructor_id"],
                    "is_pending": True,
                    "report_id": None,
                }
            )
        pending_entries_by_date[report_date] = resolved_entries

    # Add non-flight ground-only instructor/date pairs as first-class columns.
    # If a report or pending column already exists for the same pair, reuse it
    # and let ground scores populate lesson cells for that column.
    # Precompute pending keys once (avoid O(n*m) recomputation per ground session).
    pending_key_set = {
        (entry["date"], entry["instructor_id"])
        for entries in pending_entries_by_date.values()
        for entry in entries
    }

    ground_entries_by_date = defaultdict(list)
    ground_column_keys = set()
    for session in ground_sessions:
        column_key = (session.date, session.instructor_id)
        if column_key in existing_report_keys:
            continue
        if column_key in pending_key_set:
            continue
        if column_key in ground_column_keys:
            continue

        ground_entries_by_date[session.date].append(
            {
                "date": session.date,
                "instructor": session.instructor,
                "instructor_id": session.instructor_id,
                "is_pending": False,
                "report_id": None,
                "is_ground_only": True,
            }
        )
        ground_column_keys.add(column_key)

    column_entries = []
    all_column_dates = sorted(
        set(report_entries_by_date)
        | set(pending_entries_by_date)
        | set(ground_entries_by_date)
    )
    for report_date in all_column_dates:
        for report in report_entries_by_date.get(report_date, []):
            column_entries.append(
                {
                    "date": report.report_date,
                    "instructor": report.instructor,
                    "instructor_id": report.instructor_id,
                    "is_pending": False,
                    "report_id": report.id,
                }
            )

        pending_columns = sorted(
            pending_entries_by_date.get(report_date, []),
            key=lambda entry: (
                str(entry["instructor"].full_display_name or ""),
                entry["instructor_id"],
            ),
        )
        column_entries.extend(pending_columns)

        ground_columns = sorted(
            ground_entries_by_date.get(report_date, []),
            key=lambda entry: (
                str(entry["instructor"].full_display_name or ""),
                entry["instructor_id"],
            ),
        )
        column_entries.extend(ground_columns)

    report_dates = [entry["date"] for entry in column_entries]

    # Fetch only flights needed for currently rendered columns and tooltip counts.
    column_dates = {entry["date"] for entry in column_entries}
    column_instructor_ids = {entry["instructor_id"] for entry in column_entries}
    flights = (
        Flight.objects.filter(pilot=member, instructor__isnull=False)
        .filter(
            logsheet__log_date__in=column_dates,
            instructor_id__in=column_instructor_ids,
        )
        .select_related("logsheet", "instructor")
        .order_by("logsheet__log_date", "id")
    )
    flights_by_date_instructor = defaultdict(lambda: defaultdict(list))
    for f in flights:
        flights_by_date_instructor[f.logsheet.log_date][f.instructor_id].append(f)

    # Compose instructor initials/name per report column.
    def get_column_meta(column_entry):
        d = column_entry["date"]
        instructor = column_entry["instructor"]

        return {
            "initials": get_instructor_initials(instructor),
            "full_name": str(instructor.full_display_name or ""),
            "days_ago": (today - d).days,
            "instructor_id": column_entry["instructor_id"],
            "is_pending": column_entry["is_pending"],
        }

    # Compose grid rows per lesson
    lesson_data = []
    for lesson in lessons:
        row = {
            "label": f"{lesson.code} – {lesson.title}",
            "phase": lesson.phase.name if lesson.phase else "Other",
            "scores": [],
            "max_score": "",
            "lesson_id": lesson.id,
            "code": lesson.code,
        }
        max_score_value = ""
        for column_entry in column_entries:
            score = ""
            if column_entry["report_id"] is not None:
                score = scores_lookup.get((lesson.id, column_entry["report_id"]), "")
            # Fall back to ground scores for report/pending columns that
            # share the same (date, instructor) as a ground session but have
            # no matching report lesson-score key.
            if not score:
                score = ground_scores_lookup.get(
                    (lesson.id, column_entry["date"], column_entry["instructor_id"]),
                    "",
                )

            max_score_value = pick_best_score(max_score_value, score)
            info = get_column_meta(column_entry)
            tooltip = f"{info['full_name']} – {info['days_ago']} days ago"
            if info["is_pending"]:
                tooltip = f"Pending report: {tooltip}"
            row["scores"].append(
                {
                    "score": score,
                    "tooltip": tooltip,
                    "is_pending": info["is_pending"],
                }
            )
        row["max_score"] = max_score_value
        lesson_data.append(row)

    # Build column metadata for template headers using unified column metadata.
    column_metadata = []
    for column_entry in column_entries:
        d = column_entry["date"]
        meta = get_column_meta(column_entry)

        # Count/display flights for the instructor represented in this column.
        instructor_id = meta["instructor_id"]
        flights_for_instructor = flights_by_date_instructor.get(d, {}).get(
            instructor_id, []
        )

        num_flights = len(flights_for_instructor)

        # Build tooltip string with flights for this specific instructor
        tooltip_lines = [f"{num_flights} flight{'s' if num_flights != 1 else ''}"]
        if meta["is_pending"]:
            tooltip_lines.append("Pending report")
        for f in flights_for_instructor:
            tow = (
                f.release_altitude
                if hasattr(f, "release_altitude") and f.release_altitude
                else None
            )
            duration = f.duration if hasattr(f, "duration") and f.duration else None
            tow_str = f"{tow:,}" if tow else "?"
            # Format duration as H:MM
            if duration:
                total_seconds = int(duration.total_seconds())
                hours = total_seconds // 3600
                minutes = (total_seconds % 3600) // 60
                duration_str = f"{hours}:{minutes:02d}"
            else:
                duration_str = "?"
            tooltip_lines.append(f"{tow_str} feet, {duration_str}")
        flights_tooltip = "\n".join(tooltip_lines)

        column_metadata.append(
            {
                "date": d,
                "initials": meta["initials"],
                "days_ago": meta["days_ago"],
                "instructor_name": meta["full_name"],
                "num_flights": num_flights,
                "flights_tooltip": flights_tooltip,
                "is_pending": meta["is_pending"],
            }
        )

    return render(
        request,
        "shared/training_grid.html",
        {
            "member": member,
            "lesson_data": lesson_data,
            "report_dates": report_dates,
            "column_metadata": column_metadata,
        },
    )


####################################################
# log_ground_instruction
#
# Presents a form to record a ground instruction session and its scores,
# then saves the session and associated lesson scores.
#
# GET: Shows blank formset for each lesson.
# POST: Validates and saves GroundInstruction and GroundLessonScore.
#
# Context:
# - form: GroundInstructionForm
# - formset: GroundLessonScoreFormSet
# - form_rows: paired list of (form, lesson) tuples for rendering
# - student: Member instance (or None)
####################################################


@ground_instruction_required
def log_ground_instruction(request):
    # Accept either 'student' or 'student_id' as the query parameter for
    # compatibility with multiple templates/links in the codebase.
    can_assign_qualification = has_qualification_assignment_access(request.user)
    student_id = request.GET.get("student") or request.GET.get("student_id")
    student = get_object_or_404(Member, pk=student_id) if student_id else None
    lessons = TrainingLesson.objects.all().order_by("sort_key")

    if request.method == "POST":
        form_type = request.POST.get("form_type")
        if (
            form_type == "qualification" or request.POST.get("qual_qualification")
        ) and not can_assign_qualification:
            raise PermissionDenied

        if form_type == "qualification" and student:
            # Handle qualification assignment
            qualification_form = QualificationAssignForm(
                request.POST, instructor=request.user, student=student
            )
            if qualification_form.is_valid():
                qualification_form.save()
                messages.success(request, "Qualification assigned successfully.")
                # Build redirect URL safely with validated student ID
                redirect_url = reverse("instructors:log_ground_instruction")
                return redirect(f"{redirect_url}?student={student.id}")
            else:
                messages.error(request, "Please correct the qualification form errors.")
            # Initialize ground instruction forms for re-rendering
            form = GroundInstructionForm()
            initial = [{"lesson": lesson.id} for lesson in lessons]
            formset = GroundLessonScoreFormSet(initial=initial)
        else:
            # Handle ground instruction logging
            form = GroundInstructionForm(request.POST)
            formset = GroundLessonScoreFormSet(request.POST)
            formset.total_form_count()  # ensures management form counts
            qualification_form = (
                QualificationAssignForm(instructor=request.user, student=student)
                if student
                else None
            )

            if form.is_valid() and formset.is_valid():
                session = form.save(commit=False)
                session.instructor = request.user
                session.student = student
                # The session, its scores and the snapshot refresh are one
                # unit: if any of them fails, none is kept, so submitting the
                # form again cannot record the session twice. The lock is
                # taken first so that two instructors recording the same
                # student take turns (Issue #1257).
                with transaction.atomic():
                    if student:
                        lock_student_progress_snapshot(student)
                    session.save()
                    # Create scores for each submitted lesson
                    for entry in formset.cleaned_data:
                        lid = entry.get("lesson")
                        sc = entry.get("score")
                        if lid and sc:
                            lesson = TrainingLesson.objects.get(pk=lid)
                            GroundLessonScore.objects.create(
                                session=session, lesson=lesson, score=sc
                            )

                    # Refresh the progress snapshot now that the scores
                    # exist, inside the transaction. The receivers in
                    # instructors.signals recompute it once more after the
                    # commit (Issue #1335), to the same values.
                    if student:
                        update_student_progress_snapshot(student)

                # Check if qualification data was included and process it
                qual_qualification_id = request.POST.get("qual_qualification")
                if qual_qualification_id and student:
                    try:
                        qualification = ClubQualificationType.objects.get(
                            pk=qual_qualification_id
                        )
                        is_qualified = request.POST.get("qual_is_qualified") == "on"
                        date_awarded = request.POST.get("qual_date_awarded") or None
                        expiration_date = (
                            request.POST.get("qual_expiration_date") or None
                        )
                        notes = request.POST.get("qual_notes", "")

                        # Parse dates if provided
                        from datetime import datetime

                        if date_awarded:
                            try:
                                date_awarded = datetime.strptime(
                                    date_awarded, "%Y-%m-%d"
                                ).date()
                            except ValueError:
                                date_awarded = None
                        if expiration_date:
                            try:
                                expiration_date = datetime.strptime(
                                    expiration_date, "%Y-%m-%d"
                                ).date()
                            except ValueError:
                                expiration_date = None

                        # Create or update qualification
                        MemberQualification.objects.update_or_create(
                            member=student,
                            qualification=qualification,
                            defaults={
                                "is_qualified": is_qualified,
                                "instructor": request.user,
                                "date_awarded": date_awarded,
                                "expiration_date": expiration_date,
                                "notes": notes,
                            },
                        )
                        messages.success(
                            request,
                            "Ground instruction session and qualification saved successfully.",
                        )
                    except ClubQualificationType.DoesNotExist:
                        messages.warning(
                            request,
                            "Ground instruction saved, but qualification assignment failed.",
                        )
                else:
                    messages.success(
                        request, "Ground instruction session logged successfully."
                    )
                if student is not None and not has_training_record_access(request.user):
                    return redirect("members:member_view", member_id=student.id)
                if student is not None:
                    return redirect(
                        "instructors:member_instruction_record", member_id=student.id
                    )
                else:
                    messages.error(request, "No student selected.")
                    return redirect("instructors:log_ground_instruction")
            else:
                messages.error(request, "Please correct the errors below.")
    else:
        form = GroundInstructionForm()
        initial = [{"lesson": lesson.id} for lesson in lessons]
        formset = GroundLessonScoreFormSet(initial=initial)

    # Calculate max scores for each lesson if we have a student
    if student:
        score_maxima = get_student_lesson_max_scores(student)
        max_scores = [score_maxima.get(lesson.id, "") for lesson in lessons]
    else:
        max_scores = [""] * len(lessons)

    # Get existing qualifications and create qualification form
    existing_qualifications = []
    qualification_form = None
    if student:
        existing_qualifications = (
            MemberQualification.objects.filter(
                member=student,
                qualification__is_obsolete=False,
            )
            .select_related("qualification")
            .order_by("-date_awarded")
        )
        qualification_form = QualificationAssignForm(
            instructor=request.user, student=student
        )

    # Get all qualifications for the dropdown
    all_qualifications = ClubQualificationType.objects.filter(
        is_obsolete=False
    ).order_by("name")

    form_rows = list(zip(formset.forms, lessons, max_scores))
    return render(
        request,
        "instructors/log_ground_instruction.html",
        {
            "form": form,
            "formset": formset,
            "form_rows": form_rows,
            "student": student,
            "existing_qualifications": existing_qualifications,
            "qualification_form": qualification_form,
            "all_qualifications": all_qualifications,
            "can_assign_qualification": can_assign_qualification,
        },
    )


####################################################
# is_instructor
#
# Test function to determine if a user has instructor privileges.
# Used with @user_passes_test for view access control.
#
# Parameters:
# - user: Django User instance
#
# Returns:
# - Boolean: True if authenticated and user.instructor flag is set
####################################################


def is_instructor(user):
    return has_qualification_assignment_access(user)


####################################################
# assign_qualification_modal
#
# HTMX endpoint for qualification assignment modal.
# Accessible only to active members who are instructors.
#
# URL Parameters:
# - member_id: PK of the Member to assign qualification
#
# POST Behavior:
# - Validates QualificationAssignForm with instructor and student context
# - Returns success template with updated qualifications on success
# - Returns form template with errors on validation failure
#
# GET Behavior:
# - Instantiates empty form prepopulated with instructor and student
# - Returns form partial template for modal content
#
# Templates:
# - GET: instructors/_qualification_form_partial.html
# - POST success: instructors/_qualification_success.html
# - POST error: instructors/_qualification_form_partial.html (with errors)
####################################################


@active_member_required
@user_passes_test(is_instructor)
def assign_qualification_modal(request, member_id):
    """
    HTMX endpoint for qualification assignment modal.
    GET: Returns form partial for modal content
    POST: Processes form and returns success/error content
    """
    student = get_object_or_404(Member, pk=member_id)

    if request.method == "POST":
        form = QualificationAssignForm(
            request.POST, instructor=request.user, student=student
        )
        if form.is_valid():
            qualification = form.save()
            return render(
                request,
                "instructors/_qualification_success.html",
                {
                    "member": student,
                    "qualification": qualification,
                },
            )
        # If form has errors, fall through to return form with errors
    else:
        form = QualificationAssignForm(instructor=request.user, student=student)

    # Get all qualifications for the dropdown
    all_qualifications = ClubQualificationType.objects.filter(
        is_obsolete=False
    ).order_by("name")

    return render(
        request,
        "instructors/_qualification_form_partial.html",
        {
            "form": form,
            "member": student,
            "all_qualifications": all_qualifications,
        },
    )


####################################################
# progress_dashboard
#
# Renders the instructor dashboard showing two sections:
#  - Active student and transition pilots
#  - Active rated pilots
#
# The view fetches snapshots of precomputed progress, combining
# solo and checkride percentages and session counts.
# Also lists any pending reports in the last 30 days.
#
# Context:
# - pending_reports: List of dicts with 'pilot', 'date', 'flight_count', 'report_url'
# - students_data: List of dicts with per-student 'solo_pct', 'rating_pct', 'sessions', 'solo_url', 'checkride_url'
# - rated_data: Same as students_data but for rated members
####################################################


@instructor_required
def progress_dashboard(request):
    # ————————————————————————————————
    # 1) split “students” vs “rated” by glider_rating
    eligibility = get_eligibility_context()
    active_statuses = (
        set(eligibility["active_statuses"]) & eligibility["pilot_eligible_statuses"]
    )
    active_statuses.discard("Deceased")
    if not eligibility["visiting_enabled"]:
        active_statuses.discard(eligibility["visiting_status"])
    students_qs = (
        Member.objects.filter(
            membership_status__in=active_statuses,
            glider_rating__in=["student", "transition"],
        )
        .annotate(
            last_flight=Max("flights_as_pilot__logsheet__log_date"),
        )
        .order_by("last_name")
    )

    rated_qs = (
        Member.objects.filter(membership_status__in=active_statuses)
        .exclude(glider_rating__in=["student", "transition"])
        .annotate(
            last_flight=Max("flights_as_pilot__logsheet__log_date"),
        )
        .order_by("last_name")
    )

    # ————————————————————————————————
    # 2) Bulk‐fetch all snapshots for those members
    member_ids = list(students_qs.values_list("pk", flat=True)) + list(
        rated_qs.values_list("pk", flat=True)
    )
    snapshots = StudentProgressSnapshot.objects.filter(
        student_id__in=member_ids
    ).select_related("student")
    snapshot_map = {snap.student_id: snap for snap in snapshots}

    # ————————————————————————————————
    # 3) Build context lists using the snapshots
    students_data = []
    for m in students_qs:
        snap = snapshot_map.get(m.pk)
        solo_pct = int((snap.solo_progress or 0.0) * 100) if snap else 0
        rating_pct = int((snap.checkride_progress or 0.0) * 100) if snap else 0
        sessions = snap.sessions if snap else 0

        students_data.append(
            {
                "member": m,
                "solo_pct": solo_pct,
                "rating_pct": rating_pct,
                "sessions": sessions,
                "solo_url": reverse("instructors:needed_for_solo", args=[m.pk]),
                "checkride_url": reverse(
                    "instructors:needed_for_checkride", args=[m.pk]
                ),
            }
        )

    rated_data = []
    for m in rated_qs:
        snap = snapshot_map.get(m.pk)
        solo_pct = int((snap.solo_progress or 0.0) * 100) if snap else 0
        rating_pct = int((snap.checkride_progress or 0.0) * 100) if snap else 0
        sessions = snap.sessions if snap else 0

        rated_data.append(
            {
                "member": m,
                "solo_pct": solo_pct,
                "rating_pct": rating_pct,
                "sessions": sessions,
            }
        )

    # ————————————————————————————————
    # 4) Pending reports with flight counts per pilot+date
    cutoff = date.today() - timedelta(days=30)
    flights_qs = Flight.objects.filter(
        instructor=request.user,
        logsheet__log_date__gte=cutoff,
        pilot__isnull=False,
        pilot__membership_status__in=active_statuses,
    ).select_related("pilot", "logsheet")

    # Count flights and collect one entry per pilot+date
    flight_counts: dict[tuple[int, date], int] = defaultdict(int)
    pilot_dates: dict[tuple[int, date], Member] = {}
    for f in flights_qs:
        key = (f.pilot_id, f.logsheet.log_date)
        flight_counts[key] += 1
        if f.pilot is not None:
            pilot_dates.setdefault(key, f.pilot)

    pending_reports = []
    for (pilot_id, report_date), count in flight_counts.items():
        pilot = pilot_dates[(pilot_id, report_date)]
        already = InstructionReport.objects.filter(
            student=pilot, instructor=request.user, report_date=report_date
        ).exists()
        if already:
            continue

        pending_reports.append(
            {
                "pilot": pilot,
                "date": report_date,
                "flight_count": count,
                "report_url": reverse(
                    "instructors:fill_instruction_report",
                    args=[pilot_id, report_date],
                ),
            }
        )

    # ————————————————————————————————
    return render(
        request,
        "instructors/progress_dashboard.html",
        {
            "pending_reports": pending_reports,
            "students_data": students_data,
            "rated_data": rated_data,
        },
    )


####################################################
# edit_syllabus_document
#
# Allows instructors to edit a SyllabusDocument identified by slug.
# GET: Shows form with existing content. POST: Saves updates.
#
# Context:
# - form: SyllabusDocumentForm instance
# - doc: SyllabusDocument instance
####################################################


@syllabus_document_edit_required
def edit_syllabus_document(request, slug):
    doc = get_object_or_404(SyllabusDocument, slug=slug)
    if request.method == "POST":
        form = SyllabusDocumentForm(request.POST, instance=doc)
        if form.is_valid():
            form.save()
            messages.success(request, "Syllabus document updated.")
            return redirect("instructors:syllabus_overview")
    else:
        form = SyllabusDocumentForm(instance=doc)

    return render(
        request,
        "instructors/edit_syllabus_document.html",
        {
            "form": form,
            "doc": doc,
        },
    )


####################################################
# member_instruction_record
#
# Displays a detailed timeline and summary of all instruction
# (flight reports and ground sessions) for a student.
# Includes flight summaries, chart data for progress over time,
# and blocks of session detail.
#
# Context:
# - member: Member instance
# - flights_summary: Output of get_flight_summary_for_member
# - report_blocks: List of dicts describing each session block
# - chart_dates, chart_solo, chart_rating, chart_anchors: Lists for charting
# - first_solo_str: Date string of first solo flight
# - *_json: JSON-encoded chart data for frontend JS
####################################################


@active_member_required
def member_instruction_record(request, member_id):
    """
    Displays a detailed timeline and summary of all instruction
    (flight reports and ground sessions) for a student.

    OPTIMIZED: Pre-fetches all data to avoid N+1 queries.
    Original version had 8+ queries per session (880+ queries for 110 sessions).
    Optimized version uses ~10 queries total regardless of session count.
    """
    # Fetch lesson metadata once and derive all mappings from it.
    lessons = list(TrainingLesson.objects.all())
    lesson_titles = {lesson.code: lesson.title for lesson in lessons}
    lesson_sort_keys = {lesson.code: lesson.sort_key for lesson in lessons}
    member = get_object_or_404(
        Member.objects.prefetch_related(
            "badges__badge", "memberqualification_set__qualification"
        ),
        pk=member_id,
    )
    if request.user != member and not has_training_record_access(request.user):
        raise PermissionDenied
    visible_qualifications = list(
        member.memberqualification_set.filter(
            is_qualified=True,
            qualification__is_obsolete=False,
        ).select_related("qualification")
    )

    # Flying summary by glider (uses aggregation, already efficient)
    flights_summary = get_flight_summary_for_member(member)

    # Pre-fetch all instruction reports and ground sessions with related data
    instruction_reports = list(
        InstructionReport.objects.filter(student=member)
        .order_by("-report_date")
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
    )

    ground_sessions = list(
        GroundInstruction.objects.filter(student=member)
        .order_by("-date")
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
    )

    # Precompute solo-required vs rating-required lesson IDs
    solo_ids = {L.id for L in lessons if L.is_required_for_solo()}
    rating_ids = {L.id for L in lessons if L.is_required_for_private()}
    total_solo = len(solo_ids) or 1
    total_rating = len(rating_ids) or 1

    # OPTIMIZATION: Fetch ALL lesson scores ONCE, then compute in Python
    # Get all flight lesson scores for this student
    all_flight_scores = list(
        LessonScore.objects.filter(report__student=member)
        .select_related("report")
        .values("lesson_id", "score", "report__report_date")
    )
    # Get all ground lesson scores for this student
    all_ground_scores = list(
        GroundLessonScore.objects.filter(session__student=member)
        .select_related("session")
        .values("lesson_id", "score", "session__date")
    )

    # Build sorted list of all sessions for chart
    sessions = []
    for r in instruction_reports:
        sessions.append({"date": r.report_date, "type": "flight"})
    for g in ground_sessions:
        sessions.append({"date": g.date, "type": "ground"})
    sessions.sort(key=lambda x: x["date"])

    # Find the date of first true "solo" (flight with no instructor)
    first_solo = (
        Flight.objects.filter(pilot=member, instructor__isnull=True)
        .order_by("logsheet__log_date")
        .values_list("logsheet__log_date", flat=True)
        .first()
    )
    first_solo_str = first_solo.strftime("%Y-%m-%d") if first_solo else ""

    # OPTIMIZATION: Pre-compute cumulative progress for ALL dates in Python
    def compute_cumulative_progress(target_date):
        """Compute solo and rating progress up to target_date using pre-fetched data."""
        # Solo standard: score 3 or 4
        flight_solo = {
            s["lesson_id"]
            for s in all_flight_scores
            if s["report__report_date"] <= target_date and s["score"] in ["3", "4"]
        }
        ground_solo = {
            s["lesson_id"]
            for s in all_ground_scores
            if s["session__date"] <= target_date and s["score"] in ["3", "4"]
        }
        solo_done = flight_solo | ground_solo

        # Rating standard: score 4 only
        flight_rating = {
            s["lesson_id"]
            for s in all_flight_scores
            if s["report__report_date"] <= target_date and s["score"] == "4"
        }
        ground_rating = {
            s["lesson_id"]
            for s in all_ground_scores
            if s["session__date"] <= target_date and s["score"] == "4"
        }
        rating_done = flight_rating | ground_rating

        solo_pct = int(len(solo_done & solo_ids) / total_solo * 100)
        rating_pct = int(len(rating_done & rating_ids) / total_rating * 100)

        return solo_done, rating_done, solo_pct, rating_pct

    # Build chart data
    chart_dates = []
    chart_solo = []
    chart_rating = []
    chart_anchors = []

    for sess in sessions:
        d = sess["date"]
        chart_dates.append(d.strftime("%Y-%m-%d"))
        chart_anchors.append(f"{sess['type']}-{d.strftime('%Y-%m-%d')}")
        _, _, solo_pct, rating_pct = compute_cumulative_progress(d)
        chart_solo.append(solo_pct)
        chart_rating.append(rating_pct)

    # OPTIMIZATION: Batch fetch flights for all report dates at once
    report_dates = [r.report_date for r in instruction_reports]
    all_flights = list(
        Flight.objects.filter(
            pilot=member, logsheet__log_date__in=report_dates
        ).select_related("logsheet", "glider", "instructor")
    )
    # Group flights by (instructor_id, date)
    flights_by_key = defaultdict(list)
    for f in all_flights:
        key = (f.instructor_id, f.logsheet.log_date)
        flights_by_key[key].append(f)

    # Build lesson lookup for missing lessons (computed once, used for all reports)
    lessons_by_id = {L.id: L for L in lessons}

    blocks = []
    today = timezone.now().date()

    # Flight-instruction reports
    for report in instruction_reports:
        d = report.report_date
        solo_done, rating_done, solo_pct, rating_pct = compute_cumulative_progress(d)

        # Only compute missing lessons (for display in alert) - cheap lookups now
        missing_solo = sorted(
            [
                lessons_by_id[lid]
                for lid in (solo_ids - solo_done)
                if lid in lessons_by_id
            ],
            key=lambda x: x.code,
        )
        missing_rating = sorted(
            [
                lessons_by_id[lid]
                for lid in (rating_ids - rating_done)
                if lid in lessons_by_id
            ],
            key=lambda x: x.code,
        )

        # Group lesson codes by score for this report (already prefetched)
        scores_by_code = defaultdict(list)
        for s in report.lesson_scores.all():
            scores_by_code[str(s.score)].append(s.lesson.code)

        # Get flights from pre-fetched data
        flight_key = (report.instructor_id, d)
        report_flights = flights_by_key.get(flight_key, [])

        blocks.append(
            {
                "type": "flight",
                "report": report,
                "days_ago": (today - d).days,
                "flights": report_flights,
                "scores_by_code": dict(scores_by_code),
                "solo_pct": solo_pct,
                "rating_pct": rating_pct,
                "missing_solo": missing_solo,
                "missing_rating": missing_rating,
            }
        )

    # Ground-instruction sessions
    for session in ground_sessions:
        d = session.date
        solo_done, rating_done, solo_pct, rating_pct = compute_cumulative_progress(d)

        missing_solo = sorted(
            [
                lessons_by_id[lid]
                for lid in (solo_ids - solo_done)
                if lid in lessons_by_id
            ],
            key=lambda x: x.code,
        )
        missing_rating = sorted(
            [
                lessons_by_id[lid]
                for lid in (rating_ids - rating_done)
                if lid in lessons_by_id
            ],
            key=lambda x: x.code,
        )

        # Group lesson codes by score for this ground session (already prefetched)
        scores_by_code = defaultdict(list)
        for s in session.lesson_scores.all():
            scores_by_code[str(s.score)].append(s.lesson.code)

        blocks.append(
            {
                "type": "ground",
                "report": session,
                "days_ago": (today - d).days,
                "flights": None,
                "scores_by_code": dict(scores_by_code),
                "solo_pct": solo_pct,
                "rating_pct": rating_pct,
                "missing_solo": missing_solo,
                "missing_rating": missing_rating,
            }
        )

    blocks.sort(
        key=lambda b: (
            b["report"].report_date if b["type"] == "flight" else b["report"].date
        ),
        reverse=True,
    )

    # Group blocks by date for template
    score_rank = {"!": 0, "1": 1, "2": 2, "3": 3, "4": 4}
    daily_blocks = OrderedDict()
    for block in blocks:
        date_key = (
            block["report"].report_date
            if block["type"] == "flight"
            else block["report"].date
        )
        if date_key not in daily_blocks:
            daily_blocks[date_key] = []
        daily_blocks[date_key].append(block)

    grouped_daily_blocks = []
    for day_date, blist in daily_blocks.items():
        # Aggregate and dedupe lesson coverage once per day.
        # If the same lesson is scored multiple times in a day, keep the best score.
        best_score_by_lesson = {}
        for block in blist:
            for score, lesson_codes in block["scores_by_code"].items():
                current_rank = score_rank.get(str(score), -1)
                for lesson_code in lesson_codes:
                    existing_score = best_score_by_lesson.get(lesson_code)
                    existing_rank = score_rank.get(str(existing_score), -1)
                    if existing_score is None or current_rank > existing_rank:
                        best_score_by_lesson[lesson_code] = str(score)

        score_to_lessons = defaultdict(list)
        for lesson_code, lesson_score in best_score_by_lesson.items():
            score_to_lessons[lesson_score].append(
                {
                    "code": lesson_code,
                    "title": lesson_titles.get(lesson_code, ""),
                }
            )

        daily_score_groups = []
        for score in ["1", "2", "3", "4", "!"]:
            lessons_for_score = sorted(
                score_to_lessons.get(score, []),
                key=lambda lesson: (
                    lesson_sort_keys.get(lesson["code"], lesson["code"]),
                    lesson["code"],
                ),
            )
            if lessons_for_score:
                daily_score_groups.append(
                    {
                        "score": score,
                        "lessons": lessons_for_score,
                    }
                )

        grouped_daily_blocks.append(
            {
                "date": day_date,
                "blocks": blist,
                "syllabus_score_groups": daily_score_groups,
            }
        )

    daily_blocks = grouped_daily_blocks

    return render(
        request,
        "shared/member_instruction_record.html",
        {
            "member": member,
            "flights_summary": flights_summary,
            "report_blocks": blocks,  # for summary/progress alert logic
            "daily_blocks": daily_blocks,  # for grouped display
            "chart_dates": chart_dates,
            "chart_solo": chart_solo,
            "chart_rating": chart_rating,
            "chart_anchors": chart_anchors,
            "first_solo_str": first_solo_str,
            "chart_dates_json": json.dumps(chart_dates),
            "chart_solo_json": json.dumps(chart_solo),
            "chart_rating_json": json.dumps(chart_rating),
            "chart_anchors_json": json.dumps(chart_anchors),
            "lesson_titles": lesson_titles,
            "visible_qualifications": visible_qualifications,
        },
    )


####################################################
# public_syllabus_qr
#
# Generates and returns a QR code PNG that links to the
# public detail view of a given syllabus lesson code.
#
# Parameters:
# - request: HttpRequest
# - code: TrainingLesson.code string
####################################################


def public_syllabus_qr(request, code):
    url = build_absolute_url(reverse("public_syllabus_detail", args=[code]))
    img = qrcode.make(url)
    buf = BytesIO()
    img.save(buf, "PNG")
    return HttpResponse(buf.getvalue(), content_type="image/png")


####################################################
# public_syllabus_full
#
# Displays the full syllabus for public consumption, including
# header, materials, and all lessons in code order.
#
# Parameters:
# - request: HttpRequest
####################################################


@require_GET
def public_syllabus_full(request):
    # grab header/materials as before
    phases = TrainingPhase.objects.prefetch_related("lessons").all()
    header = SyllabusDocument.objects.filter(slug="header").first()
    materials = SyllabusDocument.objects.filter(slug="materials").first()
    # all lessons in order
    lessons = TrainingLesson.objects.order_by("sort_key").all()

    return render(
        request,
        "instructors/syllabus_full.html",
        {
            "phases": phases,
            "header": header,
            "materials": materials,
            "lessons": lessons,
        },
    )


####################################################
# member_logbook
#
# Renders a combined logbook timeline for the current user,
# merging flight events and ground instruction into pages
# with minutes, counts, and event details.
#
# Parameters:
# - request: HttpRequest
####################################################


@active_member_required
def member_logbook(request, member_id=None):

    def format_hhmm(duration):
        if not duration:
            return ""
        total_minutes = int(duration.total_seconds() // 60)
        h, m = divmod(total_minutes, 60)
        return f"{h}:{m:02d}"

    signature_span_style = (
        "font-family: 'Lucida Handwriting', 'Comic Sans MS', 'Dancing Script', "
        "cursive, sans-serif; font-size: 1.1em;"
    )

    def build_signature_html(prefix, signer_name, cert_part=""):
        if prefix:
            return format_html(
                '{}<br>/s/ <span style="{}">{}</span>{}',
                prefix,
                signature_span_style,
                signer_name,
                cert_part,
            )
        return format_html(
            '/s/ <span style="{}">{}</span>{}',
            signature_span_style,
            signer_name,
            cert_part,
        )

    member = request.user
    if member_id is not None:
        member = get_object_or_404(Member, pk=member_id)
        if request.user != member and not has_training_record_access(request.user):
            raise PermissionDenied
    # Determine which years to show

    import datetime

    today = datetime.date.today()
    # Find all years with any flights or ground instruction for this member
    flight_years_qs = Flight.objects.filter(
        Q(pilot=member) | Q(instructor=member) | Q(passenger=member)
    ).values_list("logsheet__log_date", flat=True)
    ground_years_qs = GroundInstruction.objects.filter(student=member).values_list(
        "date", flat=True
    )
    all_years = set()
    for dt in flight_years_qs:
        if dt:
            all_years.add(dt.year)
    for dt in ground_years_qs:
        if dt:
            all_years.add(dt.year)
    all_years = sorted(all_years, reverse=True)

    # Years requested to load
    show_all_years = request.GET.get("show_all_years")
    valid_years = set(all_years)
    show_years = [
        int(y)
        for y in request.GET.getlist("year")
        if y.isdigit() and int(y) in valid_years
    ]
    selected_year = None
    if show_all_years:
        years_to_load = all_years
    elif show_years:
        years_to_load = show_years
        if len(show_years) == 1:
            selected_year = show_years[0]
    else:
        # Default: last 12 months
        years_to_load = [today.year, today.year - 1]

    flights = (
        Flight.objects.filter(
            (Q(pilot=member) | Q(instructor=member) | Q(passenger=member))
            & Q(logsheet__log_date__year__in=years_to_load)
        )
        .select_related("glider", "instructor", "passenger", "airfield", "logsheet")
        .order_by("logsheet__log_date")
    )

    # Compute cumulative flight offset for numbering
    earliest_loaded_date = None
    if flights:
        earliest_loaded_date = flights[0].logsheet.log_date
    flight_offset = 0
    if earliest_loaded_date:
        flight_offset = Flight.objects.filter(
            (Q(pilot=member) | Q(instructor=member)),
            logsheet__log_date__lt=earliest_loaded_date,
        ).count()
    grounds = (
        GroundInstruction.objects.filter(student=member, date__year__in=years_to_load)
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
        .order_by("date")
    )

    # Pre-fetch all instruction reports for this member to avoid N+1 queries
    # Build a lookup dict keyed by (instructor_id, report_date)
    instruction_reports = (
        InstructionReport.objects.filter(
            student=member, report_date__year__in=years_to_load
        )
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
    )
    # Build lookup: (instructor_id, date) -> report with pre-loaded lesson titles
    # (logbook entries must describe the training given per 14 CFR 61.51(h), so we
    # store the lesson title rather than the syllabus lesson code)
    report_lookup = {}
    for rpt in instruction_reports:
        titles = [ls.lesson.title for ls in rpt.lesson_scores.all()]
        report_lookup[(rpt.instructor_id, rpt.report_date)] = {
            "report": rpt,
            "titles": titles,
        }

    # 3) Use actual private_glider_checkride_date if available
    rating_date = getattr(member, "private_glider_checkride_date", None)
    glider_time_summary = get_logbook_glider_time_summary(member)

    # 4) Flatten flights & grounds into a single timeline of events, capturing time
    events = []
    for f in flights:
        events.append(
            {
                "type": "flight",
                "obj": f,
                "date": f.logsheet.log_date,
                "time": f.launch_time or time(0, 0),
            }
        )
    for g in grounds:
        events.append(
            {
                "type": "ground",
                "obj": g,
                "date": g.date,
                # ground sessions have no takeoff time; sort them first
                "time": time(0, 0),
            }
        )
    # sort by date then time
    events.sort(key=lambda e: (e["date"], e["time"]))

    # 5) Build one row per event, formatting all times as H:MM
    rows = []
    flight_no = 0

    for ev in events:
        if ev["type"] == "flight":
            f = ev["obj"]
            flight_id = f.id
            date = ev["date"]

            classification = classify_logbook_flight_minutes(
                f,
                member.id,
                rating_date,
            )

            is_pilot = classification["is_pilot"]
            is_instructor = classification["is_instructor"]
            is_passenger = classification["is_passenger"]

            # Always initialize report_id
            report_id = None

            # 5a) Flight #: increment for pilot OR instructor
            if is_pilot or is_instructor:
                flight_no += 1
                display_flight_no = flight_no + flight_offset
            else:
                display_flight_no = ""

            # Raw minutes
            dur_m = classification["duration_m"]
            dual_m = classification["dual_m"]
            solo_m = classification["solo_m"]
            pic_m = classification["pic_m"]
            inst_m = classification["inst_m"]
            comments = ""

            # 5b) Pilot logic: instruction received vs lesson codes
            if is_pilot:
                if has_logbook_instructor_context(f):
                    # Look up the instruction report from pre-fetched dict (O(1) lookup)
                    report_data = None
                    if f.instructor_id:
                        report_data = report_lookup.get((f.instructor_id, date))

                    if report_data:
                        rpt = report_data["report"]
                        titles = report_data["titles"]
                        comments = (
                            f"{', '.join(titles)} /s/ {f.instructor.full_display_name}"
                        )
                        report_id = rpt.id
                    else:
                        guest_instructor_name = (f.guest_instructor_name or "").strip()
                        legacy_instructor_name = (
                            f.legacy_instructor_name or ""
                        ).strip()
                        fallback_instructor_name = (
                            guest_instructor_name or legacy_instructor_name
                        )
                        if fallback_instructor_name:
                            comments = (
                                f"instruction received /s/ {fallback_instructor_name}"
                            )
                        else:
                            comments = "instruction received"
                        report_id = None
                else:
                    if f.passenger:
                        comments = f"{f.passenger.full_display_name}"
                    elif f.passenger_name:
                        comments = f"{f.passenger_name}"

            # 6) Passenger logic: show "Pilot (You)"
            elif is_passenger:
                comments = (
                    f"{f.pilot.full_display_name} (<i>{member.full_display_name}</i>)"
                )

            # 7) Instructor logic: classification already includes inst_given + PIC
            elif is_instructor:
                student = f.pilot or f.passenger
                if student:
                    comments = student.full_display_name

            # Build the row
            instructor_cert = ""
            if f.instructor and hasattr(f.instructor, "pilot_certificate_number"):
                instructor_cert = f.instructor.pilot_certificate_number or ""
            # Build signature_html for template (use format_html to escape names)
            signature_html = ""
            if "/s/" in comments:
                pre, post = comments.split("/s/", 1)
                # Only the instructor name and cert get cursive, not the /s/
                post = post.strip()
                # Preserve full name (do not split on commas — suffixes like "Jr" must be kept)
                name = post
                cert_part = f" {instructor_cert}CFI" if instructor_cert else ""
                signature_html = build_signature_html(pre.strip(), name, cert_part)
            else:
                if is_passenger and f.pilot:
                    signature_html = format_html(
                        "{} (<i>{}</i>)",
                        f.pilot.full_display_name,
                        member.full_display_name,
                    )
                else:
                    signature_html = format_html("{}", comments)
            row = {
                "flight_id": flight_id,
                "date": date,
                "flight_no": display_flight_no,
                "model": f.glider.model if f.glider else "",
                "n_number": f.glider.n_number if f.glider else "Private",
                "is_passenger": is_passenger,
                "A": (1 if f.launch_method == "tow" else 0) if not is_passenger else 0,
                "G": (
                    (1 if f.launch_method == "winch" else 0) if not is_passenger else 0
                ),
                "S": (1 if f.launch_method == "self" else 0) if not is_passenger else 0,
                "release": f.release_altitude or "",
                "maxh": "",  # always blank
                "airfield": f.airfield.identifier if f.airfield else "",
                "ground_inst": "",  # flight row
                "dual_received": format_hhmm(timedelta(minutes=dual_m)),
                "solo": format_hhmm(timedelta(minutes=solo_m)),
                "pic": format_hhmm(timedelta(minutes=pic_m)),
                "inst_given": format_hhmm(timedelta(minutes=inst_m)),
                "total": format_hhmm(timedelta(minutes=dur_m)),
                # raw-minute keys for page/run totals
                "ground_inst_m": 0,
                "dual_received_m": dual_m if not is_passenger else 0,
                "solo_m": solo_m if not is_passenger else 0,
                "pic_m": pic_m if not is_passenger else 0,
                "inst_given_m": inst_m if not is_passenger else 0,
                "total_m": dur_m if not is_passenger else 0,
                "report_id": report_id,
                "comments": comments,
                "instructor_certificate_number": instructor_cert,
                "signature_html": signature_html,
            }
            rows.append(row)

        else:  # ground instruction
            g = ev["obj"]
            ground_date = ev["date"]
            gm = int(g.duration.total_seconds() // 60) if g.duration else 0
            # build the lesson list + instructor tag
            # (use lesson titles so the entry describes the training given,
            # per 14 CFR 61.51(h), rather than only the syllabus lesson code)
            titles = [ls.lesson.title for ls in g.lesson_scores.all()]
            comments = ", ".join(titles)
            instructor_cert = ""
            if g.instructor and hasattr(g.instructor, "pilot_certificate_number"):
                instructor_cert = g.instructor.pilot_certificate_number or ""
            signature_html = format_html("{}", comments)
            if g.instructor:
                comments += f" /s/ {g.instructor.full_display_name}"
                cert_part = f" {instructor_cert}CFI" if instructor_cert else ""
                signature_html = build_signature_html(
                    ", ".join(titles),
                    g.instructor.full_display_name,
                    cert_part,
                )

            row = {
                "date": ground_date,
                "flight_no": "",
                "model": "",
                "n_number": "",
                "is_passenger": False,
                "A": 0,
                "G": 0,
                "S": 0,
                "release": "",
                "maxh": "",
                "location": g.location or "",
                "airfield": g.location or "",
                "ground_inst": format_hhmm(timedelta(minutes=gm)),
                "dual_received": "",
                "solo": "",
                "pic": "",
                "inst_given": "",
                "total": "",
                "comments": comments,
                # raw-minute fields (all zero except ground_inst_m)
                "ground_inst_m": gm,
                "dual_received_m": 0,
                "solo_m": 0,
                "pic_m": 0,
                "inst_given_m": 0,
                "total_m": 0,
                "instructor_certificate_number": instructor_cert,
                "signature_html": signature_html,
            }
            rows.append(row)

    # 8) Extract year information for navigation
    years = []
    year_page_map = {}  # Maps year to page index where that year starts

    if rows:
        current_year = None
        for idx, row in enumerate(rows):
            row_date = row["date"]
            row_year = row_date.year
            if row_year != current_year:
                current_year = row_year
                years.append(row_year)
                # Calculate which page this year starts on (0-indexed)
                page_idx = idx // 10
                year_page_map[row_year] = page_idx

    # 9) Paginate into 10-row pages with per-page totals
    pages = []
    cumulative_m = {
        k: 0
        for k in (
            "ground_inst_m",
            "dual_received_m",
            "solo_m",
            "pic_m",
            "inst_given_m",
            "total_m",
            "A",
            "G",
            "S",
        )
    }

    for idx in range(0, len(rows), 10):
        chunk = rows[idx : idx + 10]
        page_number = idx // 10

        # Always set year_start for every page
        year_start = None
        if chunk:
            first_row_year = chunk[0]["date"].year
            year_start = first_row_year

        # filter out passenger‐only rows once
        non_passenger = [r for r in chunk if not r["is_passenger"]]

        # now sum across that filtered list
        sums_m = {
            "ground_inst_m": sum(r["ground_inst_m"] for r in non_passenger),
            "dual_received_m": sum(r["dual_received_m"] for r in non_passenger),
            "solo_m": sum(r["solo_m"] for r in non_passenger),
            "pic_m": sum(r["pic_m"] for r in non_passenger),
            "inst_given_m": sum(r["inst_given_m"] for r in non_passenger),
            "total_m": sum(r["total_m"] for r in non_passenger),
            "A": sum(r["A"] for r in non_passenger),
            "G": sum(r["G"] for r in non_passenger),
            "S": sum(r["S"] for r in non_passenger),
        }

        # update running raw‐minute totals
        for k, v in sums_m.items():
            cumulative_m[k] += v

        # format for display…
        sums = {
            "ground_inst": format_hhmm(timedelta(minutes=sums_m["ground_inst_m"])),
            "dual_received": format_hhmm(timedelta(minutes=sums_m["dual_received_m"])),
            "solo": format_hhmm(timedelta(minutes=sums_m["solo_m"])),
            "pic": format_hhmm(timedelta(minutes=sums_m["pic_m"])),
            "inst_given": format_hhmm(timedelta(minutes=sums_m["inst_given_m"])),
            "total": format_hhmm(timedelta(minutes=sums_m["total_m"])),
            "A": sums_m["A"],
            "G": sums_m["G"],
            "S": sums_m["S"],
        }

        cumulative = {
            "ground_inst": format_hhmm(
                timedelta(minutes=cumulative_m["ground_inst_m"])
            ),
            "dual_received": format_hhmm(
                timedelta(minutes=cumulative_m["dual_received_m"])
            ),
            "solo": format_hhmm(timedelta(minutes=cumulative_m["solo_m"])),
            "pic": format_hhmm(timedelta(minutes=cumulative_m["pic_m"])),
            "inst_given": format_hhmm(timedelta(minutes=cumulative_m["inst_given_m"])),
            "total": format_hhmm(timedelta(minutes=cumulative_m["total_m"])),
            "A": cumulative_m["A"],
            "G": cumulative_m["G"],
            "S": cumulative_m["S"],
        }
        pages.append(
            {
                "rows": chunk,
                "sums": sums,
                "cumulative": cumulative,
                "year_start": year_start,
                "page_number": page_number,
            }
        )

    # Annotate first page for each year for template anchors
    years_seen = set()
    for page in pages:
        if page.get("year_start") and page["year_start"] not in years_seen:
            page["is_first_for_year"] = True
            years_seen.add(page["year_start"])
        else:
            page["is_first_for_year"] = False

    opening_balance = None
    if selected_year is not None:
        opening_balance_cutoff = datetime.date(selected_year, 1, 1)
        instructor_present_filter = (
            Q(instructor__isnull=False)
            | Q(guest_instructor_name_trimmed__gt="")
            | Q(legacy_instructor_name_trimmed__gt="")
        )
        pilot_non_instruction_filter = Q(pilot=member) & ~instructor_present_filter
        dual_received_filter = Q(pilot=member) & instructor_present_filter
        solo_filter = (
            pilot_non_instruction_filter
            & Q(passenger__isnull=True)
            & Q(passenger_name="")
        )
        instructor_given_filter = Q(instructor=member)
        member_non_passenger_filter = Q(pilot=member) | Q(instructor=member)
        rated_dual_pic_filter = Q(pk__in=[])
        if rating_date:
            rated_dual_pic_filter = dual_received_filter & Q(
                logsheet__log_date__gte=rating_date
            )

        prior_flights = Flight.objects.alias(
            guest_instructor_name_trimmed=Trim(
                Coalesce("guest_instructor_name", Value(""))
            ),
            legacy_instructor_name_trimmed=Trim(
                Coalesce("legacy_instructor_name", Value(""))
            ),
        ).filter(
            Q(pilot=member) | Q(instructor=member),
            logsheet__log_date__lt=opening_balance_cutoff,
        )
        prior_agg = prior_flights.aggregate(
            dual_received_dur=Sum("duration", filter=dual_received_filter),
            solo_dur=Sum("duration", filter=solo_filter),
            pilot_non_instruction_pic_dur=Sum(
                "duration", filter=pilot_non_instruction_filter
            ),
            instructor_given_dur=Sum("duration", filter=instructor_given_filter),
            rated_dual_pic_dur=Sum("duration", filter=rated_dual_pic_filter),
            total_dur=Sum("duration", filter=member_non_passenger_filter),
            tow_count=Count(
                "id", filter=member_non_passenger_filter & Q(launch_method="tow")
            ),
            winch_count=Count(
                "id", filter=member_non_passenger_filter & Q(launch_method="winch")
            ),
            self_count=Count(
                "id", filter=member_non_passenger_filter & Q(launch_method="self")
            ),
        )

        def duration_to_minutes(value):
            return int(value.total_seconds() // 60) if value else 0

        opening_m = {
            "ground_inst_m": 0,
            "dual_received_m": duration_to_minutes(prior_agg.get("dual_received_dur")),
            "solo_m": duration_to_minutes(prior_agg.get("solo_dur")),
            "pic_m": (
                duration_to_minutes(prior_agg.get("pilot_non_instruction_pic_dur"))
                + duration_to_minutes(prior_agg.get("rated_dual_pic_dur"))
                + duration_to_minutes(prior_agg.get("instructor_given_dur"))
            ),
            "inst_given_m": duration_to_minutes(prior_agg.get("instructor_given_dur")),
            "total_m": duration_to_minutes(prior_agg.get("total_dur")),
            "A": prior_agg.get("tow_count") or 0,
            "G": prior_agg.get("winch_count") or 0,
            "S": prior_agg.get("self_count") or 0,
        }

        prior_ground = GroundInstruction.objects.filter(
            student=member,
            date__lt=opening_balance_cutoff,
        ).aggregate(total_dur=Sum("duration"))
        opening_m["ground_inst_m"] = duration_to_minutes(prior_ground.get("total_dur"))

        opening_balance = {
            "year": selected_year,
            "ground_inst": format_hhmm(timedelta(minutes=opening_m["ground_inst_m"])),
            "dual_received": format_hhmm(
                timedelta(minutes=opening_m["dual_received_m"])
            ),
            "solo": format_hhmm(timedelta(minutes=opening_m["solo_m"])),
            "pic": format_hhmm(timedelta(minutes=opening_m["pic_m"])),
            "inst_given": format_hhmm(timedelta(minutes=opening_m["inst_given_m"])),
            "total": format_hhmm(timedelta(minutes=opening_m["total_m"])),
            "A": opening_m["A"],
            "G": opening_m["G"],
            "S": opening_m["S"],
        }

    is_single_year_scope = selected_year is not None
    totals_scope_label = (
        f"Running totals for {selected_year}"
        if is_single_year_scope
        else "Running totals across loaded years"
    )

    return render(
        request,
        "instructors/logbook.html",
        {
            "member": member,
            "pages": pages,
            "years": years,
            "year_page_map": year_page_map,
            "all_years": all_years,
            "selected_year": selected_year,
            "opening_balance": opening_balance,
            "is_single_year_scope": is_single_year_scope,
            "totals_scope_label": totals_scope_label,
            "glider_time_summary": glider_time_summary,
        },
    )


####################################################
# _build_signoff_records
#
# Internal helper to assemble the latest sign-off date and instructor
# for each lesson required under a given standard (solo or rating).
#
# Parameters:
# - student: Member instance
# - threshold_scores: list of score strings to include
# - requirement_check: callable(lesson) -> bool
####################################################


def _build_signoff_records(student, threshold_scores, requirement_check):
    records = []

    for lesson in TrainingLesson.objects.order_by("phase", "sort_key"):
        # 1) Skip lessons not required
        if not requirement_check(lesson):
            continue

        # 2) Fetch latest flight-based signoff
        flight_entry = (
            LessonScore.objects.filter(
                report__student=student, lesson=lesson, score__in=threshold_scores
            )
            .select_related("report__instructor", "report")
            .order_by("-report__report_date")
            .first()
        )

        # 3) Fetch latest ground-based signoff
        ground_entry = (
            GroundLessonScore.objects.filter(
                session__student=student, lesson=lesson, score__in=threshold_scores
            )
            .select_related("session__instructor", "session")
            .order_by("-session__date")
            .first()
        )

        # 4) Pick whichever has the newer date
        best_date = None
        best_instr = None

        if flight_entry and ground_entry:
            if flight_entry.report.report_date >= ground_entry.session.date:
                best_date = flight_entry.report.report_date
                best_instr = flight_entry.report.instructor
            else:
                best_date = ground_entry.session.date
                best_instr = ground_entry.session.instructor
        elif flight_entry:
            best_date = flight_entry.report.report_date
            best_instr = flight_entry.report.instructor
        elif ground_entry:
            best_date = ground_entry.session.date
            best_instr = ground_entry.session.instructor

        records.append(
            {
                "lesson": lesson,
                "date": best_date,
                "instructor": best_instr,
            }
        )

    return records


####################################################
# needed_for_solo
#
# Displays the list of lessons a student still needs to achieve
# solo standard (score 3 or 4) along with existing sign-offs.
#
# Parameters:
# - request: HttpRequest
# - member_id: PK of the student Member
####################################################


@active_member_required
def needed_for_solo(request, member_id):
    student = get_object_or_404(Member, pk=member_id)

    # Solo standard is score of 3 or 4
    threshold = ["3", "4"]
    records = _build_signoff_records(
        student,
        threshold_scores=threshold,
        requirement_check=lambda lesson: lesson.is_required_for_solo(),
    )

    return render(
        request,
        "instructors/needed_for_solo.html",
        {
            "student": student,
            "records": records,
            "required_score": 3,
        },
    )


####################################################
# needed_for_checkride
#
# Shows lessons and flight-hour metrics required for a private
# checkride, including two-calendar-month window and thresholds.
#
# Parameters:
# - request: HttpRequest
# - member_id: PK of the student Member
####################################################


def _hours_flown(flights):
    """Hours from launch to landing over ``flights``, as a float.

    Flights without both times add nothing. The durations are added as
    ``timedelta`` values, which are exact, and converted to hours once at the
    end, so a total that is exactly a requirement compares equal to it.
    Do not add each flight as a fraction of an hour: every fraction is
    already rounded, which made fifteen 40-minute flights 9.999999999999998
    hours, and adding the fractions with ``sum()`` does not help (issue
    #1398).
    """
    flown = timedelta()
    for f in flights:
        if f.launch_time and f.landing_time:
            flown += datetime.combine(
                f.logsheet.log_date, f.landing_time
            ) - datetime.combine(f.logsheet.log_date, f.launch_time)
    return flown / timedelta(hours=1)


@active_member_required
def needed_for_checkride(request, member_id):
    student = get_object_or_404(Member, pk=member_id)

    # 1) Build the sign-off records as before
    threshold = ["4"]
    records = _build_signoff_records(
        student,
        threshold_scores=threshold,
        requirement_check=lambda lesson: lesson.is_required_for_private(),
    )

    # 2) Compute the 2-calendar-month window
    today = date.today()
    first_of_month = today.replace(day=1)
    window_start = first_of_month - relativedelta(months=2)

    # 3) Fetch all this student's glider flights
    flights = Flight.objects.filter(pilot=student)

    # 4) Total flight hours (sum launch→landing)
    total_hours = _hours_flown(flights)

    total_flights = flights.count()

    # 5) Solo flights/hours
    solo_qs = flights.filter(instructor__isnull=True)
    solo_flights = solo_qs.count()
    solo_hours = _hours_flown(solo_qs)

    # 6) Instructor-led flights in last 2 calendar months
    instr_qs = flights.filter(
        instructor__isnull=False, logsheet__log_date__gte=window_start
    )

    instr_recent = instr_qs.count()
    # Grab the distinct dates, newest first
    instr_recent_dates = list(
        instr_qs.order_by("-logsheet__log_date")
        .values_list("logsheet__log_date", flat=True)
        .distinct()
    )

    # 7) Requirements of the two paragraphs of §61.109(f). The page shows a
    # table for each, because which one applies depends on the applicant's
    # heavier-than-air time, which is not recorded here.
    Metrics = namedtuple(
        "Metrics",
        [
            "block",  # 'A' for <40h of glider time recorded here, 'B' for ≥40h
            "total_hours",
            "total_flights",
            "total_time",
            "solo_hours",
            "solo_flights",
            "instr_recent",
            "instr_recent_dates",
            "required",  # the requirements of ``block``
            "required_under_40",  # paragraph (1), first table
            "required_40_plus",  # paragraph (2), second table
        ],
    )

    # (1) Under 40 h heavier-than-air: 10 h in gliders, 20 flights incl. 3
    # recent training flights, and 2 h solo with 10 launches and landings.
    required_under_40 = {
        "total_time": 10,
        "total_flights": 20,
        "instr_recent": 3,
        "solo_hours": 2,
        "solo_flights": 10,
    }
    # (2) 40 h or more heavier-than-air: 3 h in gliders, 10 solo flights and
    # 3 recent training flights.
    required_40_plus = {
        "total_time": 3,
        "solo_flights": 10,
        "instr_recent": 3,
    }
    block = "B" if total_hours >= 40 else "A"
    metrics = Metrics(
        block=block,
        total_hours=total_hours,
        total_flights=total_flights,
        total_time=total_hours,  # current total time
        solo_hours=solo_hours,
        solo_flights=solo_flights,
        instr_recent=instr_recent,
        instr_recent_dates=instr_recent_dates,
        required=required_40_plus if block == "B" else required_under_40,
        required_under_40=required_under_40,
        required_40_plus=required_40_plus,
    )

    return render(
        request,
        "instructors/needed_for_checkride.html",
        {
            "student": student,
            "records": records,
            "required_score": 4,
            "flight_metrics": metrics,
            "window_start": window_start,
        },
    )


####################################################
# instruction_report_detail
#
# Returns an HTML fragment listing all the LessonScores for a given
# InstructionReport, used for AJAX detail panels.
#
# Parameters:
# - request: HttpRequest
# - report_id: PK of the InstructionReport
####################################################


def instruction_report_detail(request, report_id):
    """
    Returns a fragment listing the lessons & scores for a given InstructionReport.
    """
    rpt = get_object_or_404(
        InstructionReport.objects.prefetch_related("lesson_scores__lesson"),
        pk=report_id,
    )
    return render(
        request,
        "instructors/_instruction_detail_fragment.html",
        {
            "report": rpt,
        },
    )


@method_decorator(training_record_action_required, name="dispatch")
class CreateWrittenTestView(FormView):
    template_name = "written_test/create.html"
    form_class = TestBuilderForm

    def get_form_kwargs(self):
        kw = super().get_form_kwargs()
        kw["preset"] = self._find_preset(self.request.GET.get("preset"))
        return kw

    @staticmethod
    def _find_preset(name):
        """Return the weights of the preset called ``name``, or ``None``.

        The page links each preset by its stored name, so that is tried
        first. A name that differs only in case is accepted as well, which
        keeps hand-typed and older links working.
        """
        if not name:
            return None
        presets = get_presets()
        if name in presets:
            return presets[name]
        wanted = name.casefold()
        for preset_name, weights in presets.items():
            if preset_name.casefold() == wanted:
                return weights
        return None

    def get_context_data(self, **ctx):
        ctx = super().get_context_data(**ctx)
        ctx["presets"] = get_presets().keys()
        form = ctx.get("form")
        ctx["weight_fields"] = (
            [field for field in form if field.name.startswith("weight_")]
            if form
            else []
        )
        return ctx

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
            # (issue #969; mirrors CreateWrittenTestView in knowledgetest).
            # Retired qnums take the same path as unknown ones: dropped here,
            # and the Question.DoesNotExist guard below covers stragglers.
            valid_qnums = set(
                Question.objects.filter(is_retired=False).values_list("pk", flat=True)
            )
            must = list(dict.fromkeys(n for n in raw if n in valid_qnums))
        weights = {
            code: data[f"weight_{code}"]
            for code in QuestionCategory.objects.values_list("code", flat=True)
            if data[f"weight_{code}"] > 0
        }
        # Mirror knowledgetest.CreateWrittenTestView: refuse to build a test
        # with no questions.  Retired-only must-include entries and/or zero
        # weights empty both ``must`` and ``weights``; without this guard the
        # view would happily create an empty template and assignment.
        total = sum(weights.values())
        if total == 0 and len(must) == 0:
            form.add_error(
                None,
                "No questions selected. Set weights for at least one category "
                "or specify must-include question numbers.",
            )
            return self.form_invalid(form)
        MAX_QUESTIONS = 50

        if sum(weights.values()) + len(must) > MAX_QUESTIONS:
            must = list(dict.fromkeys(must))
            if len(must) >= MAX_QUESTIONS:
                must = must[:MAX_QUESTIONS]
                weights = {}
            else:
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
                pool = list({q.qnum: q for q in pool}.values())
                needed = MAX_QUESTIONS - len(must)
                chosen = random.sample(pool, min(needed, len(pool)))
                weights = {}
                for q in chosen:
                    weights.setdefault(q.category.code, 0)
                    weights[q.category.code] += 1
        with transaction.atomic():
            tmpl = WrittenTestTemplate.objects.create(
                name=f"Test by {self.request.user} on {timezone.now().date()}",
                description=data.get("description", ""),
                pass_percentage=data["pass_percentage"],
                created_by=self.request.user,
            )
        # Only assign the test if the student is not the instructor
        if data["student"] != self.request.user:
            WrittenTestAssignment.objects.create(
                template=tmpl, student=data["student"], instructor=self.request.user
            )
            # Create notification for the student
            try:
                if Notification is not None:
                    Notification.objects.create(
                        user=data["student"],
                        message=f"You have been assigned a new written test: {tmpl.name}",
                        url=reverse("knowledgetest:quiz-pending"),
                    )
            except Exception as e:
                print(f"Failed to create notification: {e}")
        else:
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
        order = 1
        # 3. First, include forced questions
        for qnum in must:
            try:
                q = Question.objects.get(pk=qnum)
                WrittenTestTemplateQuestion.objects.create(
                    template=tmpl, question=q, order=order
                )
                order += 1
            except Question.DoesNotExist:
                continue

        # 4. Then, for each category, randomly choose unanswered ones

        for code, cnt in weights.items():
            pool = list(
                Question.objects.filter(category__code=code, is_retired=False).exclude(
                    qnum__in=must
                )
            )
            chosen = random.sample(pool, min(cnt, len(pool)))
            for q in chosen:
                WrittenTestTemplateQuestion.objects.create(
                    template=tmpl, question=q, order=order
                )
                order += 1

        # 5. Redirect to the instructor review page
        return redirect(
            reverse("knowledgetest:quiz-review", args=[tmpl.pk, data["student"].pk])
        )


# Instructor test review page (not for taking the test)


class WrittenTestReviewView(DjangoView):
    template_name = "written_test/review.html"

    @method_decorator(active_member_required)
    def dispatch(self, request, *args, **kwargs):
        template = get_object_or_404(WrittenTestTemplate, pk=kwargs["pk"])
        student_pk = kwargs["student_pk"]
        allowed = (
            request.user == template.created_by
            or WrittenTestAssignment.objects.filter(
                template=template, student_id=student_pk, instructor=request.user
            ).exists()
            or _has_written_test_capability(request.user, VIEW_RECENT_TESTS)
        )
        if not allowed:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk, student_pk):
        from knowledgetest.models import Member, WrittenTestTemplate

        tmpl = get_object_or_404(WrittenTestTemplate, pk=pk)
        student = get_object_or_404(Member, pk=student_pk)
        questions = tmpl.questions.all()
        return render(
            request,
            self.template_name,
            {
                "template": tmpl,
                "student": student,
                "questions": questions,
            },
        )


def _build_logbook_events(member, include_ground_given=False):
    """Build a sorted timeline of logbook events (flights + ground instruction) for *member*.

    With *include_ground_given*, ground sessions the member taught are also
    included (``obj.student`` is then a different member).

    Returns a tuple ``(events, report_lookup, rating_date)`` where:

    * **events** – list of dicts sorted by ``(date, time)``; each has keys
      ``type`` ("flight" or "ground"), ``obj``, ``date``, and ``time``.
    * **report_lookup** – ``{(instructor_id, date): [lesson_titles]}`` for the
      member's instruction reports. Titles (not codes) are stored because a logbook
      entry must describe the training given per 14 CFR 61.51(h).
    * **rating_date** – the member's ``private_glider_checkride_date`` (or
      ``None`` if not set), used for logbook classification.
    """
    flights = (
        Flight.objects.filter(
            Q(pilot=member) | Q(instructor=member) | Q(passenger=member)
        )
        .select_related(
            "glider",
            "instructor",
            "pilot",
            "passenger",
            "airfield",
            "logsheet",
            "logsheet__airfield",
        )
        .order_by("logsheet__log_date")
    )
    ground_filter = Q(student=member)
    if include_ground_given:
        ground_filter |= Q(instructor=member)
    grounds = (
        GroundInstruction.objects.filter(ground_filter)
        .select_related("student", "instructor")
        .prefetch_related("lesson_scores__lesson")
        .order_by("date")
    )

    rating_date = getattr(member, "private_glider_checkride_date", None)
    instruction_reports = (
        InstructionReport.objects.filter(student=member)
        .select_related("instructor")
        .prefetch_related("lesson_scores__lesson")
    )
    report_lookup = {}
    for rpt in instruction_reports:
        # Store lesson titles (not codes) so exported logbook entries describe the
        # training given, per 14 CFR 61.51(h).
        report_lookup[(rpt.instructor_id, rpt.report_date)] = [
            ls.lesson.title for ls in rpt.lesson_scores.all()
        ]

    events = []
    for f in flights:
        events.append(
            {
                "type": "flight",
                "obj": f,
                "date": f.logsheet.log_date,
                "time": f.launch_time or time(0, 0),
            }
        )
    for g in grounds:
        events.append({"type": "ground", "obj": g, "date": g.date, "time": time(0, 0)})
    events.sort(key=lambda e: (e["date"], e["time"]))

    return events, report_lookup, rating_date


@active_member_required
def export_member_logbook_csv(request, member_id=None):
    """Export the member's logbook as CSV for Excel/Google Sheets with explicit instructor, pilot, passenger columns and constructed comments."""
    member = request.user
    if member_id is not None:
        member = get_object_or_404(Member, pk=member_id)
        if request.user != member and not has_training_record_access(request.user):
            raise PermissionDenied

    def format_hhmm(duration):
        if not duration:
            return ""
        total_minutes = int(duration.total_seconds() // 60)
        h, m = divmod(total_minutes, 60)
        return f"{h}:{m:02d}"

    events, report_lookup, rating_date = _build_logbook_events(member)

    rows = []
    flight_no = 0
    for ev in events:
        if ev["type"] == "flight":
            f = ev["obj"]
            date = ev["date"]
            classification = classify_logbook_flight_minutes(
                f,
                member.id,
                rating_date,
            )
            is_pilot = classification["is_pilot"]
            is_instructor = classification["is_instructor"]
            is_passenger = classification["is_passenger"]
            if is_pilot or is_instructor:
                flight_no += 1
            dur_m = classification["duration_m"]
            dual_m = classification["dual_m"]
            solo_m = classification["solo_m"]
            pic_m = classification["pic_m"]
            inst_m = classification["inst_m"]
            comments = ""
            # Construct comments as in logbook.html: lesson titles for instruction, otherwise blank
            if is_pilot and has_logbook_instructor_context(f):
                titles = []
                if f.instructor_id:
                    titles = report_lookup.get((f.instructor_id, date), [])
                if titles:
                    comments = _sanitize_csv_cell(", ".join(titles))
                else:
                    fallback_instructor_name = (
                        f.guest_instructor_name or ""
                    ).strip() or (f.legacy_instructor_name or "").strip()
                    comments = "instruction received"
                    if fallback_instructor_name:
                        comments = (
                            f"instruction received /s/ {fallback_instructor_name}"
                        )
            row = {
                "Date": date,
                "Flight #": flight_no if (is_pilot or is_instructor) else "",
                "Model": f.glider.model if f.glider else "",
                "N-Number": f.glider.n_number if f.glider else "Private",
                "A": (1 if f.launch_method == "tow" else 0) if not is_passenger else 0,
                "G": (
                    (1 if f.launch_method == "winch" else 0) if not is_passenger else 0
                ),
                "S": (1 if f.launch_method == "self" else 0) if not is_passenger else 0,
                "Release": f.release_altitude or "",
                "Location": f.airfield.identifier if f.airfield else "",
                "Ground Inst": "",
                "Dual": format_hhmm(timedelta(minutes=dual_m)),
                "Solo": format_hhmm(timedelta(minutes=solo_m)),
                "PIC": format_hhmm(timedelta(minutes=pic_m)),
                "Inst": format_hhmm(timedelta(minutes=inst_m)),
                "Total": format_hhmm(timedelta(minutes=dur_m)),
                "Instructor": f.instructor.full_display_name if f.instructor else "",
                "Pilot": f.pilot.full_display_name if f.pilot else "",
                "Passenger": (
                    f.passenger.full_display_name
                    if f.passenger
                    else (f.passenger_name or "")
                ),
                "Comments": comments,
            }
            rows.append(row)
        else:
            g = ev["obj"]
            gm = int(g.duration.total_seconds() // 60) if g.duration else 0
            titles = [ls.lesson.title for ls in g.lesson_scores.all()]
            # Ground rows have no aircraft or flight values, so label them
            # explicitly; blank cells otherwise read as missing data (#564).
            comments = "Ground instruction"
            if titles:
                comments = f"{comments}: {', '.join(titles)}"
            comments = _sanitize_csv_cell(comments)
            if g.instructor and hasattr(g.instructor, "full_display_name"):
                instructor_name = g.instructor.full_display_name
            else:
                instructor_name = ""
            row = {
                "Date": g.date,
                "Flight #": "",
                "Model": "",
                "N-Number": "",
                "A": 0,
                "G": 0,
                "S": 0,
                "Release": "",
                "Location": g.location or "",
                "Ground Inst": format_hhmm(timedelta(minutes=gm)),
                "Dual": "",
                "Solo": "",
                "PIC": "",
                "Inst": "",
                "Total": "",
                "Instructor": instructor_name,
                "Pilot": member.full_display_name,
                "Passenger": "",
                "Comments": comments,
            }
            rows.append(row)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="logbook_{member.username}.csv"'
    )
    writer = csv.DictWriter(
        response,
        fieldnames=[
            "Date",
            "Flight #",
            "Model",
            "N-Number",
            "A",
            "G",
            "S",
            "Release",
            "Location",
            "Ground Inst",
            "Dual",
            "Solo",
            "PIC",
            "Inst",
            "Total",
            "Instructor",
            "Pilot",
            "Passenger",
            "Comments",
        ],
    )
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return response


_FOREFLIGHT_UNKNOWN_AIRCRAFT_ID = "UNKNOWN-AIRCRAFT"
_FOREFLIGHT_PASSENGER_LABEL = "Passenger (logbook owner not pilot)"


def _foreflight_name(member_obj, *fallbacks):
    if member_obj:
        return member_obj.full_display_name
    for name in fallbacks:
        if name and name.strip():
            return name.strip()
    return ""


def _foreflight_flight_values(f, flight_date, classification, report_lookup):
    """Build ForeFlight column values for one glider flight (pilot, instructor or passenger)."""
    is_pilot = classification["is_pilot"]
    is_instructor = classification["is_instructor"]
    dur_m = classification["duration_m"]

    flight_airfield = f.airfield or (f.logsheet.airfield if f.logsheet else None)
    airfield_identifier = flight_airfield.identifier if flight_airfield else ""

    values = {
        "Date": flight_date.strftime("%Y-%m-%d"),
        "AircraftID": (
            f.glider.n_number if f.glider else _FOREFLIGHT_UNKNOWN_AIRCRAFT_ID
        ),
        "From": airfield_identifier,
        "To": airfield_identifier,
        "TimeOff": ff.format_clock(f.launch_time),
        "TimeOn": ff.format_clock(f.landing_time),
        ff.CUSTOM_LAUNCH_METHOD: ff.LAUNCH_METHOD_LABELS.get(f.launch_method, ""),
        ff.CUSTOM_RELEASE_ALTITUDE: (
            "" if f.release_altitude is None else str(f.release_altitude)
        ),
    }

    pilot_name = _foreflight_name(f.pilot, f.guest_pilot_name, f.legacy_pilot_name)
    instructor_name = _foreflight_name(
        f.instructor, f.guest_instructor_name, f.legacy_instructor_name
    )

    if not (is_pilot or is_instructor):
        # The logbook owner was a passenger; no time or landings are exported so
        # the owner decides whether the line belongs in his logbook.
        values["TimeOff"] = ""
        values["TimeOn"] = ""
        comment = _FOREFLIGHT_PASSENGER_LABEL
        if dur_m:
            comment += f", {dur_m // 60}:{dur_m % 60:02d} aloft"
        if f.notes:
            comment += f". {f.notes}"
        values["PilotComments"] = comment
        # When the flight had instructor context the pilot was receiving
        # instruction, so label them a Student rather than PIC.
        pilot_role = "Student" if has_logbook_instructor_context(f) else "PIC"
        values["Person1"] = ff.packed_person(pilot_name, pilot_role)
        values["Person2"] = ff.packed_person(instructor_name, "Instructor")
        return values

    passenger_name = _foreflight_name(
        f.passenger, f.passenger_name, f.legacy_passenger_name
    )
    persons = []
    if is_instructor:
        persons.append(ff.packed_person(pilot_name, "Student"))
    persons.append(ff.packed_person(passenger_name, "Passenger"))
    for idx, person in enumerate([p for p in persons if p], start=1):
        values[f"Person{idx}"] = person

    instructor_comments = ""
    if is_pilot and has_logbook_instructor_context(f):
        titles = []
        if f.instructor_id:
            titles = report_lookup.get((f.instructor_id, flight_date), [])
        instructor_comments = ", ".join(titles)

    values.update(
        {
            "TotalTime": ff.format_hours(dur_m),
            "PIC": ff.format_hours_or_blank(classification["pic_m"]),
            "Solo": ff.format_hours_or_blank(classification["solo_m"]),
            "DualReceived": ff.format_hours_or_blank(classification["dual_m"]),
            "DualGiven": ff.format_hours_or_blank(classification["inst_m"]),
            "Takeoff Day": "1",
            "Landing Full-Stop Day": "1",
            # The member's own name is not the instructor on flights he taught.
            "InstructorName": "" if is_instructor else instructor_name,
            "InstructorComments": instructor_comments,
            "PilotComments": f.notes or "",
        }
    )
    return values


def _foreflight_ground_values(g, member):
    """Build ForeFlight column values for one ground session, received or given."""
    minutes = int(g.duration.total_seconds() // 60) if g.duration else 0
    titles = ", ".join(ls.lesson.title for ls in g.lesson_scores.all())
    # Session notes are an HTMLField; the CSV wants a plain-text rendering that
    # preserves paragraph/line breaks and decodes entities.
    notes_text = html_to_text_preserve_links(g.notes or "")
    comment = "Ground instruction"
    if g.location:
        comment += f" ({g.location})"
    if notes_text:
        comment += f". {notes_text}"

    values = {"Date": g.date.strftime("%Y-%m-%d")}
    if g.student_id == member.id:
        values["GroundTraining"] = ff.format_hours(minutes)
        values["InstructorName"] = _foreflight_name(g.instructor)
        values["InstructorComments"] = titles
        values["PilotComments"] = comment
    else:
        values["GroundTrainingGiven"] = ff.format_hours(minutes)
        values["Person1"] = ff.packed_person(_foreflight_name(g.student), "Student")
        values["PilotComments"] = f"{comment}: {titles}" if titles else comment
    return values


def _foreflight_tow_rows(tow_day):
    """One summary row per towplane flown on a tow day, so each row has an AircraftID."""
    airfield_identifier = tow_day.get("airfield_identifier", "")
    if airfield_identifier == "—":
        airfield_identifier = ""
    date_str = tow_day["tow_date"].strftime("%Y-%m-%d")

    hours_source = tow_day.get("hours_source", "")

    rows = []
    for towplane in tow_day.get("towplanes", []):
        note = "Tow pilot daily summary"
        if hours_source:
            note += f"; {hours_source}"
        if not towplane["allocation_resolved"]:
            note += "; hours unresolved for this towplane (no tach closeout)"
        tows = str(towplane["tows"])
        hours = str(towplane["hours"])
        rows.append(
            ff.flight_row(
                {
                    "Date": date_str,
                    "AircraftID": towplane["n_number"],
                    "From": airfield_identifier,
                    "To": airfield_identifier,
                    "TotalTime": hours,
                    "PIC": hours,
                    "Takeoff Day": tows,
                    "Landing Full-Stop Day": tows,
                    "PilotComments": note,
                }
            )
        )
    if not rows:
        hours = str(tow_day["tow_hours"])
        tows = str(tow_day["your_tows"])
        note = "Tow pilot daily summary; towplane unresolved"
        if hours_source:
            note += f"; {hours_source}"
        rows.append(
            ff.flight_row(
                {
                    "Date": date_str,
                    "From": airfield_identifier,
                    "To": airfield_identifier,
                    "TotalTime": hours,
                    "PIC": hours,
                    "Takeoff Day": tows,
                    "Landing Full-Stop Day": tows,
                    "PilotComments": note,
                }
            )
        )
    return rows


@active_member_required
def export_member_logbook_foreflight_csv(request, member_id=None):
    """Export the member's logbook in ForeFlight's logbook import template format.

    Headers, ordering, datatype rows and row width come from
    ``instructors.foreflight_export`` (Issue #921).
    """
    member = request.user
    if member_id is not None:
        member = get_object_or_404(Member, pk=member_id)
        if request.user != member and not has_training_record_access(request.user):
            raise PermissionDenied

    events, report_lookup, rating_date = _build_logbook_events(
        member, include_ground_given=True
    )

    virtual_towplane_q = Q()
    for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
        virtual_towplane_q |= Q(towplane__n_number__iexact=virtual_n_number)

    # Tow flights are exported as per-day, per-towplane summary rows.
    tow_day_rows = []
    first_tow_date = (
        Flight.objects.filter(tow_pilot=member, towplane__isnull=False)
        .exclude(virtual_towplane_q)
        .values_list("logsheet__log_date", flat=True)
        .order_by("logsheet__log_date")
        .first()
    )
    if first_tow_date:
        tow_day_rows = get_tow_logbook_data(member, first_tow_date).get("day_rows", [])
    tow_day_rows = sorted(tow_day_rows, key=lambda row: row["tow_date"])

    # Classify once; skip flights where the member only towed (summarized above).
    entries = []
    glider_aircraft_map = {}
    has_unknown_aircraft = False
    for ev in events:
        if ev["type"] == "flight":
            f = ev["obj"]
            classification = classify_logbook_flight_minutes(f, member.id, rating_date)
            if classification["is_tow_pilot"] and not (
                classification["is_pilot"] or classification["is_instructor"]
            ):
                continue
            if f.glider:
                glider_aircraft_map.setdefault(f.glider.id, f.glider)
            else:
                has_unknown_aircraft = True
            entries.append((ev, classification))
        else:
            entries.append((ev, None))

    towplane_ids = {
        tp["towplane_id"] for day in tow_day_rows for tp in day.get("towplanes", [])
    }

    # EngineType is intentionally left blank: Glider carries no engine metadata,
    # so it could be a self-launching motor glider (Flight.LaunchMethod.SELF).
    aircraft_rows = [
        ff.aircraft_row(
            {
                "AircraftID": glider.n_number,
                "equipType": "aircraft",
                "Make": glider.make,
                "Model": glider.model,
                "Category/Class": "Glider",
            }
        )
        for glider in glider_aircraft_map.values()
    ]
    aircraft_rows += [
        ff.aircraft_row(
            {
                "AircraftID": towplane.n_number,
                "equipType": "aircraft",
                "Make": towplane.make or "",
                "Model": towplane.model or "",
                "Category/Class": "ASEL",
            }
        )
        for towplane in Towplane.objects.filter(id__in=towplane_ids).order_by("id")
    ]
    if has_unknown_aircraft:
        aircraft_rows.append(
            ff.aircraft_row(
                {
                    "AircraftID": _FOREFLIGHT_UNKNOWN_AIRCRAFT_ID,
                    "equipType": "aircraft",
                    "Category/Class": "Glider",
                }
            )
        )

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="logbook_{member.username}_foreflight.csv"'
    )
    writer = csv.writer(response)
    ff.write_aircraft_table(writer, aircraft_rows)
    ff.write_flights_table_header(writer)

    tow_day_idx = 0
    for ev, classification in entries:
        while (
            tow_day_idx < len(tow_day_rows)
            and tow_day_rows[tow_day_idx]["tow_date"] < ev["date"]
        ):
            for row in _foreflight_tow_rows(tow_day_rows[tow_day_idx]):
                writer.writerow(row)
            tow_day_idx += 1

        if ev["type"] == "flight":
            values = _foreflight_flight_values(
                ev["obj"], ev["date"], classification, report_lookup
            )
        else:
            values = _foreflight_ground_values(ev["obj"], member)
        writer.writerow(ff.flight_row(values))

    for tow_day in tow_day_rows[tow_day_idx:]:
        for row in _foreflight_tow_rows(tow_day):
            writer.writerow(row)

    return response


####################################################
# bulk_assign_qualification
#
# Allows a safety officer or instructor to assign a single
# qualification to multiple members at once (e.g., recording
# attendance at the annual mandatory safety meeting).
#
# GET: Renders the form with a checklist of all active members.
# POST: Creates MemberQualification records for selected members.
#
# Access: Safety officers and instructors only.
####################################################


@instructor_or_safety_officer_required
def bulk_assign_qualification(request):
    """Bulk-assign a qualification to multiple members at once."""
    if request.method == "POST":
        form = BulkQualificationAssignForm(request.POST)
        if form.is_valid():
            created, updated = form.save(instructor=request.user)
            qualification_name = form.cleaned_data["qualification"].name
            parts = []
            if created:
                parts.append(f"{created} member{'s' if created != 1 else ''} assigned")
            if updated:
                parts.append(
                    f"{updated} existing record{'s' if updated != 1 else ''} updated"
                )
            summary = " and ".join(parts)
            messages.success(
                request,
                f'"{qualification_name}" — {summary}.',
            )
            return redirect("instructors:bulk_assign_qualification")
    else:
        form = BulkQualificationAssignForm()

    # Build a set of member IDs who already have each qualification,
    # limited to the qualifications shown in the form dropdown,
    # so the template can show "already has this" indicators.
    existing_quals = {}
    qualification_qs = form.fields["qualification"].queryset
    qualified_mqs = MemberQualification.objects.filter(
        is_qualified=True,
        qualification__in=qualification_qs,
        member__in=form.fields["members"].queryset,
    ).values_list("qualification_id", "member_id")
    for qualification_id, member_id in qualified_mqs:
        existing_quals.setdefault(qualification_id, set()).add(member_id)

    return render(
        request,
        "instructors/bulk_assign_qualification.html",
        {
            "form": form,
            "existing_quals": {str(k): list(v) for k, v in existing_quals.items()},
        },
    )
