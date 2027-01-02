"""Signal receivers for instruction records, qualifications and badges.

Imported from ``InstructorsConfig.ready``; see ``instructors.apps`` for when
that import is skipped.

The notification receivers create an in-app ``Notification`` for the student
or member when an ``InstructionReport``, ``GroundInstruction``,
``MemberQualification`` or ``members.MemberBadge`` is saved, on updates as
well as creates. A notification is skipped when the user already has an
undismissed one with the same message text. These receivers log and swallow
their exceptions. The instruction-report one also writes inside its own
``atomic`` block, so that a database error there does not poison the
caller's transaction.

``refresh_spr_notice_on_report`` runs on every ``InstructionReport`` save
and does two things, each in an ``atomic`` block of its own. First it
brings the instructor's consolidated SPR notice up to date
(``instructors.spr_reminders.refresh_spr_notice``): the filed report leaves
its text, and the notice is dismissed when nothing is outstanding. It never
writes a notice for an instructor who has none, and dismisses the
instructor's text-based reminders when it leaves a current notice. Then,
for saves whose report date is at least seven days before the club's date
(``siteconfig.timezone_utils.get_club_today``), it dismisses the
text-based overdue-SPR notifications, found by
``OVERDUE_SPR_NOTIFICATION_FRAGMENT`` in the message, once
``get_instructor_has_overdue_sprs`` reports none left. An error in either
step, such as a ``club_timezone`` that is not a time zone, is logged with
the instructor's and the report's primary keys and swallowed: the save of
the report is unaffected, what that step would have changed stays as it
was, and the other step still runs.

Other receivers keep ``StudentProgressSnapshot`` current (Issue #1335). A
save or delete of an ``InstructionReport``, ``GroundInstruction``,
``LessonScore`` or ``GroundLessonScore`` notes the student it affects, and
``instructors.utils.update_student_progress_snapshot`` runs for each noted
student once the transaction has committed, or at once when there is none.
The recompute is therefore never part of the transaction that wrote the
rows: it sees all of them, it takes the lock on the student's snapshot row
while holding no other lock, and its failure is logged without affecting
the write. These receivers return early when ``is_safe_to_run_signals`` is
false, which includes runs where ``sys.argv`` has an element exactly equal
to ``test`` or ``pytest``. The notification receivers do not consult it.

Model signals are not sent by ``QuerySet.update()``, ``bulk_create``,
``bulk_update`` or raw SQL, so those leave the snapshot as it was; the
``backfill_student_progress_snapshot`` command recomputes the snapshots of
all active members. ``QuerySet.delete()`` does send them.
"""

import logging
import sys
import threading

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.urls import NoReverseMatch, reverse

from notifications.models import Notification
from siteconfig.timezone_utils import get_club_today

from .models import (
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    MemberQualification,
)
from .spr_reminders import refresh_spr_notice
from .utils import (
    OVERDUE_SPR_NOTIFICATION_FRAGMENT,
    get_instructor_has_overdue_sprs,
    update_student_progress_snapshot,
)

logger = logging.getLogger(__name__)


def _create_notification_if_not_exists(user, message, url=None):
    # Simple message-based dedupe: if an undismissed notification exists with the
    # same message, don't create another. Messages include actor/instructor and date
    # so multiple instructors on the same day create separate messages.
    if Notification.objects.filter(
        user=user, dismissed=False, message=message
    ).exists():
        logger.debug(
            "Notification suppressed (duplicate) for user=%s", getattr(user, "pk", None)
        )
        return None
    return Notification.objects.create(user=user, message=message, url=url)


@receiver(post_save, sender=InstructionReport)
def notify_student_on_instruction_report(sender, instance, created, **kwargs):
    try:
        student = instance.student
        instructor = instance.instructor

        # Handle date formatting safely
        try:
            date_str = instance.report_date.isoformat()
        except AttributeError:
            # Handle case where report_date might be a string already
            date_str = str(instance.report_date)

        message = f"{instructor.full_display_name} has added or updated the instruction record for {date_str}."
        # Build a link to the member's instruction-record page and anchor to
        # the recorded date (so the member sees the record inside the normal
        # page with site chrome/CSS/JS). Example:
        # /instructors/instruction-record/<member_id>/#flight-2025-10-11
        url = None
        try:
            date_str = instance.report_date.isoformat()
        except Exception:
            date_str = None

        try:
            base = (
                reverse("instructors:member_instruction_record", args=[student.pk])
                if student
                else None
            )
            if base and date_str:
                url = f"{base}#flight-{date_str}"
            else:
                url = base
        except NoReverseMatch:
            try:
                url = (
                    reverse("members:member_view", args=[student.pk])
                    if student
                    else None
                )
            except NoReverseMatch:
                url = None
        try:
            # Isolate the notification write in a savepoint.  This signal runs
            # inside whatever transaction created the report (e.g. the written
            # test submission finalization); a database error here would poison
            # that enclosing transaction even though it is swallowed below,
            # rolling back the whole submission on the next query.
            with transaction.atomic():
                _create_notification_if_not_exists(student, message, url=url)
        except Exception:
            logger.exception("notify_student_on_instruction_report failed")
            # Don't re-raise from signal handlers; swallowing prevents breaking
            # the main save operation (tests and production rely on this pattern).
            return
    except Exception:
        logger.exception("notify_student_on_instruction_report failed")
        # Don't re-raise from signal handlers; swallowing prevents breaking
        # the main save operation (tests and production rely on this pattern).
        return


