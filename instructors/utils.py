"""Helpers shared by the instruction views, commands and signal receivers.

Student Progress Report (SPR) tracking: a flight calls for a report when it
has both a pilot and an instructor and its logsheet is finalized, and it is
matched to an ``InstructionReport`` by instructor, student and date.
``get_overdue_sprs`` and ``get_instructor_has_overdue_sprs`` apply the same
window, flights from 7 to ``max_days`` days old; the second is an ``EXISTS``
query for request-time use. Both count a flight's age from the club's date
(``siteconfig.timezone_utils.get_club_today``) unless given ``as_of_date``,
so the reminder job and the display agree on the day whatever the server's
time zone. ``get_overdue_sprs`` returns one entry per flight, labelled by
``get_spr_escalation_level``, whose top level depends on ``max_days``.
``get_pending_sprs_for_date`` returns one entry per instructor and student.
``get_outstanding_sprs`` returns every report still owed, pending and
overdue, one entry per instructor, student and date; it is what the
consolidated in-app notice lists, and ``get_instructor_has_outstanding_sprs``
is its ``EXISTS`` form. How that notice and the reminder e-mails are tracked
is in ``instructors.spr_reminders``. The two ``*_NOTIFICATION_FRAGMENT``
substrings recognise the reminder notifications written before that
tracking existed; no notification written now contains either, and changing
them stops those older notifications from matching.

Logbook time: ``classify_logbook_flight_minutes`` sorts one flight's
minutes into dual, solo, PIC and instruction given, while
``get_logbook_glider_time_summary`` and ``get_flight_summary_for_member``
total flights with ORM filters of their own. Their rules are not identical,
so check all three when changing one.

``update_student_progress_snapshot`` recomputes a student's
``StudentProgressSnapshot`` from the report, session and score rows stored
when it is called. Solo progress counts lessons with a ``far_requirement``
scored 3 or above (compared as strings); checkride progress counts lessons
with a ``pts_reference`` scored 4. Its callers include the receivers in
``instructors.signals`` and the ``backfill_student_progress_snapshot``
command.

``send_instruction_report_email`` mails the report to the student, with a CC
to ``settings.INSTRUCTORS_MAILING_LIST`` when that holds an address and to
``instructors@`` the site's domain otherwise. It returns 0 without raising
when the student has no e-mail address or the send fails.
"""

# instructors/utils.py

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q, Sum, Value
from django.db.models.fields import DurationField
from django.db.models.functions import Coalesce
from django.template.loader import render_to_string
from django.utils import timezone

from logsheet.models import Flight
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import build_absolute_url, get_canonical_url

from .models import (
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    StudentProgressSnapshot,
    TrainingLesson,
)

logger = logging.getLogger(__name__)

OVERDUE_SPR_NOTIFICATION_FRAGMENT = "overdue Student Progress Report"
PENDING_SPR_NOTIFICATION_FRAGMENT = "pending Student Progress Report"

# Days between two scheduled runs of ``notify_late_sprs``. The job is weekly
# in every deployment: ``k8s-cronjobs.yaml``, the gke-deploy role's
# ``templates/k8s-cronjobs.yml.j2`` and ``m2s_scheduled_jobs`` in the m2s-app
# role's ``defaults/main.yml``. A schedule with another interval needs this
# changed with it, or FINAL lands on the wrong run.
SPR_REMINDER_INTERVAL_DAYS = 7


def get_student_lesson_max_scores(student):
    """Collect numeric lesson maxima across flight and ground history in two queries."""
    max_scores = {}
    score_sets = (
        GroundLessonScore.objects.filter(session__student=student)
        .order_by()
        .values_list("lesson_id", "score"),
        LessonScore.objects.filter(report__student=student)
        .order_by()
        .values_list("lesson_id", "score"),
    )
    for scores in score_sets:
        for lesson_id, score in scores:
            if score and score != "!" and score.isdigit():
                max_scores[lesson_id] = max(max_scores.get(lesson_id, 0), int(score))
    return {lesson_id: str(score) for lesson_id, score in max_scores.items()}


