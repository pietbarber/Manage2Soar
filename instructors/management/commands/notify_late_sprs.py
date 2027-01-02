"""Scheduled job: remind instructors of overdue Student Progress Reports.

Uses ``instructors.utils.get_overdue_sprs`` to find instruction flights on
finalized logsheets, from 7 to ``--max-days`` (default 30) days old on the
day of the run, that have no matching ``InstructionReport``. The day of the
run is the club's date (``siteconfig.timezone_utils.get_club_today``), not
the server's. Each instructor found has their one in-app SPR notice brought
up to date and, when a reminder is due and they have an e-mail address, gets
one e-mail with the flights grouped by escalation level. The subject is
prefixed for the ``URGENT`` and ``FINAL`` levels.

The level comes from the flight's age and ``--max-days``
(``get_spr_escalation_level``). A flight is ``FINAL`` when a run a week
later would no longer find it: from 24 days with the default of 30. Below
that it is ``NOTICE`` from 7 days, ``REMINDER`` from 14, ``WARNING`` from 21
and ``URGENT`` from 25. With the default there is therefore no ``URGENT``;
it needs ``--max-days`` of 32 or more. On the weekly schedule each flight
is ``FINAL`` on the last run that includes it. A run on any other day
labels a flight of that age ``FINAL`` as well.

Things to know before changing it:

- The rules, and what is recorded about each instructor and report, are in
  ``instructors.spr_reminders``; read its module docstring first.
- A run e-mails each instructor who still has an overdue report. The
  command holds an e-mail back only when every one of the instructor's
  overdue reports was e-mailed at its current level within
  ``OVERDUE_RESEND_WINDOW``, which covers a retry or a rerun by hand. The
  window is shorter than the interval between scheduled runs, so one
  scheduled run does not hold back the next; a run by hand inside the
  window before a scheduled run does. ``--resend`` overrides the hold.
- The instructor has one in-app notice, shared with ``notify_pending_sprs``.
  It lists every report they still owe, not only the overdue ones, and is
  updated whether or not an e-mail is sent. A run first brings every
  instructor's current notice up to date, including those with nothing
  overdue, and writes a notice, with no e-mail, for an instructor who owes
  a report and has none linked, or dismissed theirs and owes a report that
  was never in one.
- An instructor with no e-mail address has the notice alone; no send is
  attempted.
- The notice is committed before the e-mail is sent. If the send raises an
  ``SMTPException`` or an ``OSError``, or the backend accepts nothing, the
  failure is recorded and logged, the notice stays, the others are still
  tried, and the command then raises ``CommandError``. A rerun retries them
  (an address still on the permanent hold only with ``--resend``) and
  leaves the others alone. This command attempts the e-mail however
  many failures are recorded: the temporary hold after
  ``MAX_TEMPORARY_FAILURES`` is applied by ``notify_pending_sprs`` alone,
  so that failures of the daily job cannot cost an instructor the weekly
  e-mail. The failures of this command do count towards that hold.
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
  is killed holds nobody.
- Any other error while reminding an instructor, such as one from rendering
  the e-mail or from the database, is not a mail failure. The command logs
  who that was and where the error was raised, goes on with the other
  instructors and raises ``CommandError`` at the end saying how many there
  were. The same goes for an instructor whose notice could not be refreshed
  at the start of the run.
- With ``--dry-run`` the command logs who would be reminded and who would be
  held back, and neither sends mail nor writes notices or records.
- ``--max-days`` below 7 raises ``CommandError`` before any flight is
  looked up and before any notice is refreshed, since no report younger
  than 7 days is overdue. From 7 to 13 every reminder is ``FINAL``.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.template.loader import render_to_string

from instructors.spr_reminders import (
    ALREADY_REMINDED,
    EMAIL_HELD_PERMANENT,
    EMAIL_NOT_ATTEMPTED,
    EMAIL_REFUSED,
    EMAIL_UNDELIVERABLE,
    EMAILED,
    HOLD_PERMANENT,
    HOLD_TEXT,
    IN_APP_ONLY,
    OVERDUE,
    OVERDUE_RESEND_WINDOW,
    PERMANENT_HOLD,
    ReminderNotAccepted,
    ReminderRun,
    deliver_spr_reminder,
    email_hold,
    highest_escalation_level,
    log_instructor_error,
    notice_phrase,
    settle_refusals,
    spr_reminder_due,
    update_spr_notices_for_run,
    usable_email,
)
from instructors.utils import get_overdue_sprs, get_spr_final_from_days
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.url_helpers import build_absolute_url, get_canonical_url

RESEND_HOURS = int(OVERDUE_RESEND_WINDOW.total_seconds() // 3600)


class Command(BaseCronJobCommand):
    help = (
        "Notify instructors about overdue SPRs (Student Progress Reports): "
        "instruction flights 7 to --max-days days old with no report, labelled "
        "NOTICE/REMINDER/WARNING/URGENT from 7/14/21/25 days and FINAL in the "
        "last 7 days of the look-back, --max-days minus 6 up to --max-days "
        "(24 to 30 with the default)"
    )
    job_name = "notify_late_sprs"
    max_execution_time = timedelta(minutes=20)  # May need to process many flights

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--max-days",
            type=int,
            default=30,
            help=(
                "Maximum days to look back for flights needing SPRs (default: 30). "
                "Older flights are not reported. A flight in the last 7 days of "
                "the look-back, --max-days minus 6 up to --max-days (24 to 30 "
                "with the default), is at the FINAL level. Must be 7 or more: "
                "no report younger than 7 days is overdue"
            ),
        )
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "E-mail again instructors who already got this same reminder "
                f"within the last {RESEND_HOURS} hours, and those whose address "
                "is on the permanent hold"
            ),
        )

    def execute_job(self, *args, **options):
        max_days = options.get("max_days", 30)
        if max_days < 7:
            # Such a look-back holds no overdue report, so the run would
            # report "No overdue SPRs found" whatever is outstanding.
            raise CommandError(
                f"--max-days must be 7 or more (got {max_days}): no report "
                "younger than 7 days is overdue, so a shorter look-back finds "
                "nothing"
            )
        as_of_date = get_club_today()
        cutoff_date = as_of_date - timedelta(days=max_days)
        dry_run = bool(options.get("dry_run"))
        run = ReminderRun()

        if not dry_run:
            # Before anything else, so that instructors with nothing overdue
            # are covered as well: their notice may list pending reports, or
            # reports that have since left the look-back. This also writes a
            # notice for an instructor who owes a report and has none
            # linked, and for one who dismissed theirs and owes a report
            # that was never in a notice.
            run.unrefreshed = update_spr_notices_for_run(
                max_days=max_days, as_of_date=as_of_date
            )

        self.log_info(f"Checking for overdue SPRs from flights since {cutoff_date}")
        overdue_sprs = get_overdue_sprs(max_days=max_days, as_of_date=as_of_date)

        if not overdue_sprs:
            self.log_info("No overdue SPRs found")
            self._fail_for_problems(run, [])
            return

        # Send notifications
        total_instructors = len(overdue_sprs)
        total_overdue_sprs = sum(len(sprs) for sprs in overdue_sprs.values())

        self.log_info(
            f"Found {total_overdue_sprs} overdue SPRs for {total_instructors} instructor(s)"
        )

        resend = bool(options.get("resend"))
        reminded, held_back, not_emailed = [], [], []
        refused = []  # (instructor, ReminderNotAccepted)
        refused_by_server = {}  # pk -> instructor, until settle_refusals
        for instructor, spr_data in overdue_sprs.items():
            if dry_run:
                self._log_dry_run(instructor, spr_data, resend)
                continue
            name = f"{instructor.full_display_name} (pk={instructor.pk})"
            try:
                outcome = self._send_notification(
                    instructor,
                    spr_data,
                    max_days=max_days,
                    resend=resend,
                    as_of_date=as_of_date,
                    run=run,
                )
            except ReminderNotAccepted as error:
                refused.append((instructor, error))
                # The primary key matches this line to the one that
                # deliver_spr_reminder logged.
                self.log_error(
                    f"Failed to e-mail {name}: {error}. "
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
                log_instructor_error(OVERDUE, instructor, error)
                self.log_error(
                    f"Stopped by {type(error).__name__} while reminding "
                    f"{name}; their reminder may not have been sent or "
                    "recorded. Going on with the other instructors"
                )
                continue
            if outcome == ALREADY_REMINDED:
                held_back.append(instructor)
            elif outcome in (EMAIL_UNDELIVERABLE, EMAIL_HELD_PERMANENT):
                not_emailed.append(instructor)
            elif outcome == EMAIL_REFUSED:
                refused_by_server[instructor.pk] = instructor
            elif outcome in (EMAILED, IN_APP_ONLY):
                reminded.append(instructor)
            # EMAIL_NOT_ATTEMPTED is counted in the run. An outcome this
            # command does not know never gets here: ``_send_notification``
            # raises for it, inside the ``try`` above, so it is logged for
            # that instructor and the run still settles its refusals.

        if dry_run:
            self.log_info("No notifications sent (dry run mode)")
            return
        # Only now, with the whole run to judge by, is a refused address
        # put on hold or left for the next run.
        settle_refusals(run)
        if held_back:
            self.log_info(
                f"{len(held_back)} instructor(s) already had this reminder within "
                f"the last {RESEND_HOURS} hours and were not reminded again"
            )
        if reminded:
            self.log_success(
                f"Sent overdue SPR notifications to {len(reminded)} instructor(s)"
            )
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
        not_emailed_count = len(not_emailed) + len(run.held)
        if not_emailed_count:
            # Not in itself a failure of the run: nothing a retry could
            # change.
            self.log_warning(
                f"{not_emailed_count} instructor(s) were not e-mailed, because "
                "their address is not valid or is on the permanent hold; see "
                "the lines above"
            )
        problems = []
        if refused:
            has_notice = all(error.has_notice for _who, error in refused)
            problems.append(
                f"Overdue SPR reminders reached {len(reminded) + len(held_back)} of "
                f"{total_instructors} instructor(s) by e-mail or, for those "
                "without an address, in-app. The e-mail was not accepted for: "
                f"{', '.join(who.full_display_name for who, _error in refused)}; "
                + (
                    "they have the in-app notice. "
                    if has_notice
                    else "not all of them have a current in-app notice, see "
                    "the lines above. "
                )
                + "Running the job again retries them (an address on a hold "
                "only with --resend) without "
                "repeating the e-mails already sent, unless --resend is given "
                f"or more than {RESEND_HOURS} hours have passed."
            )
        self._fail_for_problems(run, problems, refused)

    def _fail_for_problems(self, run, problems, refused=()):
        """Raise ``CommandError`` when the run had a problem; else return.

        ``problems`` are the sentences the caller already has and ``refused``
        the ``(instructor, ReminderNotAccepted)`` pairs of the run. Added to
        them: the class the failed sends share, if they share one, and what
        ``ReminderRun.closing_problems`` reports, which is why a run with
        nothing overdue still fails when a notice could not be refreshed at
        its start.
        """
        common = run.common_failure(error.error_class for _who, error in refused)
        problems = [*problems, *([common] if common else []), *run.closing_problems()]
        if problems:
            raise CommandError(" ".join(problems))

    def _log_dry_run(self, instructor, spr_data, resend):
        """Log what a real run would do for one instructor; changes nothing."""
        escalation_counts = {}
        for spr in spr_data:
            level = spr["escalation_level"]
            escalation_counts[level] = escalation_counts.get(level, 0) + 1
        escalation_summary = ", ".join(
            f"{count} {level}" for level, count in escalation_counts.items()
        )
        name = instructor.full_display_name
        reports = self._reports(spr_data)
        if not resend and not spr_reminder_due(OVERDUE, instructor, reports):
            self.log_info(
                f"Would not notify {name} again: same reminder sent within the "
                f"last {RESEND_HOURS} hours ({escalation_summary})"
            )
            return
        hold = "" if resend else email_hold(OVERDUE, instructor)
        if not usable_email(instructor):
            channel = ", in-app only (no e-mail)"
        elif hold:
            channel = f", in-app only ({HOLD_TEXT[hold]})"
        else:
            channel = ""
        self.log_info(
            f"Would notify {name} about {len(spr_data)} overdue SPRs "
            f"({escalation_summary}){channel}"
        )

    @staticmethod
    def _reports(spr_data):
        """Return ``{(student id, flight date): level}`` for one instructor.

        ``spr_data`` has one entry per flight; several flights with one
        student on one day are one report.
        """
        return {
            (spr["student"].pk, spr["flight_date"]): spr["escalation_level"]
            for spr in spr_data
        }

    def _send_notification(
        self, instructor, spr_data, max_days, resend=False, as_of_date=None, run=None
    ):
        """Remind one instructor of their overdue SPRs, in-app and by e-mail.

        ``max_days`` is the look-back ``spr_data`` was collected with, and
        ``as_of_date`` the day it was collected for; the e-mail states the
        look-back, and the age from which a report is ``FINAL``, and the
        notice covers the same days. ``run`` is the run's ``ReminderRun``.

        Returns the outcome from ``deliver_spr_reminder`` and lets its
        ``ReminderNotAccepted`` propagate; ``execute_job`` collects those.
        The e-mail is rendered before ``deliver_spr_reminder`` decides
        whether a reminder is owed, so a rendering error is raised here even
        for an instructor who would have been held back or has no address.
        """

        # Group SPRs by escalation level for better presentation
        escalation_groups = {}
        for spr in spr_data:
            level = spr["escalation_level"]
            if level not in escalation_groups:
                escalation_groups[level] = []
            escalation_groups[level].append(spr)

        # Determine overall urgency for subject line
        highest_urgency = highest_escalation_level(escalation_groups) or "NOTICE"

        # Build subject with urgency prefix
        subject = (
            f"Student Progress Report Reminder - {len(spr_data)} Overdue Report(s)"
        )

        if highest_urgency == "FINAL":
            subject = f"FINAL NOTICE: {subject}"
        elif highest_urgency == "URGENT":
            subject = f"URGENT: {subject}"

        # Prepare template context
        config = SiteConfiguration.objects.first()
        canonical_base = get_canonical_url()
        instruction_reports_url = build_absolute_url(
            "/instructors/", canonical=canonical_base
        )

        # Format SPR data for templates
        formatted_escalation_groups = {}
        for level, sprs in escalation_groups.items():
            formatted_escalation_groups[level] = [
                {
                    "student_name": spr["student"].full_display_name,
                    "flight_date": spr["flight_date"].strftime("%A, %B %d, %Y"),
                    "days_outstanding": spr["days_outstanding"],
                }
                for spr in sprs
            ]

        context = {
            "instructor_name": instructor.full_display_name,
            "escalation_groups": formatted_escalation_groups,
            "highest_urgency": highest_urgency,
            "max_days": max_days,
            # Never below 7: no younger report is listed.
            "final_from_days": max(7, get_spr_final_from_days(max_days)),
            "club_name": config.club_name if config else "Soaring Club",
            "club_logo_url": get_absolute_club_logo_url(config),
            "instruction_reports_url": instruction_reports_url,
        }

        # Render email templates
        html_message = render_to_string(
            "instructors/emails/late_sprs_notification.html", context
        )
        text_message = render_to_string(
            "instructors/emails/late_sprs_notification.txt", context
        )

        # Build from email
        default_from = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
        if "@" in default_from:
            domain = default_from.split("@")[-1]
            from_email = f"noreply@{domain}"
        elif config and config.domain_name:
            from_email = f"noreply@{config.domain_name}"
        else:
            from_email = "noreply@manage2soar.com"

        def send_email(address):
            return send_mail(
                subject=subject,
                message=text_message,
                from_email=from_email,
                recipient_list=[address],
                html_message=html_message,
                fail_silently=False,
            )

        outcome, has_notice = deliver_spr_reminder(
            kind=OVERDUE,
            instructor=instructor,
            reports=self._reports(spr_data),
            send_email=send_email,
            max_days=max_days,
            as_of_date=as_of_date,
            resend=resend,
            run=run,
        )
        name = f"{instructor.full_display_name} (pk={instructor.pk})"
        if outcome == ALREADY_REMINDED:
            return outcome
        if outcome == EMAIL_UNDELIVERABLE:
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
                f"No e-mail attempted for {name}: the run stopped sending "
                "because its last sends all failed without an SMTP reply "
                "code. "
                f"{notice_phrase(has_notice)}"
            )
        elif outcome == EMAIL_HELD_PERMANENT:
            self.log_warning(
                f"No e-mail attempted for {name}: {HOLD_TEXT[HOLD_PERMANENT]}. "
                f"{notice_phrase(has_notice)}"
            )
        elif outcome in (EMAILED, IN_APP_ONLY):
            how = "" if outcome == EMAILED else " in-app only (no e-mail address)"
            self.log_success(
                f"Notified {instructor.full_display_name} about "
                f"{len(spr_data)} overdue SPR(s){how}"
            )
        else:
            # EMAIL_HELD_TEMPORARY and EMAIL_FAILED_EARLIER cannot come from
            # an overdue reminder, which has no temporary hold and reaches
            # each instructor once.
            raise ValueError(f"unknown reminder outcome {outcome!r}")
        return outcome
