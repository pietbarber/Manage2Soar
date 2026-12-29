"""Scheduled job: remind instructors of reports pending from a flying day.

Picks one target date and, through
``instructors.utils.get_pending_sprs_for_date``, finds the instructors who
flew with a student on a finalized logsheet for that date and have no
``InstructionReport`` for that student and date. Each has their one in-app
SPR notice brought up to date and, when a reminder for that date is due and
they have an e-mail address, gets one e-mail.

Things to know before changing it:

- The rules, and what is recorded about each instructor and report, are in
  ``instructors.spr_reminders``; read its module docstring first.

- Target date: ``--flight-date`` wins, then ``--days-ago`` counted back from
  the club-local date. With neither, the command walks the dates of
  finalized logsheets before today, newest first and no further back than
  ``--max-days``, and takes the first with a pending report for an
  instructor who has no earlier reminder for it. A run handles that one
  date; an older date that also needs reminders waits for the next run.
  The exception: when the run reminds nobody for that date and at least
  one instructor still owed a reminder for it could not be e-mailed (the
  send failed or was refused, the address is not valid or on hold, or an
  error stopped their reminder), the run goes on to the next such date
  instead of stopping, and so on. A date whose sends keep failing
  therefore does not hold older dates back. A run that has stopped sending
  (below) does not go on: no older date could be e-mailed either. So a run
  gets reminders out for at most one date.
  The failing date is looked at again by each later run that reaches it: a
  newer date that reminds somebody ends the run before it. A run with
  ``--resend`` never goes on to another date. A run with a failed send
  exits non-zero, and a scheduler that retries failed jobs starts another
  run, which counts as the next run here.
- An instructor is e-mailed once per flight date: when an e-mail listing
  any report of theirs from that date has been accepted
  (``SPRReminderObligation.pending_emailed_at``), the date is done for
  them. A report added to the date afterwards joins their notice and causes
  no e-mail. A text-based reminder notification for that date
  (``legacy_pending_spr_notices``) counts the same.
  ``--resend`` e-mails again regardless.
- The instructor has one in-app notice, shared with ``notify_late_sprs``.
  It lists every report they still owe within ``--max-days``, not only the
  target date's, and is updated whether or not an e-mail is sent. A run
  first brings every instructor's current notice up to date, and writes a
  notice, with no e-mail, for an instructor who owes a report and has none
  linked, or dismissed theirs and owes a report that was never in one. A
  target date older than ``--max-days`` is
  e-mailed about but is not in the notice.
- An instructor with no e-mail address has the notice alone; no send is
  attempted. For them the date is done once its reminder has been raised
  in the notice (``SPRReminderObligation.raised_at``).
- The notice is committed before the e-mail is sent. If the send raises an
  ``SMTPException`` or an ``OSError``, or the backend accepts nothing, the
  failure is recorded and logged, the notice stays, the others are still
  tried, and the command then raises ``CommandError`` naming every failure
  of the run. A later run that reaches the date retries them;
  instructors already e-mailed are not e-mailed again unless ``--resend``
  is given.
- A run attempts at most one e-mail to an instructor whose send failed:
  on the further dates it goes through, that instructor is not tried
  again, so one run counts one failure. After ``MAX_TEMPORARY_FAILURES``
  failed attempts in a row to one address, each within
  ``OVERDUE_RESEND_WINDOW`` of the one before, no further attempt is made
  until that window has passed since the last (the temporary hold). The
  attempts of ``notify_late_sprs`` are counted with this command's. The
  hold stops any further run inside that window, such as a rerun by hand
  or the retries of a scheduler that allows more than two: with
  ``backoffLimit: 2`` the scheduled run and both retries all attempt.
  Three failed runs a day apart never reach it. A run that holds somebody
  back for that reason still completes, and its output says how many were
  held and why.
- When ``MAX_CONNECTION_FAILURES`` sends in a row fail without an SMTP
  reply code (no connection, a time-out, a TLS or protocol error), the run
  attempts no further e-mail. The notices of the remaining instructors are
  still refreshed, and the command raises ``CommandError`` saying how many
  e-mails were not attempted.
- An address that does not validate is never sent to the mail server. It
  is reported in the output and the log, does not make the command fail,
  and is on the permanent hold at once: no attempt until the run scheduled
  ``PERMANENT_HOLD`` later, a changed address or ``--resend``.
- A recipient the mail server refuses with a 5xx code is not held during
  the run. At its end ``settle_refusals`` puts the address on the same
  hold if an e-mail was accepted in the run, if its record still had the
  address held for a refusal no more than ``REFUSAL_MEMORY`` old when the
  run tried it (the attempt after the hold has ended, or ``--resend``), or
  if it was the only address
  refused in the run and the server had already refused it at least
  ``OVERDUE_RESEND_WINDOW`` before (a refusal more than ``REFUSAL_MEMORY``
  after the address's previous failure counts as a first one); that is
  reported and does not make the command fail. Otherwise the mail server
  may be at fault: nobody is held for these refusals and the command
  raises ``CommandError`` saying how many recipients were refused, so the
  scheduler retries and an operator sees it. Two or more refusals in a run
  with nothing accepted never hold anybody not held before. A run that
  is killed, or ended by an error before the refusals are settled, holds
  nobody.
- A date whose instructor is on either hold still counts as needing a
  reminder, so a default run looks at it each time and goes on past it.
  ``--resend`` attempts whatever hold applies.
- Any other error while reminding an instructor, such as one from rendering
  the e-mail or from the database, is not a mail failure. The command logs
  who that was and where the error was raised, goes on with the other
  instructors and raises ``CommandError`` at the end saying how many there
  were. The same goes for an instructor whose notice could not be refreshed
  at the start of the run. An error raised while looking for the next date
  after one whose sends all failed ends the run and propagates; the
  command first logs the sends not accepted up to then.
- With ``--dry-run`` the command still chooses the date but neither sends
  mail nor writes notices or records. Its log lines say who would be reminded
  and who already has been. It reports the first date only: it cannot know
  that a real run's sends would fail and move it on to another.
"""