def get_spr_final_from_days(max_days):
    """Return the lowest age in days at which a report is ``FINAL``.

    See ``get_spr_escalation_level``. The result is 7 or less when
    ``max_days`` is 13 or less; a report is overdue from 7 days, so every
    overdue report is then ``FINAL``.
    """
    return max_days - SPR_REMINDER_INTERVAL_DAYS + 1


def get_spr_escalation_level(days_outstanding, max_days):
    """Return the escalation level of a report outstanding for that many days.

    ``max_days`` is the look-back of the run that is asking, the same value
    it gives ``get_overdue_sprs``. A report is ``FINAL`` when a run
    ``SPR_REMINDER_INTERVAL_DAYS`` later would no longer find it, that is
    from ``get_spr_final_from_days(max_days)`` days on. On the weekly
    schedule that is the last run to include the report, whichever weekday
    the flight was on. Below that age the level is ``NOTICE`` from 7 days,
    ``REMINDER`` from 14, ``WARNING`` from 21 and ``URGENT`` from 25.

    A level whose threshold is not below the ``FINAL`` age is never returned:
    with ``max_days`` of 30 ``FINAL`` starts at 24 days, so there is no
    ``URGENT``; it appears from a ``max_days`` of 32.

    The rule is about ages, not about runs. A run on another day of the week
    labels the same report ``FINAL`` too, as does each run of a job run more
    often than the interval, and a report whose last weekly run does not
    happen is never labelled ``FINAL``.
    """
    if days_outstanding >= get_spr_final_from_days(max_days):
        return "FINAL"
    if days_outstanding >= 25:
        return "URGENT"
    if days_outstanding >= 21:
        return "WARNING"
    if days_outstanding >= 14:
        return "REMINDER"
    return "NOTICE"


def get_overdue_sprs(max_days=30, as_of_date=None, instructor=None):
    """Return overdue SPR data grouped by instructor.

    A flight is considered overdue when it is from 7 to ``max_days`` days old
    on ``as_of_date`` (default: the club's date today), its logsheet is
    finalized and no InstructionReport exists for the same instructor,
    student and flight date. Each entry has the flight, the student, the
    flight date, ``days_outstanding`` (the flight's age in days) and
    ``escalation_level`` (``get_spr_escalation_level`` for that age and this
    ``max_days``).
    """
    as_of = as_of_date or get_club_today()
    cutoff_date = as_of - timedelta(days=max_days)
    overdue_cutoff = as_of - timedelta(days=7)

    if overdue_cutoff < cutoff_date:
        return {}

    flights_qs = Flight.objects.filter(
        instructor__isnull=False,
        pilot__isnull=False,
        logsheet__finalized=True,
        logsheet__log_date__gte=cutoff_date,
        logsheet__log_date__lte=overdue_cutoff,
    )

    if instructor is not None:
        flights_qs = flights_qs.filter(instructor=instructor)

    flights = list(
        flights_qs.select_related("instructor", "pilot", "logsheet").order_by(
            "logsheet__log_date", "instructor", "pilot"
        )
    )

    if not flights:
        return {}

    report_qs = InstructionReport.objects.filter(
        report_date__gte=cutoff_date,
        report_date__lt=as_of,
    )

    if instructor is not None:
        report_qs = report_qs.filter(instructor=instructor)
    else:
        report_qs = report_qs.filter(
            instructor_id__in={flight.instructor_id for flight in flights}
        )

    existing_reports = set(
        report_qs.values_list("instructor_id", "student_id", "report_date")
    )

    overdue_by_instructor = {}
    for flight in flights:
        flight_date = flight.logsheet.log_date
        days_since_flight = (as_of - flight_date).days

        report_key = (flight.instructor_id, flight.pilot_id, flight_date)
        if report_key in existing_reports:
            continue

        overdue_by_instructor.setdefault(flight.instructor, []).append(
            {
                "flight": flight,
                "student": flight.pilot,
                "days_outstanding": days_since_flight,
                "escalation_level": get_spr_escalation_level(
                    days_since_flight, max_days
                ),
                "flight_date": flight_date,
            }
        )

    return overdue_by_instructor