@receiver(post_save, sender=InstructionReport)
def refresh_spr_notice_on_report(sender, instance, **kwargs):
    """Update the instructor's SPR notice, and retire text-based reminders.

    Two steps that do not depend on each other: an error in one is logged
    with the instructor's and the report's primary keys and swallowed, like
    those of the other receivers here, and the other step still runs.
    """
    if not instance.instructor_id:
        return

    try:
        # In a savepoint, so that a database error swallowed here does not
        # poison the transaction that saved the report.
        with transaction.atomic():
            refresh_spr_notice(instance.instructor)
    except Exception:
        # The save of the report is unaffected; the notice stays as it was.
        logger.exception(
            "refresh_spr_notice_on_report failed to update the notice for "
            "instructor %s, report %s",
            instance.instructor_id,
            instance.pk,
        )

    # The text-based reminders are about overdue reports only, which have
    # a date.
    if not instance.report_date:
        return
    try:
        # In a savepoint, like the refresh above. The date check is inside
        # it because reading the club's date is a query too.
        with transaction.atomic():
            # Overdue reminders only concern reports at least 7 days old.
            if (get_club_today() - instance.report_date).days < 7:
                return

            overdue_notification_qs = Notification.objects.filter(
                user_id=instance.instructor_id,
                dismissed=False,
                message__contains=OVERDUE_SPR_NOTIFICATION_FRAGMENT,
            )
            if not overdue_notification_qs.exists():
                return

            if get_instructor_has_overdue_sprs(instance.instructor):
                return

            overdue_notification_qs.update(dismissed=True)
    except Exception:
        # The save of the report is unaffected; the text-based reminders
        # stay undismissed.
        logger.exception(
            "refresh_spr_notice_on_report failed to retire text-based reminders "
            "for instructor %s, report %s",
            instance.instructor_id,
            instance.pk,
        )


@receiver(post_save, sender=GroundInstruction)
def notify_student_on_ground_instruction(sender, instance, created, **kwargs):
    try:
        student = instance.student
        instructor = instance.instructor
        date_str = instance.date.isoformat()
        message = f"A ground instruction session with {instructor.full_display_name} on {date_str} was recorded."
        # Link to the member's instruction-record page and anchor to the ground
        # instruction date so the student sees it in the full page (not modal).
        url = None
        try:
            base = (
                reverse("instructors:member_instruction_record", args=[student.pk])
                if student
                else None
            )
            if base:
                url = f"{base}#ground-{date_str}"
            else:
                url = None
        except NoReverseMatch:
            try:
                url = (
                    reverse("members:member_view", args=[student.pk])
                    if student
                    else None
                )
            except NoReverseMatch:
                url = None
        # In a savepoint: the ground instruction form saves the session inside
        # a transaction, and a database error swallowed here would otherwise
        # poison it and roll the session back on the next query.
        with transaction.atomic():
            _create_notification_if_not_exists(student, message, url=url)
    except Exception:
        logger.exception("notify_student_on_ground_instruction failed")
        # Avoid re-raising inside signal handlers
        return


@receiver(post_save, sender=MemberQualification)
def notify_member_on_qualification(sender, instance, created, **kwargs):
    try:
        member = instance.member
        instr = instance.instructor
        date_str = (
            instance.date_awarded.isoformat() if instance.date_awarded else "recently"
        )
        # qualification may be created with a qualification_id that doesn't
        # correspond to an existing ClubQualificationType in tests; guard access
        try:
            qual_name = instance.qualification.name
        except Exception:
            qual_name = (
                f"qualification #{getattr(instance, 'qualification_id', 'unknown')}"
            )

        message = f"You've been awarded the qualification {qual_name} by {instr.full_display_name if instr else 'the club'} on {date_str}."
        try:
            url = (
                reverse("members:member_profile", args=[member.pk]) if member else None
            )
        except NoReverseMatch:
            url = None
        _create_notification_if_not_exists(member, message, url=url)
    except Exception:
        logger.exception("notify_member_on_qualification failed")
        # Avoid re-raising inside signal handlers
        return


