"""Scheduled job: remind instructors of reports pending from recent flying days.

Takes every flying day that still needs reminders and, through
``instructors.utils.get_pending_sprs_for_date``, finds the instructors who
flew with a student on a finalized logsheet for one of those dates and have
no ``InstructionReport`` for that student and date. Each has their one
in-app SPR notice brought up to date and, when a reminder is due and they
have an e-mail address, gets one e-mail listing their reports from the
dates still due for them, a section to each.

Things to know before changing it:

- The rules, and what is recorded about each instructor and report, are in
  ``instructors.spr_reminders``; read its module docstring first.

- Dates: ``--flight-date`` wins, then ``--days-ago`` counted back from the
  club-local date; either names one date, of any age, and the run handles
  that date alone. With neither, the run takes every date of a finalized
  logsheet before today, no further back than ``--max-days``, and for each
  the instructors who have a pending report and no earlier reminder for
  it. Days missed while the job did not run are so caught up in one run.
  With ``--resend`` and no date, everybody with a report pending from
  those dates is reminded, reminded before or not.
- Every date is looked up before the first e-mail is sent, so an error
  while looking one up ends the run with no e-mail sent; the date is
  logged, and the notices have been refreshed by then.
- An instructor is e-mailed once about a flight date: when an e-mail
  listing any report of theirs from that date has been accepted, by this
  command (``SPRReminderObligation.pending_emailed_at``) or as overdue by
  ``notify_late_sprs`` (``overdue_emailed_at``), the date is done for them
  and a later e-mail about a newer date does not list it. A report added
  to the date afterwards joins their notice and causes no e-mail. A
  text-based reminder notification for that date
  (``legacy_pending_spr_notices``) counts the same.
  ``--resend`` e-mails again regardless.
- Two runs at the same moment (one forced past the job lock) take turns
  for each instructor, and the second sends nothing when the first has
  covered every date it has for them. When the first has covered only some
  of them, the second's e-mail, which was put together beforehand, still
  lists all of its dates.
- The instructor has one in-app notice, shared with ``notify_late_sprs``.
  It lists every report they still owe within ``--max-days``, not only
  those the e-mail lists, and is updated whether or not an e-mail is sent. A run
  first brings every instructor's current notice up to date, and writes a
  notice, with no e-mail, for an instructor who owes a report and has none
  linked, or dismissed theirs and owes a report that was never in one. A
  date given by hand that is older than ``--max-days`` is e-mailed about
  but is not in the notice.
- An instructor with no e-mail address has the notice alone; no send is
  attempted. For them a date is done once its reminder has been raised
  in the notice (``SPRReminderObligation.raised_at``).
- The notice is committed before the e-mail is sent. If the send raises an
  ``SMTPException`` or an ``OSError``, or the backend accepts nothing, the
  failure is recorded and logged, the notice stays, the others are still
  tried, and the command then raises ``CommandError`` naming every failure
  of the run. A later default run retries them, with any newer date of
  theirs in the same e-mail, while the date is inside ``--max-days``, no
  overdue e-mail listing it has been accepted and no hold applies;
  instructors already e-mailed are not e-mailed again unless ``--resend``
  is given.
- A run attempts at most one e-mail to an instructor, whatever the number
  of their dates, so one run counts one failure. After ``MAX_TEMPORARY_FAILURES``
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
  reminder, so every default run that still takes the date comes to that
  instructor and reports the hold. ``--resend`` attempts whatever hold applies.
- Any other error while reminding an instructor, such as one from rendering
  the e-mail or from the database, is not a mail failure. The command logs
  who that was and where the error was raised, goes on with the other
  instructors and raises ``CommandError`` at the end saying how many there
  were. The same goes for an instructor whose notice could not be refreshed
  at the start of the run.
- With ``--dry-run`` the command still chooses the dates but neither sends
  mail nor writes notices or records. Its log lines say who would be
  reminded, about which dates, and who already has been.
"""

from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.template.loader import render_to_string
from django.urls import reverse