def get_pending_sprs_for_date(flight_date, instructor=None):
    """Return pending SPR data grouped by instructor for a specific flight date.

    A flight is considered pending when its logsheet is finalized, it has both a
    pilot and instructor, and no InstructionReport exists for the same
    instructor, student, and flight date. Multiple flights for the same
    instructor/student/date are consolidated into a single reminder entry.
    """
    flights_qs = Flight.objects.filter(
        instructor__isnull=False,
        pilot__isnull=False,
        logsheet__finalized=True,
        logsheet__log_date=flight_date,
    )

    if instructor is not None:
        flights_qs = flights_qs.filter(instructor=instructor)

    flights = list(
        flights_qs.select_related("instructor", "pilot", "logsheet").order_by(
            "instructor", "pilot"
        )
    )

    if not flights:
        return {}

    report_qs = InstructionReport.objects.filter(report_date=flight_date)
    if instructor is not None:
        report_qs = report_qs.filter(instructor=instructor)
    else:
        report_qs = report_qs.filter(
            instructor_id__in={flight.instructor_id for flight in flights}
        )

    existing_reports = set(
        report_qs.values_list("instructor_id", "student_id", "report_date")
    )

    pending_by_instructor = {}
    seen = set()
    for flight in flights:
        report_key = (flight.instructor_id, flight.pilot_id, flight_date)
        if report_key in seen:
            continue
        seen.add(report_key)

        if report_key in existing_reports:
            continue

        pending_by_instructor.setdefault(flight.instructor, []).append(
            {
                "flight": flight,
                "student": flight.pilot,
                "flight_date": flight_date,
            }
        )

    return pending_by_instructor


def get_instructor_overdue_spr_count(instructor, max_days=30, as_of_date=None):
    """Return overdue SPR count for a single instructor."""
    overdue = get_overdue_sprs(
        max_days=max_days,
        as_of_date=as_of_date,
        instructor=instructor,
    )
    return len(overdue.get(instructor, []))


def get_instructor_has_overdue_sprs(instructor, max_days=30, as_of_date=None):
    """Return True when instructor has at least one overdue SPR.

    This uses a DB-side EXISTS check and avoids materializing full overdue
    flight/report datasets in Python for request-time checks. Ages are
    counted from ``as_of_date``, by default the club's date today, as in
    ``get_overdue_sprs``; reading that date costs one query and raises when
    the stored ``SiteConfiguration.club_timezone`` is not a time zone.
    """
    if not instructor:
        return False

    as_of = as_of_date or get_club_today()
    cutoff_date = as_of - timedelta(days=max_days)
    overdue_cutoff = as_of - timedelta(days=7)

    if overdue_cutoff < cutoff_date:
        return False

    report_exists = InstructionReport.objects.filter(
        instructor_id=OuterRef("instructor_id"),
        student_id=OuterRef("pilot_id"),
        report_date=OuterRef("logsheet__log_date"),
    )

    return (
        Flight.objects.filter(
            instructor=instructor,
            pilot__isnull=False,
            logsheet__finalized=True,
            logsheet__log_date__gte=cutoff_date,
            logsheet__log_date__lte=overdue_cutoff,
        )
        .annotate(has_report=Exists(report_exists))
        .filter(has_report=False)
        .exists()
    )


def _unreported_flights(as_of, max_days, instructor=None):
    """Return the instruction flights with no report, 0 to ``max_days`` days old.

    A queryset of flights on finalized logsheets that have a pilot and an
    instructor and no ``InstructionReport`` for that instructor, student and
    date; one instructor's when ``instructor`` is given.
    """
    report_exists = InstructionReport.objects.filter(
        instructor_id=OuterRef("instructor_id"),
        student_id=OuterRef("pilot_id"),
        report_date=OuterRef("logsheet__log_date"),
    )
    flights = Flight.objects.filter(
        instructor__isnull=False,
        pilot__isnull=False,
        logsheet__finalized=True,
        logsheet__log_date__gte=as_of - timedelta(days=max_days),
        logsheet__log_date__lte=as_of,
    )
    if instructor is not None:
        flights = flights.filter(instructor=instructor)
    return flights.filter(~Exists(report_exists))