@receiver(post_save, sender="members.MemberBadge")
def notify_member_on_badge(sender, instance, created, **kwargs):
    try:
        member = instance.member
        badge = instance.badge
        date_str = (
            instance.date_awarded.isoformat()
            if getattr(instance, "date_awarded", None)
            else "recently"
        )
        message = f"You've received a new badge: {badge.name} on {date_str}."
        try:
            url = reverse("members:badge_board")
        except NoReverseMatch:
            url = None
        _create_notification_if_not_exists(member, message, url=url)
    except Exception:
        logger.exception("notify_member_on_badge failed")
        # Avoid re-raising inside signal handlers
        return


# instructors/signals.py


# Utility to check if it's safe to run signal DB code


def is_safe_to_run_signals():
    # When running management commands that perform schema/data operations
    # or test runs, we may want to avoid executing signal side-effects.
    # Note: many developers run tests with pytest (argv contains 'pytest'),
    # while Django's test runner uses 'test' in sys.argv. Check for both.
    return apps.ready and not any(
        cmd in sys.argv
        for cmd in [
            "makemigrations",
            "migrate",
            "collectstatic",
            "loaddata",
            "test",
            "pytest",
        ]
    )


####################################################
# Signal handlers for updating StudentProgressSnapshot
#
# Receivers on InstructionReport, GroundInstruction, LessonScore and
# GroundLessonScore note which students a save or delete affects. The
# snapshots are recomputed after the surrounding transaction commits.
####################################################

# Model -> the foreign key that leads to the snapshot's student: the student
# itself for the two parent models, the parent for the two score models.
_SNAPSHOT_OWNER_FIELD = {
    InstructionReport: "student_id",
    GroundInstruction: "student_id",
    LessonScore: "report_id",
    GroundLessonScore: "session_id",
}
_SNAPSHOT_MODELS = tuple(_SNAPSHOT_OWNER_FIELD)

# What still has to be recomputed, per thread and database alias. Database
# connections are per thread, and so is the transaction a write belongs to.
_pending_snapshot_refreshes = threading.local()


class _PendingSnapshotRefreshes:
    """Students, reports and ground sessions noted since the last recompute.

    Score rows are noted by their parent's id and turned into students when
    the recompute runs, which costs no query while the scores are written.
    """

    def __init__(self):
        self.student_ids = set()
        self.report_ids = set()
        self.session_ids = set()

    def note(self, model, owner_id):
        if owner_id is None:
            return
        if model is LessonScore:
            self.report_ids.add(owner_id)
        elif model is GroundLessonScore:
            self.session_ids.add(owner_id)
        else:
            self.student_ids.add(owner_id)

    def take(self):
        """Return the noted student, report and session ids and forget them."""
        noted = (self.student_ids, self.report_ids, self.session_ids)
        self.student_ids, self.report_ids, self.session_ids = set(), set(), set()
        return noted


def _pending_refreshes(using):
    by_alias = getattr(_pending_snapshot_refreshes, "by_alias", None)
    if by_alias is None:
        by_alias = _pending_snapshot_refreshes.by_alias = {}
    return by_alias.setdefault(using, _PendingSnapshotRefreshes())


def _schedule_snapshot_refresh(model, owner_ids, using):
    """Recompute the snapshots these rows belong to once the write is committed.

    Under autocommit the callback runs at once. Every call registers a
    callback, because Django drops the ones registered inside a savepoint
    that is rolled back; the first to run does all the work that was noted
    and the others find nothing left, so one transaction recomputes each
    student once. What was noted in a transaction that rolls back stays
    behind. It is recomputed with the next training record written on the
    same thread and database alias whose transaction commits (other commits
    register no callback here); that costs a recompute and changes nothing.
    """
    pending = _pending_refreshes(using)
    for owner_id in owner_ids:
        pending.note(model, owner_id)
    transaction.on_commit(lambda: _refresh_pending_snapshots(using), using=using)


def _refresh_pending_snapshots(using):
    """Recompute the snapshot of every student noted on this connection.

    Runs after the commit, so it holds no other lock when
    ``update_student_progress_snapshot`` takes the one on the student's
    snapshot row, and each student is recomputed in a transaction of its
    own. The write is already committed and a failure here cannot undo it,
    so failures are logged and not raised; the snapshot then stays as it was
    until the next recompute for that student.
    """
    student_ids, report_ids, session_ids = _pending_refreshes(using).take()
    if not (student_ids or report_ids or session_ids):
        return
    try:
        affected = set(student_ids)
        # A parent that no longer exists was deleted, and its own post_delete
        # receiver noted the student.
        if report_ids:
            affected.update(
                InstructionReport.objects.filter(pk__in=report_ids).values_list(
                    "student_id", flat=True
                )
            )
        if session_ids:
            affected.update(
                GroundInstruction.objects.filter(pk__in=session_ids).values_list(
                    "student_id", flat=True
                )
            )
        # A student deleted in the same transaction has no snapshot to keep.
        students = list(get_user_model().objects.filter(pk__in=affected).order_by("pk"))
    except Exception:
        # The ids are no longer pending, so the log is the only record of
        # which snapshots were left out of date.
        logger.exception(
            "Could not work out which progress snapshots to refresh. They are "
            "out of date until the next recompute for: students %s, and the "
            "students of instruction reports %s and ground sessions %s",
            sorted(student_ids),
            sorted(report_ids),
            sorted(session_ids),
        )
        return
    for student in students:
        try:
            update_student_progress_snapshot(student)
        except Exception:
            logger.exception(
                "Progress snapshot refresh failed for student %s; "
                "the snapshot is out of date until the next recompute",
                student.pk,
            )


