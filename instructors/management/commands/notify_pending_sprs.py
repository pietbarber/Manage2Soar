"""Scheduled job: remind instructors of reports pending from a flying day.

Picks one target date and, through
``instructors.utils.get_pending_sprs_for_date``, finds the instructors who
flew with a student on a finalized logsheet for that date and have no
``InstructionReport`` for that student and date. Each gets one in-app
``Notification`` and, if they have an e-mail address, one e-mail.

Things to know before changing it:

- Target date: ``--flight-date`` wins, then ``--days-ago`` counted back from
  the club-local date. With neither, the command walks the dates of
  finalized logsheets before today, newest first and no further back than
  ``--max-days``, and takes the first with a pending report for an
  instructor who has no earlier reminder for it. A run handles that one
  date; an older date that also needs reminders waits for the next run.
  The exception: when the run reminds nobody for that date and at least
  one send for it failed (every instructor still owed a reminder failed),
  the run goes on to the next such date instead of stopping, and so on. A
  date whose sends keep failing therefore does not hold older dates back.
  So a run gets reminders out for at most one date, and a run in which
  every send fails tries every such date in the look-back. The failing
  date is tried again by each later run that reaches it: a newer date that
  reminds somebody ends the run before it. A run with ``--resend`` never
  goes on to another date. A run with a failed send exits non-zero, and a
  scheduler that retries failed jobs starts another run, which counts as
  the next run here.
- An instructor is reminded once per flight date. The earlier reminder is
  found from notification text (``pending_spr_reminders`` in
  ``instructors.spr_reminders``): a notification of theirs, dismissed or
  not, containing both ``PENDING_SPR_NOTIFICATION_FRAGMENT`` and the ISO
  date. The message format is therefore part of the logic. It holds while
  that notification row exists; rows are deleted only when
  ``cleanup_old_notifications`` is run, and then those older than its
  ``--days`` (default 60). ``--resend`` reminds again regardless.
- An instructor with no e-mail address gets the notification alone; no send
  is attempted.
- The notification and the e-mail share a transaction. If an error is raised
  while sending, or the backend accepts nothing, the error is logged, that
  instructor is left without a notification, the others are still tried,
  and the command then raises ``CommandError`` naming every failure of the
  run. A later run finds the same date again and retries them; instructors
  already reminded are not reminded again unless ``--resend`` is given.
- Any other error ends the run and propagates unchanged. When it is raised
  while reminding an instructor, such as one from rendering the e-mail, the
  command first logs who that was, the sends not accepted up to then and
  how many of that date's instructors it did not get to. When it is raised
  while looking for the next date after one whose sends all failed, the
  command first logs the sends not accepted up to then. An error raised
  anywhere else, such as while choosing the first date, is not preceded by
  such a line.
- With ``--dry-run`` the command still chooses the date but neither sends
  mail nor creates notifications. Its log lines say who would be reminded
  and who already has been. It reports the first date only: it cannot know
  that a real run's sends would fail and move it on to another.
"""

from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from instructors.spr_reminders import (
    ALREADY_REMINDED,
    EMAILED,
    SPR_REMINDER_URL,
    ReminderNotAccepted,
    deliver_spr_reminder,
    pending_spr_message,
    pending_spr_reminders,
    usable_email,
)
from instructors.utils import get_pending_sprs_for_date
from logsheet.models import Logsheet
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.url_helpers import build_absolute_url, get_canonical_url