from instructors.spr_reminders import (
    ALREADY_REMINDED,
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
    help = "Notify instructors about pending SPRs from recent finalized flying days"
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
            help="Handle this flight date alone, of any age (YYYY-MM-DD)",
        )
        parser.add_argument(
            "--max-days",
            type=int,
            default=30,
            help=(
                "Days to look back: the range of flying days taken when no "
                "date is given, and always the range of reports listed in "
                "the in-app notice (default: 30)"
            ),
        )
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "Remind again instructors who already have a reminder for the "
                "flight dates the run handles, and attempt the e-mail to an "
                "address that is on the temporary or the permanent hold. "
                "Without a date, applies to every day within --max-days "
                "that has pending SPRs"
            ),
        )

    def execute_job(self, *args, **options):
        today = get_club_today()
        resend = bool(options.get("resend"))
        dry_run = bool(options.get("dry_run"))
        max_days = options["max_days"]
        if options.get("flight_date"):
            given_date = options["flight_date"]
        elif options.get("days_ago") is not None:
            # Explicit --days-ago override: compute from club-local midnight.
            given_date = today - timedelta(days=options["days_ago"])
        else:
            given_date = None

        run = ReminderRun()
        if not dry_run:
            # Every current notice, not only those of the instructors
            # reminded below: this job runs daily, so it is what keeps a
            # notice in step with reports that were added, aged to another
            # level or left the look-back. It also writes a notice for an
            # instructor who owes a report and has none linked, and for one
            # who dismissed theirs and owes a report that was never in one.
            run.unrefreshed = update_spr_notices_for_run(
                max_days=max_days, as_of_date=today
            )

        # Load global config once to avoid repeated DB queries per instructor.
        config = SiteConfiguration.objects.first()
        canonical_base = get_canonical_url(config)

        if given_date is not None:
            self.log_info(
                f"Checking for pending SPRs from finalized flights on {given_date}"
            )
            # Everybody with a report pending from the date, reminded or
            # not: deliver_spr_reminder says who already was.
            reminders = self._group_by_instructor(
                [(given_date, get_pending_sprs_for_date(given_date))]
            )
            if not reminders:
                self.log_info("No pending SPRs found")
        else:
            reminders = self._group_by_instructor(
                # A dry run is given everybody, to say who would be
                # reminded and who already has been.
                self._dates_needing_reminders(
                    today, max_days, everybody=resend or dry_run
                )
            )
            if not reminders:
                self.log_info(
                    f"No finalized flying day in the last {max_days} days "
                    "has an instructor still to remind of a pending SPR"
                )
        if dry_run and given_date is None and not resend:
            # The dry run was given everybody so as to name those already
            # reminded; what a real run would find is counted without them.
            found = [(who, self._still_due(who, days)) for who, days in reminders]
            found = [(who, days) for who, days in found if days]
        else:
            found = reminders
        if found:
            dates = sorted({day for _who, days in found for day, _sprs in days})
            self.log_info(
                f"Found {sum(len(sprs) for _who, days in found for _day, sprs in days)} "
                f"pending SPR(s) for {len(found)} instructor(s), from "
                f"{self._dates_text(dates)}"
            )

        # (instructor, flight dates, ReminderNotAccepted) for every send not
        # accepted.
        failures = []
        held = {}  # pk -> instructor, for those on the temporary hold
        refused_by_server = {}  # pk -> instructor, until settle_refusals
        reminded = 0
        for instructor, days in reminders:
            name = instructor.full_display_name
            dates = [day for day, _sprs in days]
            about = self._dates_text(dates)
            count = sum(len(sprs) for _day, sprs in days)
            if dry_run:
                due = days if resend else self._still_due(instructor, days)
                done = [day for day in dates if day not in dict(due)]
                if done:
                    self.log_info(
                        f"Would not notify {name} again: already reminded "
                        f"about {self._dates_text(done)}"
                    )
                if not due:
                    continue
                about = self._dates_text([day for day, _sprs in due])
                count = sum(len(sprs) for _day, sprs in due)
                hold = "" if resend else email_hold(PENDING, instructor)
                if not usable_email(instructor):
                    channel = ", in-app only (no e-mail)"
                elif hold:
                    channel = f", in-app only ({HOLD_TEXT[hold]})"
                else:
                    channel = ""
                self.log_info(
                    f"Would notify {name} about {count} pending SPR(s) "
                    f"from {about}{channel}"
                )
                continue

            try:
                outcome, has_notice = self._send_notification(
                    instructor,
                    days,
                    config,
                    canonical_base,
                    resend=resend,
                    max_days=max_days,
                    today=today,
                    run=run,
                )
            except ReminderNotAccepted as error:
                failures.append((instructor, dates, error))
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
                log_instructor_error(PENDING, instructor, error)
                self.log_error(
                    f"Stopped by {type(error).__name__} while reminding {name} "
                    f"(pk={instructor.pk}) about {about}; their reminder "
                    "may not have been sent or recorded. Going on with the "
                    "other instructors"
                )
                continue
            if outcome == EMAIL_HELD_TEMPORARY:
                held[instructor.pk] = instructor
            if outcome == EMAIL_REFUSED:
                refused_by_server[instructor.pk] = instructor
            if outcome == EMAILED or (outcome == IN_APP_ONLY and has_notice):
                reminded += 1

        if reminded:
            self.log_success(f"Sent pending SPR reminders to {reminded} instructor(s)")
        elif reminders and not dry_run:
            self.log_info("No reminders sent")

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
            has_notice = all(error.has_notice for _who, _dates, error in failures)
            problems.append(
                "Pending SPR reminder e-mails were not accepted for: "
                + "; ".join(
                    f"{instructor.full_display_name} ({self._dates_text(dates)})"
                    for instructor, dates, _error in failures
                )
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
        common = run.common_failure(
            error.error_class for _who, _dates, error in failures
        )
        problems = [*problems, *([common] if common else []), *run.closing_problems()]
        if problems:
            raise CommandError(" ".join(problems))

    def _still_due(self, instructor, days):
        """Return those of ``days`` the instructor is still due a reminder for."""
        return [
            (day, sprs)
            for day, sprs in days
            if spr_reminder_due(PENDING, instructor, self._reports([(day, sprs)]))
        ]

    @staticmethod
    def _dates_text(dates):
        """Return flight dates as "2026-12-26, 2026-12-27"."""
        return ", ".join(str(day) for day in dates)

    @staticmethod
    def _group_by_instructor(dated):
        """Turn ``(date, {instructor: sprs})`` items into one entry each.

        Returns ``[(instructor, [(date, sprs), ...]), ...]``: the instructors
        in the order they first turn up, each with their dates oldest first.
        """
        grouped = {}
        for flight_date, pending in dated:
            for instructor, sprs in pending.items():
                grouped.setdefault(instructor.pk, (instructor, []))[1].append(
                    (flight_date, sprs)
                )
        return [
            (instructor, sorted(days, key=lambda item: item[0]))
            for instructor, days in grouped.values()
        ]

    def _dates_needing_reminders(self, today, max_days, everybody=False):
        """Yield ``(date, {instructor: sprs})`` for the default run.

        The dates are those of finalized logsheets before ``today``, newest
        first and no more than ``max_days`` back. Each date is yielded with
        the instructors who have a report pending from it and no reminder
        for it yet; a date with none is left out. With ``everybody`` the
        last condition is dropped: every instructor with a pending report is
        included, whoever has been reminded. Bounded to ``max_days`` to
        avoid scanning the full Logsheet history and risking the 10-minute
        CronJob deadline. An error while a date is looked up is logged with
        the date and propagates.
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
        for flight_date in list(recent_dates):
            try:
                pending = get_pending_sprs_for_date(flight_date)
                # An instructor without an e-mail address is checked like
                # any other: until the reminder for this date has been
                # raised in their notice
                # (``SPRReminderObligation.raised_at``), the date still
                # needs a reminder.
                still_to_remind = {
                    instructor: sprs
                    for instructor, sprs in pending.items()
                    if everybody
                    or spr_reminder_due(
                        PENDING, instructor, self._reports([(flight_date, sprs)])
                    )
                }
            except Exception as error:
                # Every date is looked up before the first send, so this
                # ends the run with nothing sent: say which date it was.
                self.log_error(
                    f"Stopped by {type(error).__name__} while looking up the "
                    f"pending SPRs of {flight_date}. No e-mail has been sent "
                    "in this run"
                )
                raise
            if still_to_remind:
                yield flight_date, still_to_remind

    @staticmethod
    def _reports(days):
        """Return ``{(student id, flight date): None}`` for one instructor.

        ``days`` is their ``[(flight date, sprs), ...]``.
        """
        return {
            (spr["student"].pk, flight_date): None
            for flight_date, sprs in days
            for spr in sprs
        }

    def _send_notification(
        self,
        instructor,
        days,
        config,
        canonical_base,
        resend=False,
        max_days=30,
        today=None,
        run=None,
    ):
        """Remind one instructor of the reports pending from ``days``.

        ``days`` is ``[(flight date, sprs), ...]``, oldest date first; one
        e-mail lists them all, a section to each date. ``max_days`` and
        ``today`` are the look-back of the in-app notice and ``run`` the
        run's ``ReminderRun``.

        Returns the ``ReminderResult`` from ``deliver_spr_reminder`` and lets its
        ``ReminderNotAccepted`` propagate; ``execute_job`` collects those.
        The e-mail is rendered before ``deliver_spr_reminder`` decides
        whether a reminder is owed, so a rendering error is raised here even
        for an instructor who would have been held back or has no address.
        """
        dashboard_url = build_absolute_url("/instructors/", canonical=canonical_base)
        flying_days = [
            {
                "flight_date": flight_date.strftime("%A, %B %d, %Y"),
                "pending_sprs": [
                    {
                        "student_name": spr["student"].full_display_name,
                        "report_url": build_absolute_url(
                            reverse(
                                "instructors:fill_instruction_report",
                                args=[spr["student"].pk, flight_date],
                            ),
                            canonical=canonical_base,
                        ),
                    }
                    for spr in sprs
                ],
            }
            for flight_date, sprs in days
        ]
        dates = [flight_date for flight_date, _sprs in days]
        pending_count = sum(len(day["pending_sprs"]) for day in flying_days)
        about = self._dates_text(dates)

        context = {
            "instructor_name": instructor.full_display_name,
            # The one date, or "3 flying days".
            "flight_date": (
                flying_days[0]["flight_date"]
                if len(flying_days) == 1
                else f"{len(flying_days)} flying days"
            ),
            "flying_days": flying_days,
            "several_days": len(flying_days) > 1,
            "pending_count": pending_count,
            "club_name": config.club_name if config else "Soaring Club",
            "club_logo_url": get_absolute_club_logo_url(config),
            "dashboard_url": dashboard_url,
            "site_url": canonical_base,
        }

        subject = (
            f"Student Progress Report Reminder - {pending_count} Pending Report(s) from "
            + (
                dates[0].strftime("%B %d, %Y")
                if len(dates) == 1
                else f"{len(dates)} Flying Days"
            )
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
            reports=self._reports(days),
            send_email=send_email,
            max_days=max_days,
            as_of_date=today,
            resend=resend,
            log_detail=f"flight date{'s' if len(dates) > 1 else ''} {about}",
            run=run,
        )
        outcome, has_notice = result
        name = f"{instructor.full_display_name} (pk={instructor.pk})"
        if outcome == ALREADY_REMINDED:
            self.log_info(
                "Skipping duplicate pending SPR reminder for "
                f"{instructor.full_display_name} on {about}"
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
                f"No e-mail attempted for {name} about {about}: the run "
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
        elif outcome == IN_APP_ONLY and not has_notice:
            self.log_warning(
                f"{name} has no e-mail address and no in-app notice was "
                f"written: nothing of theirs is outstanding within the "
                f"{max_days}-day look-back of the notice, which {about} "
                "is outside"
            )
        elif outcome in (EMAILED, IN_APP_ONLY):
            how = "" if outcome == EMAILED else " in-app only (no e-mail address)"
            self.log_success(
                f"Notified {instructor.full_display_name} about "
                f"{pending_count} pending SPR(s) from {about}{how}"
            )
        else:
            # EMAIL_FAILED_EARLIER cannot come from this command, which
            # reaches each instructor once in a run.
            raise ValueError(f"unknown reminder outcome {outcome!r}")
        return result