from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.template.loader import render_to_string
from django.urls import reverse

from instructors.spr_reminders import (
    ALREADY_REMINDED,
    EMAIL_FAILED_EARLIER,
    EMAIL_HELD_PERMANENT,
    EMAIL_HELD_TEMPORARY,
    EMAIL_NOT_ATTEMPTED,
    EMAIL_REFUSED,
    EMAIL_UNDELIVERABLE,
    EMAILED,
    HOLD_PERMANENT,
    HOLD_TEMPORARY,
    HOLD_TEXT,
    IN_APP_ONLY,
    PENDING,
    PERMANENT_HOLD,
    ReminderNotAccepted,
    ReminderRun,
    deliver_spr_reminder,
    email_hold,
    log_instructor_error,
    notice_phrase,
    settle_refusals,
    spr_reminder_due,
    update_spr_notices_for_run,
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
            help=(
                "Days to look back: the range searched for a flying day when "
                "no date is given, and always the range of reports listed in "
                "the in-app notice (default: 30)"
            ),
        )
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "Remind again instructors who already have a reminder for the "
                "target flight date, and attempt the e-mail to an address that "
                "is on the temporary or the permanent hold. Without a date, applies to the "
                "most recent day with pending SPRs only; the run never moves "
                "to another day"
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

        run = ReminderRun()
        if not dry_run:
            # Every current notice, not only those of the date's instructors:
            # this job runs daily, so it is what keeps a notice in step with
            # reports that were added, aged to another level or left the
            # look-back. It also writes a notice for an instructor who owes
            # a report and has none linked, and for one who dismissed theirs
            # and owes a report that was never in a notice.
            run.unrefreshed = update_spr_notices_for_run(
                max_days=options["max_days"], as_of_date=today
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
        # (flight date, instructor, ReminderNotAccepted) for every send not
        # accepted.
        failures = []
        held = {}  # pk -> instructor, for those on the temporary hold
        refused_by_server = {}  # pk -> instructor, until settle_refusals
        while candidate is not None:
            target_date, pending_sprs = candidate
            reminded, refused, not_emailed = self._remind_for_date(
                target_date,
                pending_sprs,
                config,
                canonical_base,
                resend=resend,
                dry_run=dry_run,
                max_days=options["max_days"],
                today=today,
                run=run,
                held=held,
                refused_by_server=refused_by_server,
            )
            failures.extend(
                (target_date, instructor, error) for instructor, error in refused
            )
            # One date per run. Only a date for which nobody was reminded
            # and somebody could not be e-mailed lets the run go on to the
            # next, so that such a date cannot keep an older one from ever
            # getting its first reminder. Never under --resend, where no
            # date counts as already reminded: moving on would repeat older
            # dates' reminders one after another. Nor once the run has
            # stopped sending: no older date could be e-mailed either.
            if (
                dry_run
                or resend
                or reminded
                or run.stopped_sending
                or not (refused or not_emailed)
            ):
                break
            try:
                # Examining the next date queries the database.
                candidate = next(candidates, None)
            except Exception as error:
                # The run ends here, before the summary of failures below
                # and without settling the refusals, so nobody is put on
                # hold. The line is built from what is already in hand:
                # nothing that could raise comes between the error and its
                # log line.
                refused_count = len(refused_by_server)
                self.log_error(
                    f"Stopped by {type(error).__name__} while looking for the "
                    f"next date after {target_date}. Not accepted before that: "
                    f"{self._not_accepted(failures)}. Refused by the mail "
                    f"server before that, and not put on hold: {refused_count} "
                    "recipient(s)"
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

        if not dry_run:
            # Only now, with the whole run to judge by, is a refused address
            # put on hold or left for the next run.
            settle_refusals(run)
        if run.held:
            # Not a failure of the run: the mail server accepted another
            # e-mail in it, the address was held for a refusal before, or
            # this was its one refusal and a repeated one.
            self.log_warning(
                "Put on the permanent hold after the mail server refused "
                "their address: "
                + ", ".join(
                    f"{who.full_display_name} (pk={pk})"
                    for pk, who in refused_by_server.items()
                    if pk in run.held
                )
                + ". No e-mail is attempted for them until the run scheduled "
                f"{PERMANENT_HOLD.days} days from now, unless their address "
                "changes or --resend is given"
            )
        if held:
            # Not a failure of the run: a retry would be held as well.
            self.log_warning(
                f"{len(held)} instructor(s) were not e-mailed: "
                f"{HOLD_TEXT[HOLD_TEMPORARY]}"
            )
        problems = []
        if failures:
            has_notice = all(error.has_notice for _day, _who, error in failures)
            problems.append(
                "Pending SPR reminder e-mails were not accepted for: "
                + self._not_accepted(failures)
                + (
                    ". They have the in-app notice. "
                    if has_notice
                    else ". Not all of them have a current in-app notice; see "
                    "the lines above. "
                )
                + "Running the job again retries them (an address on a hold "
                "only with --resend); instructors already "
                "e-mailed are not e-mailed again unless --resend is given."
            )
        common = run.common_failure(error.error_class for _day, _who, error in failures)
        problems = [*problems, *([common] if common else []), *run.closing_problems()]
        if problems:
            raise CommandError(" ".join(problems))

    @staticmethod
    def _not_accepted(failures):
        """Return ``(flight date, instructor, error)`` items as "name (date); ..."."""
        return (
            "; ".join(
                f"{instructor.full_display_name} ({flight_date})"
                for flight_date, instructor, _error in failures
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
            # other: until the reminder for this date has been raised in
            # their notice (``SPRReminderObligation.raised_at``), the date
            # still needs a reminder.
            if not resend and not any(
                spr_reminder_due(PENDING, instr, self._reports(sprs, candidate_date))
                for instr, sprs in result.items()
            ):
                continue
            yield candidate_date, result

    @staticmethod
    def _reports(spr_data, target_date):
        """Return ``{(student id, flight date): None}`` for one instructor."""
        return {(spr["student"].pk, target_date): None for spr in spr_data}

    def _remind_for_date(
        self,
        target_date,
        pending_sprs,
        config,
        canonical_base,
        *,
        resend,
        dry_run,
        max_days=30,
        today=None,
        run=None,
        held=None,
        refused_by_server=None,
    ):
        """Remind every instructor with a report pending from ``target_date``.

        ``pending_sprs`` is the result of ``get_pending_sprs_for_date`` when
        the caller already has it, else ``None``. ``max_days`` and ``today``
        are the look-back of the in-app notice and ``run`` the run's
        ``ReminderRun``. Instructors on the temporary hold are added to
        ``held`` and those the mail server refused to ``refused_by_server``,
        both dicts by primary key.

        Returns three lists: the instructors reminded (by e-mail, or in-app
        for those without an address), ``(instructor, ReminderNotAccepted)``
        for those whose send was not accepted, and those who were due a
        reminder and got neither an e-mail nor a ``ReminderNotAccepted``:
        an address that is not valid, refused by the mail server or on
        hold, a send that already failed earlier in this run or was not
        attempted because the run stopped sending, an error that stopped
        the reminder, or no address when no notice was written.
        Instructors who already had the reminder are in none of them. With
        ``dry_run`` it only logs.

        An error other than ``ReminderNotAccepted`` while reminding an
        instructor is logged, counted in ``run.errored`` and does not stop
        the others.
        """
        run = run if run is not None else ReminderRun()
        held = held if held is not None else {}
        if refused_by_server is None:
            refused_by_server = {}
        self.log_info(
            f"Checking for pending SPRs from finalized flights on {target_date}"
        )
        if pending_sprs is None:
            pending_sprs = get_pending_sprs_for_date(target_date)
        if not pending_sprs:
            self.log_info("No pending SPRs found")
            return [], [], []

        total_instructors = len(pending_sprs)
        total_pending = sum(len(sprs) for sprs in pending_sprs.values())
        self.log_info(
            f"Found {total_pending} pending SPRs for {total_instructors} instructor(s)"
        )

        reminded, refused, not_emailed = [], [], []
        for instructor, spr_data in pending_sprs.items():
            name = instructor.full_display_name
            if dry_run:
                if not resend and not spr_reminder_due(
                    PENDING, instructor, self._reports(spr_data, target_date)
                ):
                    self.log_info(
                        f"Would not notify {name} again: already reminded "
                        f"about {target_date}"
                    )
                    continue
                hold = "" if resend else email_hold(PENDING, instructor)
                if not usable_email(instructor):
                    channel = ", in-app only (no e-mail)"
                elif hold:
                    channel = f", in-app only ({HOLD_TEXT[hold]})"
                else:
                    channel = ""
                self.log_info(
                    f"Would notify {name} about {len(spr_data)} pending SPR(s) "
                    f"from {target_date}{channel}"
                )
                continue

            try:
                outcome, has_notice = self._send_notification(
                    instructor,
                    spr_data,
                    target_date,
                    config,
                    canonical_base,
                    resend=resend,
                    max_days=max_days,
                    today=today,
                    run=run,
                )
            except ReminderNotAccepted as error:
                refused.append((instructor, error))
                # The primary key matches this line to the one that
                # deliver_spr_reminder logged.
                self.log_error(
                    f"Failed to e-mail {name} (pk={instructor.pk}): {error}. "
                    f"{notice_phrase(error.has_notice)}"
                )
                continue
            except Exception as error:
                # Not a failed send, and nothing to hold against the
                # others: say so, go on, and fail the run at the end. The
                # error may come from before the delivery, from its commit
                # after the e-mail went, or from the log line after it,
                # hence "may not".
                run.errored += 1
                not_emailed.append(instructor)
                log_instructor_error(PENDING, instructor, error)
                self.log_error(
                    f"Stopped by {type(error).__name__} while reminding {name} "
                    f"(pk={instructor.pk}) about {target_date}; their reminder "
                    "may not have been sent or recorded. Going on with the "
                    "other instructors"
                )
                continue
            if outcome == EMAIL_HELD_TEMPORARY:
                held[instructor.pk] = instructor
            if outcome == EMAIL_REFUSED:
                refused_by_server[instructor.pk] = instructor
            if outcome in (
                EMAIL_UNDELIVERABLE,
                EMAIL_REFUSED,
                EMAIL_NOT_ATTEMPTED,
                EMAIL_HELD_PERMANENT,
                EMAIL_HELD_TEMPORARY,
                EMAIL_FAILED_EARLIER,
            ) or (outcome == IN_APP_ONLY and not has_notice):
                not_emailed.append(instructor)
            elif outcome in (EMAILED, IN_APP_ONLY):
                reminded.append(instructor)
            # ALREADY_REMINDED is in no list. An outcome this command does
            # not know never gets here: ``_send_notification`` raises for
            # it, inside the ``try`` above, so it is logged for that
            # instructor and the run still settles its refusals.

        if reminded:
            self.log_success(
                f"Sent pending SPR reminders to {len(reminded)} instructor(s)"
            )
        else:
            self.log_info("No reminders sent")
        return reminded, refused, not_emailed

    def _send_notification(
        self,
        instructor,
        spr_data,
        target_date,
        config,
        canonical_base,
        resend=False,
        max_days=30,
        today=None,
        run=None,
    ):
        """Remind one instructor of the reports pending from ``target_date``.

        ``max_days`` and ``today`` are the look-back of the in-app notice and
        ``run`` the run's ``ReminderRun``.

        Returns the ``ReminderResult`` from ``deliver_spr_reminder`` and lets its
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

        result = deliver_spr_reminder(
            kind=PENDING,
            instructor=instructor,
            reports=self._reports(spr_data, target_date),
            send_email=send_email,
            max_days=max_days,
            as_of_date=today,
            resend=resend,
            log_detail=f"flight date {target_date}",
            run=run,
        )
        outcome, has_notice = result
        name = f"{instructor.full_display_name} (pk={instructor.pk})"
        if outcome == ALREADY_REMINDED:
            self.log_info(
                "Skipping duplicate pending SPR reminder for "
                f"{instructor.full_display_name} on {target_date}"
            )
        elif outcome == EMAIL_UNDELIVERABLE:
            self.log_error(
                f"No e-mail attempted for {name}: their address is not a "
                f"valid e-mail address. {notice_phrase(has_notice)}. The "
                "address is on the permanent hold: it is checked again by the "
                f"run scheduled {PERMANENT_HOLD.days} days from now, or sooner "
                "if it changes or --resend is given"
            )
        elif outcome == EMAIL_REFUSED:
            self.log_error(
                f"E-mail to {name} was refused by the mail server. "
                f"{notice_phrase(has_notice)}. Whether their address is put "
                "on hold is decided at the end of the run"
            )
        elif outcome == EMAIL_NOT_ATTEMPTED:
            self.log_warning(
                f"No e-mail attempted for {name} about {target_date}: the run "
                "stopped sending because its last sends all failed without "
                "an SMTP reply code. "
                f"{notice_phrase(has_notice)}"
            )
        elif outcome in (EMAIL_HELD_PERMANENT, EMAIL_HELD_TEMPORARY):
            hold = HOLD_PERMANENT if outcome == EMAIL_HELD_PERMANENT else HOLD_TEMPORARY
            self.log_warning(
                f"No e-mail attempted for {name}: {HOLD_TEXT[hold]}. "
                f"{notice_phrase(has_notice)}"
            )
        elif outcome == EMAIL_FAILED_EARLIER:
            self.log_warning(
                f"No e-mail attempted for {name} about {target_date}: an "
                "e-mail to them already failed in this run. "
                f"{notice_phrase(has_notice)}"
            )
        elif outcome == IN_APP_ONLY and not has_notice:
            self.log_warning(
                f"{name} has no e-mail address and no in-app notice was "
                f"written: nothing of theirs is outstanding within the "
                f"{max_days}-day look-back of the notice, which {target_date} "
                "is outside"
            )
        elif outcome in (EMAILED, IN_APP_ONLY):
            how = "" if outcome == EMAILED else " in-app only (no e-mail address)"
            self.log_success(
                f"Notified {instructor.full_display_name} about "
                f"{len(pending_sprs)} pending SPR(s){how}"
            )
        else:
            raise ValueError(f"unknown reminder outcome {outcome!r}")
        return result