def _stored_snapshot_owner_id(sender, instance, using):
    field = _SNAPSHOT_OWNER_FIELD[sender]
    return (
        sender._base_manager.using(using)
        .filter(pk=instance.pk)
        .values_list(field, flat=True)
        .first()
    )


def remember_prior_snapshot_owner(sender, instance, raw=False, using=None, **kwargs):
    """Before an update, note whose snapshot the stored row counts towards.

    A report or session can be given to another student, and a score moved
    to another report or session. ``post_save`` sees only the new owner, so
    the stored one is read here (one query per update) and kept on the
    instance for ``training_record_saved``. Not done for fixture loads.

    An instance that Django treats as new (``_state.adding``) is not looked
    up, even when it carries the primary key of a stored row and the save
    overwrites that row; the stored row's owner is then not refreshed.
    """
    instance._prior_snapshot_owner_id = None
    if raw or instance._state.adding or instance.pk is None:
        return
    if not is_safe_to_run_signals():
        return
    instance._prior_snapshot_owner_id = _stored_snapshot_owner_id(
        sender, instance, using
    )


def training_record_saved(sender, instance, using=None, **kwargs):
    """Schedule a snapshot recompute for the student(s) a saved row affects.

    Connected to ``post_save`` of the four models in ``_SNAPSHOT_MODELS``.
    The recompute is deferred to the commit, see
    ``_schedule_snapshot_refresh``; a transaction that writes a report and
    its scores therefore recomputes once, after all of them.
    """
    if not is_safe_to_run_signals():
        return
    owner_ids = {
        getattr(instance, _SNAPSHOT_OWNER_FIELD[sender]),
        getattr(instance, "_prior_snapshot_owner_id", None),
    }
    _schedule_snapshot_refresh(sender, owner_ids, using)


def load_snapshot_owner_before_delete(sender, instance, **kwargs):
    """Before a delete, load the owner id if the instance deferred it.

    An instance fetched with ``only()`` or ``defer()`` may not hold the id
    ``training_record_deleted`` needs, and by ``post_delete`` the row can no
    longer be read. Reading the attribute here loads it (one query) while
    the row still exists; an instance that already holds it costs nothing.
    If the row is already gone there is nothing to load, and
    ``training_record_deleted`` logs that it had no id.
    """
    if not is_safe_to_run_signals():
        return
    field = _SNAPSHOT_OWNER_FIELD[sender]
    if field not in instance.__dict__:
        try:
            getattr(instance, field)
        except sender.DoesNotExist:
            pass


def training_record_deleted(sender, instance, using=None, **kwargs):
    """Schedule a snapshot recompute for the student a deleted row counted for.

    Connected to ``post_delete`` of the four models in ``_SNAPSHOT_MODELS``.
    Uses only ids held on the deleted instance, never the related object: in
    a cascade the parent may be gone, and then its own ``post_delete`` has
    noted the student. The id is read from the instance's ``__dict__``,
    because reading a deferred field here would query for the deleted row
    and raise; ``load_snapshot_owner_before_delete`` loads it beforehand.
    If it is absent all the same, the delete goes ahead and a warning says
    that the snapshot was not refreshed.
    """
    if not is_safe_to_run_signals():
        return
    field = _SNAPSHOT_OWNER_FIELD[sender]
    if field not in instance.__dict__:
        logger.warning(
            "Deleted %s %s without its %s loaded; the progress snapshot it "
            "counted towards was not refreshed",
            sender.__name__,
            instance.pk,
            field,
        )
        return
    _schedule_snapshot_refresh(sender, {instance.__dict__[field]}, using)


for _model in _SNAPSHOT_MODELS:
    pre_save.connect(remember_prior_snapshot_owner, sender=_model)
    pre_delete.connect(load_snapshot_owner_before_delete, sender=_model)
    post_save.connect(training_record_saved, sender=_model)
    post_delete.connect(training_record_deleted, sender=_model)