class Command(BaseCronJobCommand):
    help = "Notify instructors about pending SPRs from a finalized flying day"
    job_name = "notify_pending_sprs"
    max_execution_time = timedelta(minutes=10)

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--days-ago",
            type=int,
            default=None,
            help="Send reminders for finalized flights from N days ago",
        )
        parser.add_argument(
            "--flight-date",
            type=lambda value: date.fromisoformat(value),
            help="Override target flight date (YYYY-MM-DD)",
        )
        parser.add_argument(
            "--max-days",
            type=int,
            default=30,
            help="Maximum number of past days to search for pending SPRs when no date is specified (default: 30)",
        )
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "Remind again instructors who already have a reminder for the "
                "target flight date. Without a date, applies to the most recent "
                "day with pending SPRs only; the run never moves to another day"
            ),
        )

    def execute_job(self, *args, **options):
        today = get_club_today()
        resend = bool(options.get("resend"))
        dry_run = bool(options.get("dry_run"))
        if options.get("flight_date"):
            candidates = [(options["flight_date"], None)]
        elif options.get("days_ago") is not None:
            # Explicit --days-ago override: compute from club-local midnight.
            candidates = [(today - timedelta(days=options["days_ago"]), None)]
        else:
            candidates = self._dates_needing_reminders(
                today, options["max_days"], resend
            )

        # Load global config once to avoid repeated DB queries per instructor.
        config = SiteConfiguration.objects.first()
        canonical_base = get_canonical_url(config)

        # An iterator, so that the loop can ask whether another date follows
        # without examining any date it will not handle.
        candidates = iter(candidates)
        candidate = next(candidates, None)
        if candidate is None:
            self.log_info(
                f"No finalized flying day in the last {options['max_days']} days "
                "has an instructor still to remind of a pending SPR"
            )
        failures = []  # (flight date, instructor) for every send not accepted
        while candidate is not None:
            target_date, pending_sprs = candidate
            reminded, refused = self._remind_for_date(
                target_date,
                pending_sprs,
                config,
                canonical_base,
                resend=resend,
                dry_run=dry_run,
                earlier_failures=failures,
            )
            failures.extend((target_date, instructor) for instructor in refused)
            # One date per run. Only a date for which every send failed lets
            # the run go on to the next, so that such a date cannot keep an
            # older one from ever getting its first reminder. Never under
            # --resend, where no date counts as already reminded: moving on
            # would repeat older dates' reminders one after another.
            if dry_run or resend or reminded or not refused:
                break
            try:
                # Examining the next date queries the database.
                candidate = next(candidates, None)
            except Exception as error:
                # The run ends here, before the summary of failures below.
                self.log_error(
                    f"Stopped by {type(error).__name__} while looking for the "
                    f"next date after {target_date}. Not accepted before that: "
                    f"{self._not_accepted(failures)}"
                )
                raise
            self.log_info(
                f"Nobody could be reminded for {target_date}"
                + (
                    "; going on to the next date that needs reminders"
                    if candidate is not None
                    else ""
                )
            )

        if failures:
            raise CommandError(
                "Pending SPR reminders were not accepted for: "
                + self._not_accepted(failures)
                + ". Running the job again retries them; instructors already "
                "reminded are not reminded again unless --resend is given."
            )

    @staticmethod
    def _not_accepted(failures):
        """Return ``(flight date, instructor)`` pairs as "name (date); ..."."""
        return (
            "; ".join(
                f"{instructor.full_display_name} ({flight_date})"
                for flight_date, instructor in failures
            )
            or "nobody"
        )

    def _dates_needing_reminders(self, today, max_days, resend):
        """Yield ``(date, pending)`` for the default run, newest date first.

        The dates are those of finalized logsheets before ``today``, no more
        than ``max_days`` back, with a pending report for an instructor who
        has no reminder for that date yet. With ``resend`` the last condition
        is dropped: every such date with a pending report is yielded, whoever
        has been reminded. Bounded to ``max_days`` to avoid
        scanning the full Logsheet history on quiet days and risking the
        10-minute CronJob deadline. ``pending`` is what
        ``get_pending_sprs_for_date`` returned, so the caller need not ask
        again. Lazy: a date is examined only when the caller asks for it.
        """
        search_start = today - timedelta(days=max_days)
        recent_dates = (
            Logsheet.objects.filter(
                finalized=True,
                log_date__lt=today,
                log_date__gte=search_start,
                flights__instructor__isnull=False,
            )
            .order_by("-log_date")
            .values_list("log_date", flat=True)
            .distinct()
        )
        for candidate_date in list(recent_dates):
            result = get_pending_sprs_for_date(candidate_date)
            if not result:
                continue
            # Skip this date if every instructor on it has already been
            # reminded. Without this check, the job would stall on a
            # fully-notified newer date and never fall back to older dates
            # that still need a first reminder (e.g., when multiple
            # logsheets are finalized late on different days). An
            # instructor without an e-mail address is checked like any
            # other: until they have the in-app notification for this
            # date, the date still needs a reminder.
            if not resend:
                already_notified_ids = set(
                    pending_spr_reminders(candidate_date)
                    .filter(user__in=result.keys())
                    .values_list("user_id", flat=True)
                )
                if all(instr.pk in already_notified_ids for instr in result):
                    continue
            yield candidate_date, result

    def _remind_for_date(
        self,
        target_date,
        pending_sprs,
        config,
        canonical_base,
        *,
        resend,
        dry_run,
        earlier_failures=(),
    ):
        """Remind every instructor with a report pending from ``target_date``.

        ``pending_sprs`` is the result of ``get_pending_sprs_for_date`` when
        the caller already has it, else ``None``. Returns the instructors
        reminded and those whose send was not accepted; instructors who
        already had the reminder are in neither list. With ``dry_run`` it
        only logs.

        An error other than ``ReminderNotAccepted`` propagates. When it is
        raised while reminding an instructor, this first logs who that was,
        the sends not accepted so far, those in
        ``earlier_failures`` (``(flight date, instructor)`` pairs from dates
        the run handled before this one) included, and how many of this
        date's instructors were not attempted.
        """
        self.log_info(
            f"Checking for pending SPRs from finalized flights on {target_date}"
        )
        if pending_sprs is None:
            pending_sprs = get_pending_sprs_for_date(target_date)
        if not pending_sprs:
            self.log_info("No pending SPRs found")
            return [], []

        total_instructors = len(pending_sprs)
        total_pending = sum(len(sprs) for sprs in pending_sprs.values())
        self.log_info(
            f"Found {total_pending} pending SPRs for {total_instructors} instructor(s)"
        )

        reminded, refused = [], []
        for position, (instructor, spr_data) in enumerate(pending_sprs.items(), 1):
            name = instructor.full_display_name
            if dry_run:
                if (
                    not resend
                    and pending_spr_reminders(target_date)
                    .filter(user=instructor)
                    .exists()
                ):
                    self.log_info(
                        f"Would not notify {name} again: already reminded "
                        f"about {target_date}"
                    )
                    continue
                channel = (
                    "" if usable_email(instructor) else ", in-app only (no e-mail)"
                )
                self.log_info(
                    f"Would notify {name} about {len(spr_data)} pending SPR(s) "
                    f"from {target_date}{channel}"
                )
                continue

            try:
                outcome = self._send_notification(
                    instructor,
                    spr_data,
                    target_date,
                    config,
                    canonical_base,
                    resend=resend,
                )
            except ReminderNotAccepted as error:
                refused.append(instructor)
                # The primary key matches this line to the traceback that
                # deliver_spr_reminder logged.
                self.log_error(f"Failed to notify {name} (pk={instructor.pk}): {error}")
                continue
            except Exception as error:
                # Not a failed send: the run ends here. Say what it leaves
                # undone before the error goes up, because the caller's
                # summary of failures is never reached. The error may come
                # from before the delivery, from its commit after the e-mail
                # went, or from the log line after it, hence "may not".
                not_accepted = self._not_accepted(
                    [*earlier_failures, *((target_date, who) for who in refused)]
                )
                self.log_error(
                    f"Stopped by {type(error).__name__} while reminding {name} "
                    f"about {target_date}; their reminder may not have been "
                    "sent or recorded. "
                    f"Not accepted before that: {not_accepted}. "
                    f"{total_instructors - position} instructor(s) were not "
                    f"attempted for {target_date}, and no further date was tried"
                )
                raise
            if outcome != ALREADY_REMINDED:
                reminded.append(instructor)

        if reminded:
            self.log_success(
                f"Sent pending SPR reminders to {len(reminded)} instructor(s)"
            )
        else:
            self.log_info("No reminders sent")
        return reminded, refused

    def _send_notification(
        self, instructor, spr_data, target_date, config, canonical_base, resend=False
    ):
        """Remind one instructor of the reports pending from ``target_date``.

        Returns the outcome from ``deliver_spr_reminder`` and lets its
        ``ReminderNotAccepted`` propagate; ``_remind_for_date`` collects
        those. The e-mail is rendered before ``deliver_spr_reminder`` decides
        whether a reminder is owed, so a rendering error is raised here even
        for an instructor who would have been held back or has no address.
        """
        dashboard_url = build_absolute_url("/instructors/", canonical=canonical_base)
        pending_sprs = [
            {
                "student_name": spr["student"].full_display_name,
                "report_url": build_absolute_url(
                    reverse(
                        "instructors:fill_instruction_report",
                        args=[spr["student"].pk, target_date],
                    ),
                    canonical=canonical_base,
                ),
            }
            for spr in spr_data
        ]

        context = {
            "instructor_name": instructor.full_display_name,
            "flight_date": target_date.strftime("%A, %B %d, %Y"),
            "pending_sprs": pending_sprs,
            "pending_count": len(pending_sprs),
            "club_name": config.club_name if config else "Soaring Club",
            "club_logo_url": get_absolute_club_logo_url(config),
            "dashboard_url": dashboard_url,
            "site_url": canonical_base,
        }

        subject = (
            "Student Progress Report Reminder - "
            f"{len(pending_sprs)} Pending Report(s) from {target_date.strftime('%B %d, %Y')}"
        )
        html_message = render_to_string(
            "instructors/emails/pending_sprs_notification.html", context
        )
        text_message = render_to_string(
            "instructors/emails/pending_sprs_notification.txt", context
        )

        # Let send_mail() normalise the sender via enforce_noreply_from_email()
        # so From headers are correct even when DEFAULT_FROM_EMAIL is in
        # "Name <addr@domain>" format.
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "") or (
            f"noreply@{config.domain_name}"
            if config and config.domain_name
            else "noreply@manage2soar.com"
        )

        def send_email(address):
            return send_mail(
                subject=subject,
                message=text_message,
                from_email=from_email,
                recipient_list=[address],
                html_message=html_message,
                fail_silently=False,
            )

        # The notification keeps a relative URL so it stays on the current
        # host rather than redirecting to the canonical domain.
        outcome = deliver_spr_reminder(
            kind="pending",
            instructor=instructor,
            message=pending_spr_message(len(spr_data), target_date),
            url=SPR_REMINDER_URL,
            already_reminded=lambda: pending_spr_reminders(target_date).filter(
                user=instructor
            ),
            send_email=send_email,
            resend=resend,
            log_detail=f"flight date {target_date}",
        )
        if outcome == ALREADY_REMINDED:
            self.log_info(
                "Skipping duplicate pending SPR reminder for "
                f"{instructor.full_display_name} on {target_date}"
            )
            return outcome
        how = "" if outcome == EMAILED else " in-app only (no e-mail address)"
        self.log_success(
            f"Notified {instructor.full_display_name} about "
            f"{len(pending_sprs)} pending SPR(s){how}"
        )
        return outcome