def get_outstanding_sprs(max_days=30, as_of_date=None, instructor=None):
    """Return every report still owed, pending and overdue, by instructor.

    What the consolidated in-app notice lists: the reports for flights on
    finalized logsheets from ``as_of_date`` (default: the club's date today)
    back to ``max_days`` days before it, the day itself included. Each
    entry is one report (an instructor, a student and a flight date, however
    many flights) with ``student``, ``flight_date``, ``days_outstanding``
    and ``escalation_level``: ``get_spr_escalation_level`` for that age and
    this ``max_days`` from 7 days on, ``None`` below. Entries are ordered by
    flight date, oldest first.
    """
    as_of = as_of_date or get_club_today()
    flights = (
        _unreported_flights(as_of, max_days, instructor)
        .select_related("instructor", "pilot", "logsheet")
        .order_by("logsheet__log_date", "pilot__last_name", "pilot__first_name", "pk")
    )
    outstanding = {}
    seen = set()
    for flight in flights:
        flight_date = flight.logsheet.log_date
        key = (flight.instructor_id, flight.pilot_id, flight_date)
        if key in seen:
            continue
        seen.add(key)
        age = (as_of - flight_date).days
        outstanding.setdefault(flight.instructor, []).append(
            {
                "student": flight.pilot,
                "flight_date": flight_date,
                "days_outstanding": age,
                "escalation_level": (
                    get_spr_escalation_level(age, max_days) if age >= 7 else None
                ),
            }
        )
    return outstanding


def get_instructor_has_outstanding_sprs(instructor, max_days=30, as_of_date=None):
    """Return True when the instructor owes any report, pending or overdue.

    The ``EXISTS`` form of ``get_outstanding_sprs`` for request-time use,
    over the same flights. Reading the club's date costs one query when
    ``as_of_date`` is not given.
    """
    if not instructor:
        return False
    as_of = as_of_date or get_club_today()
    return _unreported_flights(as_of, max_days, instructor).exists()


def is_overdue_spr_notification_message(message):
    """Return True when a notification message is an overdue SPR reminder."""
    return OVERDUE_SPR_NOTIFICATION_FRAGMENT in (message or "")


####################################################
# get_flight_summary_for_member
#
# Generates a per-glider summary of flight activity for the given member,
# aggregating counts, total durations, and most recent dates for solo,
# dual (with instructor), given (instructor) and total flights.
#
# Parameters:
# - member: Member instance acting as either pilot or instructor.
#
# Returns:
# - List of dicts, one per glider (identified by n_number), plus a 'Totals' row:
#     {
#       'n_number': str,
#       'solo_count': int,
#       'solo_time': str ("H:MM"),
#       'solo_last': date,
#       'with_count': int,
#       'with_time': str,
#       'with_last': date,
#       'given_count': int,
#       'given_time': str,
#       'given_last': date,
#       'total_count': int,
#       'total_time': str,
#       'total_last': date,
#     }
####################################################
def get_flight_summary_for_member(member):
    pilot_qs = Flight.objects.filter(pilot=member, glider__isnull=False)

    def summarize(qs, prefix, extra_filter=None):
        """
        Helper to aggregate a queryset of Flight objects:
        - Count of flights (prefix_count)
        - Sum of durations with zero fallback (prefix_time)
        - Maximum log_date (prefix_last)
        """
        if extra_filter:
            qs = qs.filter(**extra_filter)
        return qs.values(n_number=F("glider__n_number")).annotate(
            **{
                f"{prefix}_count": Count("id"),
                f"{prefix}_time": Coalesce(
                    Sum("duration"),
                    Value(timedelta(0), output_field=DurationField()),
                    output_field=DurationField(),
                ),
                f"{prefix}_last": Max("logsheet__log_date"),
            }
        )

    solo = summarize(pilot_qs, "solo", {"instructor__isnull": True})
    with_i = summarize(pilot_qs, "with", {"instructor__isnull": False})
    given = summarize(
        Flight.objects.filter(instructor=member, glider__isnull=False), "given"
    )
    total = summarize(pilot_qs, "total")

    # Merge all prefixes into a dict keyed by n_number
    data = {}
    for qs in (solo, with_i, given, total):
        for row in qs:
            data.setdefault(row["n_number"], {}).update(row)

    # Prepare defaults template (used for missing keys - must be separate from totals)
    defaults: dict = {}
    for field in ("solo", "with", "given", "total"):
        defaults[f"{field}_count"] = 0
        defaults[f"{field}_time"] = timedelta(0)
        defaults[f"{field}_last"] = None

    # Prepare totals accumulator
    flights_summary: list[dict] = []
    totals: dict = {"n_number": "Totals"}
    totals.update(defaults.copy())

    for n in sorted(data):
        row = data[n]
        # Ensure missing keys get default values (use defaults, not totals!)
        for k, v in defaults.items():
            row.setdefault(k, v)
        flights_summary.append(row)
        # Accumulate into totals
        for field in ("solo", "with", "given", "total"):
            totals[f"{field}_count"] += row[f"{field}_count"]
            totals[f"{field}_time"] += row[f"{field}_time"]
            last = row[f"{field}_last"]
            if last and (
                totals[f"{field}_last"] is None or last > totals[f"{field}_last"]
            ):
                totals[f"{field}_last"] = last

    flights_summary.append(totals)

    # Format durations as "H:MM"
    for row in flights_summary:
        for prefix in ("solo", "with", "given", "total"):
            dur = row.get(f"{prefix}_time")
            if isinstance(dur, timedelta):
                total_minutes = int(dur.total_seconds() // 60)
                h, m = divmod(total_minutes, 60)
                row[f"{prefix}_time"] = f"{h}:{m:02d}"
            else:
                row[f"{prefix}_time"] = ""

    return flights_summary


def is_logbook_rated_dual_flight(flight_date, rating_date):
    """Return True when an instructor flight should also count toward PIC as rated dual."""
    return bool(rating_date and flight_date and flight_date >= rating_date)


def has_logbook_instructor_context(flight):
    """Return True when a flight includes any instructor source (FK or imported name)."""
    return bool(
        flight.instructor_id
        or (flight.guest_instructor_name and flight.guest_instructor_name.strip())
        or (flight.legacy_instructor_name and flight.legacy_instructor_name.strip())
    )


def classify_logbook_flight_minutes(flight, member_id, rating_date):
    """Classify one flight's minutes into logbook buckets for a member."""
    flight_date = flight.logsheet.log_date if flight.logsheet else None
    duration_m = int(flight.duration.total_seconds() // 60) if flight.duration else 0

    is_pilot = flight.pilot_id == member_id
    is_instructor = flight.instructor_id == member_id
    is_tow_pilot = flight.tow_pilot_id == member_id
    is_passenger = flight.passenger_id == member_id

    dual_m = 0
    solo_m = 0
    pic_m = 0
    inst_m = 0

    if is_pilot:
        if has_logbook_instructor_context(flight):
            dual_m += duration_m
            if is_logbook_rated_dual_flight(flight_date, rating_date):
                pic_m += duration_m
        else:
            if (
                not flight.passenger_id
                and not flight.passenger_name
                and not flight.legacy_passenger_name
            ):
                solo_m += duration_m
            pic_m += duration_m
    elif is_instructor:
        inst_m += duration_m
        pic_m += duration_m
    elif is_tow_pilot:
        # Tow pilot time is command time in the tow aircraft.
        pic_m += duration_m

    return {
        "is_pilot": is_pilot,
        "is_instructor": is_instructor,
        "is_tow_pilot": is_tow_pilot,
        "is_passenger": is_passenger,
        "duration_m": duration_m,
        "dual_m": dual_m,
        "solo_m": solo_m,
        "pic_m": pic_m,
        "inst_m": inst_m,
    }


def get_logbook_glider_time_summary(member):
    """Build an all-time, per-make/model glider time summary for logbook display."""

    def format_minutes(minutes):
        hours, mins = divmod(int(minutes), 60)
        return f"{hours}:{mins:02d}"

    rating_date = getattr(member, "private_glider_checkride_date", None)

    empty_duration = Value(timedelta(0), output_field=DurationField())
    instructor_present_filter = (
        Q(instructor__isnull=False)
        | (Q(guest_instructor_name__isnull=False) & ~Q(guest_instructor_name=""))
        | (Q(legacy_instructor_name__isnull=False) & ~Q(legacy_instructor_name=""))
    )
    dual_filter = Q(pilot=member) & instructor_present_filter
    # Solo = no instructor AND no passenger of any kind (member, name, or legacy).
    # legacy_passenger_name is nullable, so use the isnull/blank pattern.
    solo_filter = (
        Q(pilot=member)
        & ~instructor_present_filter
        & Q(passenger__isnull=True)
        & Q(passenger_name="")
        & (Q(legacy_passenger_name__isnull=True) | Q(legacy_passenger_name=""))
    )
    instruction_given_filter = Q(instructor=member)
    total_filter = Q(pilot=member) | Q(instructor=member)
    rated_dual_filter = Q(pk__in=[])
    if rating_date:
        rated_dual_filter = dual_filter & Q(logsheet__log_date__gte=rating_date)

    grouped = (
        Flight.objects.filter(total_filter)
        .values("glider__make", "glider__model")
        .annotate(
            dual_received_count=Count("id", filter=dual_filter),
            dual_received_duration=Coalesce(
                Sum("duration", filter=dual_filter),
                empty_duration,
                output_field=DurationField(),
            ),
            solo_count=Count("id", filter=solo_filter),
            solo_duration=Coalesce(
                Sum("duration", filter=solo_filter),
                empty_duration,
                output_field=DurationField(),
            ),
            instruction_given_count=Count("id", filter=instruction_given_filter),
            instruction_given_duration=Coalesce(
                Sum("duration", filter=instruction_given_filter),
                empty_duration,
                output_field=DurationField(),
            ),
            rated_dual_pic_count=Count("id", filter=rated_dual_filter),
            rated_dual_pic_duration=Coalesce(
                Sum("duration", filter=rated_dual_filter),
                empty_duration,
                output_field=DurationField(),
            ),
            total_count=Count("id"),
            total_duration=Coalesce(
                Sum("duration"),
                empty_duration,
                output_field=DurationField(),
            ),
        )
        .order_by("glider__make", "glider__model")
    )

    rows = []
    totals = {
        "make_model": "Totals",
        "dual_received_count": 0,
        "dual_received_m": 0,
        "solo_count": 0,
        "solo_m": 0,
        "instruction_given_count": 0,
        "instruction_given_m": 0,
        "pic_summary_count": 0,
        "pic_summary_m": 0,
        "total_count": 0,
        "total_m": 0,
    }

    for grouped_row in grouped:
        make = (grouped_row.get("glider__make") or "").strip()
        model = (grouped_row.get("glider__model") or "").strip()
        make_model = " ".join(part for part in (make, model) if part).strip()
        if not make_model:
            make_model = "Private"

        dual_received_count = grouped_row["dual_received_count"]
        dual_received_m = int(
            grouped_row["dual_received_duration"].total_seconds() // 60
        )
        solo_count = grouped_row["solo_count"]
        solo_m = int(grouped_row["solo_duration"].total_seconds() // 60)
        instruction_given_count = grouped_row["instruction_given_count"]
        instruction_given_m = int(
            grouped_row["instruction_given_duration"].total_seconds() // 60
        )
        rated_dual_for_pic_count = grouped_row["rated_dual_pic_count"]
        rated_dual_for_pic_m = int(
            grouped_row["rated_dual_pic_duration"].total_seconds() // 60
        )
        total_count = grouped_row["total_count"]
        total_m = int(grouped_row["total_duration"].total_seconds() // 60)

        pic_summary_count = (
            solo_count + instruction_given_count + rated_dual_for_pic_count
        )
        pic_summary_m = solo_m + instruction_given_m + rated_dual_for_pic_m

        row = {
            "make_model": make_model,
            "dual_received_count": dual_received_count,
            "dual_received_m": dual_received_m,
            "solo_count": solo_count,
            "solo_m": solo_m,
            "instruction_given_count": instruction_given_count,
            "instruction_given_m": instruction_given_m,
            "pic_summary_count": pic_summary_count,
            "pic_summary_m": pic_summary_m,
            "total_count": total_count,
            "total_m": total_m,
            "dual_received": format_minutes(dual_received_m),
            "solo": format_minutes(solo_m),
            "instruction_given": format_minutes(instruction_given_m),
            "pic_summary": format_minutes(pic_summary_m),
            "total": format_minutes(total_m),
        }
        rows.append(row)

        totals["dual_received_count"] += row["dual_received_count"]
        totals["dual_received_m"] += row["dual_received_m"]
        totals["solo_count"] += row["solo_count"]
        totals["solo_m"] += row["solo_m"]
        totals["instruction_given_count"] += row["instruction_given_count"]
        totals["instruction_given_m"] += row["instruction_given_m"]
        totals["pic_summary_count"] += row["pic_summary_count"]
        totals["pic_summary_m"] += row["pic_summary_m"]
        totals["total_count"] += row["total_count"]
        totals["total_m"] += row["total_m"]

    if rows:
        totals.update(
            {
                "dual_received": format_minutes(totals["dual_received_m"]),
                "solo": format_minutes(totals["solo_m"]),
                "instruction_given": format_minutes(totals["instruction_given_m"]),
                "pic_summary": format_minutes(totals["pic_summary_m"]),
                "total": format_minutes(totals["total_m"]),
            }
        )
        rows.append(totals)

    return rows


def lock_student_progress_snapshot(student):
    """Return the student's snapshot row, locked until the transaction ends.

    Creates the row if the student has none. Must be called inside
    ``transaction.atomic()``. Callers that are about to change a student's
    training records take this lock first, so that two of them working on
    the same student run one after the other and the later one recomputes
    from everything the earlier one committed.
    """
    StudentProgressSnapshot.objects.get_or_create(student=student)
    return StudentProgressSnapshot.objects.select_for_update().get(student=student)


####################################################
# update_student_progress_snapshot
#
# Recomputes (or creates) a StudentProgressSnapshot for the given student.
# - sessions: total number of InstructionReport + GroundInstruction entries
# - solo_progress: fraction of solo-required lessons with score ≥3
# - checkride_progress: fraction of rating-required lessons with score ==4
#
# Automatically updates last_updated timestamp.
####################################################
def update_student_progress_snapshot(student):
    """Recompute and save the student's progress snapshot, and return it.

    Runs in ``transaction.atomic()`` and takes the lock on the student's
    snapshot row first, so concurrent recomputes for one student take
    turns. Called inside a caller's transaction, the lock is held until
    that transaction ends.
    """
    with transaction.atomic():
        return _update_locked_student_progress_snapshot(student)


def _update_locked_student_progress_snapshot(student):
    # The lock makes concurrent recomputes for one student take turns. A
    # recompute reads several aggregates before it writes; without the lock a
    # slower one could store counts that predate a faster one's (Issue #1257).
    snapshot = lock_student_progress_snapshot(student)

    # 1. Session counting
    report_sessions = InstructionReport.objects.filter(student=student).count()
    ground_sessions = GroundInstruction.objects.filter(student=student).count()
    snapshot.sessions = report_sessions + ground_sessions

    # 2. Identify required lesson IDs
    lessons = list(TrainingLesson.objects.all())
    solo_ids = [lesson.id for lesson in lessons if lesson.far_requirement]
    rating_ids = [lesson.id for lesson in lessons if lesson.is_required_for_private()]

    solo_total = len(solo_ids)
    rating_total = len(rating_ids)

    # 3. Collect completed lesson IDs from both scoring tables
    ls_solo = set(
        LessonScore.objects.filter(
            report__student=student, lesson_id__in=solo_ids, score__gte="3"
        ).values_list("lesson_id", flat=True)
    )
    gs_solo = set(
        GroundLessonScore.objects.filter(
            session__student=student, lesson_id__in=solo_ids, score__gte="3"
        ).values_list("lesson_id", flat=True)
    )

    ls_rating = set(
        LessonScore.objects.filter(
            report__student=student, lesson_id__in=rating_ids, score="4"
        ).values_list("lesson_id", flat=True)
    )
    gs_rating = set(
        GroundLessonScore.objects.filter(
            session__student=student, lesson_id__in=rating_ids, score="4"
        ).values_list("lesson_id", flat=True)
    )

    # 4. Compute progress ratios
    solo_done = ls_solo.union(gs_solo)
    rating_done = ls_rating.union(gs_rating)

    snapshot.solo_progress = (len(solo_done) / solo_total) if solo_total else 0.0
    snapshot.checkride_progress = (
        (len(rating_done) / rating_total) if rating_total else 0.0
    )

    # 5. Save and timestamp
    snapshot.last_updated = timezone.now()
    snapshot.save()
    return snapshot


####################################################
# send_instruction_report_email
#
# Sends an email to the student with their instruction report.
# Optionally CCs the instructors mailing list if configured.
#
# Parameters:
# - report: InstructionReport instance
# - is_update: Boolean indicating if this is an update to an existing report
# - new_qualifications: Optional list of MemberQualification instances
#   that were awarded during this instruction session
#
# Returns:
# - int: Number of emails sent (0 or 1)
####################################################
def send_instruction_report_email(report, is_update=False, new_qualifications=None):
    """Send instruction report email to student and optionally CC instructors."""
    if not report.student.email:
        logger.warning(
            f"Cannot send instruction report email: student {report.student!s} has no email"
        )
        return 0

    # Get site configuration
    config = SiteConfiguration.objects.first()
    club_name = config.club_name if config else "Manage2Soar"
    domain_name = config.domain_name if config else "manage2soar.com"

    # Build URLs using canonical URL helpers
    site_url = get_canonical_url()
    logbook_url = build_absolute_url(
        f"/instructors/instruction-record/{report.student.id}/"
    )

    # Get club logo URL if available (uses helper for proper absolute URL)
    club_logo_url = get_absolute_club_logo_url(config)

    # Get lesson scores for this report
    lesson_scores = report.lesson_scores.select_related("lesson").order_by(
        "lesson__sort_key"
    )

    # Build email context
    context = {
        "student": report.student,
        "instructor": report.instructor,
        "report_date": report.report_date,
        "report_text": report.report_text,
        "is_simulator": report.simulator,
        "is_update": is_update,
        "lesson_scores": lesson_scores,
        "new_qualifications": new_qualifications or [],
        "club_name": club_name,
        "club_logo_url": club_logo_url,
        "site_url": site_url,
        "logbook_url": logbook_url,
    }

    # Render email templates
    html_message = render_to_string(
        "instructors/emails/instruction_report.html", context
    )
    text_message = render_to_string(
        "instructors/emails/instruction_report.txt", context
    )

    # Build subject line
    subject_prefix = "Updated: " if is_update else ""
    subject = (
        f"{subject_prefix}Instruction Report - "
        f"{report.student.first_name} {report.student.last_name} - "
        f"{report.report_date.strftime('%B %d, %Y')}"
    )

    # Get from email
    from_email = f"noreply@{domain_name}"

    # Check for instructors mailing list to CC
    # Use the mailing list alias (e.g., instructors@skylinesoaring.org) instead of
    # expanding to individual subscriber emails. This allows the mail server to handle
    # the distribution and ensures the alias appears in the CC field.
    cc_emails = []
    try:
        # Try to get from settings first, otherwise construct from domain
        instructors_list = getattr(settings, "INSTRUCTORS_MAILING_LIST", "")
        if instructors_list and "@" in instructors_list:
            cc_emails = [instructors_list]
        elif config and config.domain_name:
            cc_emails = [f"instructors@{config.domain_name}"]
        else:
            # Fallback to default (shouldn't happen in production)
            cc_emails = [f"instructors@{domain_name}"]
    except Exception as e:
        logger.warning(f"Could not construct instructors mailing list address: {e!s}")

    # Send the email
    try:
        send_mail(
            subject=subject,
            message=text_message,
            from_email=from_email,
            recipient_list=[report.student.email],
            html_message=html_message,
            cc=cc_emails if cc_emails else None,
        )
        cc_info = f" (CC: {', '.join(cc_emails)})" if cc_emails else ""
        logger.info(f"Sent instruction report email to {report.student.email}{cc_info}")
        return 1
    except Exception as e:
        logger.exception(f"Failed to send instruction report email: {e!s}")
        return 0
