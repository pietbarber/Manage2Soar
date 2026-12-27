"""Cron command that reports members who fly but have not done duty.

Built on ``BaseCronJobCommand``. A member is reported when they have an active
membership status, joined more than ``--min-membership-months`` ago (or have
no join date), have at least ``--min-flights`` flights as pilot on finalized
logsheets within ``--lookback-months``, are kept by
``apply_duty_delinquent_exemptions``, and did no duty in that period. Duty
here means appearing as instructor or tow pilot on a flight, or in a crew role
on a logsheet, where the logsheet is finalized; ``DutyAssignment`` rows are
not consulted. A month is counted as 30 days.

When anyone is found, the report is e-mailed to the members flagged
``member_manager`` who have an enabled account, an active membership status
and an e-mail address, and a ``Notification`` is created for each of them.
The command adds no other recipient and has no fallback address: when no
member manager qualifies, the job writes a warning, sends nothing and still
completes successfully.

The report names members and their flying, so it goes only where those
managers will receive it:

- With ``EMAIL_DEV_MODE`` on, the shared mail helper would redirect it to
  the development address. The job writes a warning instead, sends nothing
  and completes.
- On an e-mail backend that does not deliver (console, file, dummy) the job
  fails before the report is rendered; the console and file backends would
  otherwise write it into the job's output or onto disk.

Both apply only when there is somebody to send to.

Each manager gets their own message, so a mail server that refuses one of
them is noticed. A manager's notification is created only when the backend
accepts their message. If a send fails or is not accepted, the job fails
after trying the others, and says how many managers were reached. A manager
who already has this command's notification from the last ``RESEND_WINDOW``
is not sent another copy, so the scheduler's retry of a failed job reaches
only the managers still missing it. That also holds back a second run by
hand the same day, whatever its options; ``--resend`` overrides it.
"Accepted" means the backend took the message, not that it arrived.

With ``--dry-run`` the job sends nothing; it logs who a real run would send
to and who it would hold back, or the no-recipient warning, the dev-mode or
backend warning if one applies, and the members found.

``duty_roster.views.duty_delinquents_detail`` has its own version of the duty
check; a change to the rules here probably belongs there too.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.utils import timezone

from duty_roster.utils.delinquents import apply_duty_delinquent_exemptions
from logsheet.models import Flight, Logsheet
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from utils.email import get_dev_mode_info, send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.url_helpers import build_absolute_url, get_canonical_url

# Django backends that accept a message without delivering it to anyone. The
# in-memory backend is not listed: only the test suite uses it, and it writes
# nothing to the job's output or to disk.
NON_DELIVERING_BACKENDS = (
    "django.core.mail.backends.console.",
    "django.core.mail.backends.dummy.",
    "django.core.mail.backends.filebased.",
)

# How long a manager's notification counts as "this report already reached
# them". Long enough for the scheduler's retries and a rerun by hand, far
# shorter than the month between reports.
RESEND_WINDOW = timedelta(hours=24)

REPORT_URL = "/duty_roster/duty-delinquents/detail/"
NOTIFICATION_PREFIX = "📊 Monthly duty delinquency report:"


class _NotAccepted(Exception):
    """The report could not be handed to the mail server for one recipient."""


class Command(BaseCronJobCommand):
    help = "Generate monthly report of members who are actively flying but haven't performed duty in 12 months"
    job_name = "report_duty_delinquents"
    max_execution_time = timedelta(minutes=30)  # Complex analysis may take time

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "Send the report again to Member Managers who already received "
                "it within the last "
                f"{int(RESEND_WINDOW.total_seconds() // 3600)} hours"
            ),
        )
        parser.add_argument(
            "--lookback-months",
            type=int,
            default=12,
            help="How many months to look back for duty participation (default: 12)",
        )
        parser.add_argument(
            "--min-flights",
            type=int,
            default=3,
            help='Minimum number of flights in the period to be considered "actively flying" (default: 3)',
        )
        parser.add_argument(
            "--min-membership-months",
            type=int,
            default=3,
            help="Minimum months of membership before duty obligation begins (default: 3)",
        )

    def execute_job(self, *args, **options):
        lookback_months = options.get("lookback_months", 12)
        min_flights = options.get("min_flights", 3)
        min_membership_months = options.get("min_membership_months", 3)

        # Calculate date ranges
        today = get_club_today()
        duty_cutoff_date = today - timedelta(days=lookback_months * 30)  # Approximate
        membership_cutoff_date = today - timedelta(days=min_membership_months * 30)

        self.log_info(f"Analyzing duty participation since {duty_cutoff_date}")
        self.log_info(f"Looking for members joined before {membership_cutoff_date}")

        # Step 1: Find all members who have been in the club for 3+ months
        # Use centralized helper for active status filtering
        from members.utils.membership import get_active_membership_statuses

        active_status_names = get_active_membership_statuses()

        eligible_members = Member.objects.filter(
            Q(joined_club__lt=membership_cutoff_date)
            | Q(joined_club__isnull=True),  # Include null join dates
            membership_status__in=active_status_names,  # Only active statuses
        )

        self.log_info(
            f"Found {eligible_members.count()} eligible members (3+ months membership)"
        )

        # Step 2: Find members who have been actively flying
        # Apply duty delinquency exemptions (treasurer, emeritus)
        recent_flight_cutoff = today - timedelta(days=lookback_months * 30)

        # Get members who have flown as pilot in the lookback period
        active_flyers = apply_duty_delinquent_exemptions(
            eligible_members.filter(
                flights_as_pilot__logsheet__log_date__gte=recent_flight_cutoff,
                flights_as_pilot__logsheet__finalized=True,
            )
            .annotate(flight_count=Count("flights_as_pilot", distinct=True))
            .filter(flight_count__gte=min_flights)
            .distinct()
        )

        self.log_info(
            f"Found {active_flyers.count()} actively flying members ({min_flights}+ flights, excluding treasurer and emeritus)"
        )

        if not active_flyers.exists():
            self.log_info(
                "No actively flying members found to check for duty delinquency"
            )
            return

        # Step 3: Check duty participation for active flyers
        duty_delinquents = []

        for member in active_flyers:
            # Check if member has performed any duty in the lookback period
            duty_performed = self._has_performed_duty(member, duty_cutoff_date)

            if not duty_performed:
                # Get member's flight details for the report
                flight_count = Flight.objects.filter(
                    pilot=member,
                    logsheet__log_date__gte=recent_flight_cutoff,
                    logsheet__finalized=True,
                ).count()

                # Get most recent flight date
                recent_flight = (
                    Flight.objects.filter(
                        pilot=member,
                        logsheet__log_date__gte=recent_flight_cutoff,
                        logsheet__finalized=True,
                    )
                    .order_by("-logsheet__log_date")
                    .first()
                )

                duty_delinquents.append(
                    {
                        "member": member,
                        "flight_count": flight_count,
                        "most_recent_flight": (
                            recent_flight.logsheet.log_date if recent_flight else None
                        ),
                        "membership_duration": self._calculate_membership_duration(
                            member, today
                        ),
                    }
                )

        if not duty_delinquents:
            self.log_success(
                "No duty delinquent members found - everyone is participating!"
            )
            return

        self.log_warning(f"Found {len(duty_delinquents)} duty delinquent member(s)")

        # Step 4: Generate and send report
        resend = bool(options.get("resend"))
        if not options.get("dry_run"):
            self._send_delinquency_report(
                duty_delinquents, lookback_months, today, resend=resend
            )
        else:
            plan = self._plan_delivery(resend)
            if plan is not None:
                to_send, _ = plan
                if to_send:
                    self.log_info(
                        f"Would send report to {len(to_send)} Member Manager(s): "
                        f"{', '.join(mm.full_display_name for mm in to_send)}"
                    )
                if get_dev_mode_info()[0]:
                    self._warn(self.DEV_MODE_MESSAGE)
                elif not self._backend_delivers():
                    self._warn(self._no_delivery_message())
            for delinquent in duty_delinquents:
                member = delinquent["member"]
                self.log_info(
                    f"  - {member.full_display_name}: {delinquent['flight_count']} flights, "
                    f"last flight {delinquent['most_recent_flight']}, "
                    f"member for {delinquent['membership_duration']}"
                )

    def _has_performed_duty(self, member, cutoff_date):
        """
        Check if member has performed any duty since cutoff_date.

        Only checks ACTUAL duty performed (flight activity and logsheet assignments),
        not scheduled duty (DutyAssignment). Being scheduled but not showing up
        doesn't count as performing duty.

        Checks Flight records first (instructor/tow pilot activity), then Logsheet
        duty assignments. This order matches the web view implementation.
        """

        # Check Flight records for instructors and tow pilots first
        # (actual flight activity is the most direct form of duty)
        flight_duty = Flight.objects.filter(
            Q(instructor=member) | Q(tow_pilot=member),
            logsheet__log_date__gte=cutoff_date,
            logsheet__finalized=True,
        ).exists()

        if flight_duty:
            return True

        # Also check Logsheet duty assignments (actual operations)
        # (they may have served duty but not flown)
        logsheet_duty = Logsheet.objects.filter(
            Q(duty_officer=member)
            | Q(assistant_duty_officer=member)
            | Q(duty_instructor=member)
            | Q(surge_instructor=member)
            | Q(tow_pilot=member)
            | Q(surge_tow_pilot=member),
            log_date__gte=cutoff_date,
            finalized=True,
        ).exists()

        return logsheet_duty

    def _calculate_membership_duration(self, member, today):
        """Calculate how long the member has been in the club"""
        if member.joined_club:
            delta = today - member.joined_club
            years = delta.days // 365
            months = (delta.days % 365) // 30

            if years > 0:
                return f"{years} year(s), {months} month(s)"
            else:
                return f"{months} month(s)"
        else:
            return "Unknown (no join date)"

    NO_RECIPIENT_MESSAGE = (
        "No Member Manager with an active membership status and an e-mail "
        "address was found, so there is nobody to send the duty delinquency "
        "report to. Flag a member who has an enabled account, an active "
        "membership status and an e-mail address as Member Manager."
    )

    DEV_MODE_MESSAGE = (
        "E-mail dev mode is on (EMAIL_DEV_MODE), which redirects all mail to "
        "the development address. The duty delinquency report names members, "
        "so it is not sent and no notification is created while dev mode is "
        "on. Turn EMAIL_DEV_MODE off to send it to the Member Managers."
    )

    def _no_delivery_message(self):
        return (
            f"The e-mail backend {settings.EMAIL_BACKEND} does not deliver mail, "
            "so the duty delinquency report is not sent and no notification is "
            "created. Set EMAIL_BACKEND to a backend that delivers."
        )

    @staticmethod
    def _backend_delivers():
        return not settings.EMAIL_BACKEND.startswith(NON_DELIVERING_BACKENDS)

    def _warn(self, message):
        # Written at every verbosity, unlike log_warning: at --verbosity 0
        # this line is all that tells such a run from one that sent the report.
        self.stdout.write(self.style.WARNING(f"⚠️ {message}"))

    def _warn_no_recipient(self):
        self._warn(self.NO_RECIPIENT_MESSAGE)

    def _get_report_recipients(self):
        """Return the members who receive the report, in a stable order.

        They are the members flagged ``member_manager`` with an enabled
        account (``is_active``), an active membership status and a non-blank
        e-mail address. The live run and ``--dry-run`` both use this, and the
        command adds no recipient of its own.
        """
        from members.utils.membership import get_active_membership_statuses

        member_managers = Member.objects.filter(
            member_manager=True,
            is_active=True,
            membership_status__in=get_active_membership_statuses(),
            email__isnull=False,
        ).order_by("pk")
        return [mm for mm in member_managers if mm.email.strip()]

    def _plan_delivery(self, resend):
        """Work out who a run sends to; the live run and ``--dry-run`` share it.

        Returns ``None``, after the no-recipient warning, when nobody
        qualifies. Otherwise returns the recipients to send to and those held
        back because they already have this command's notification from the
        last ``RESEND_WINDOW``, and names the latter in a warning. The check
        is on the notification, not on the report's contents, so a second run
        with other options the same day is held back too. ``resend`` (the
        ``--resend`` option) holds nobody back.
        """
        recipients = self._get_report_recipients()
        if not recipients:
            self._warn_no_recipient()
            return None
        if resend:
            return recipients, []
        notified = set(
            Notification.objects.filter(
                user__in=recipients,
                url=REPORT_URL,
                message__startswith=NOTIFICATION_PREFIX,
                created_at__gte=timezone.now() - RESEND_WINDOW,
            ).values_list("user_id", flat=True)
        )
        already_sent = [mm for mm in recipients if mm.pk in notified]
        if already_sent:
            # At every verbosity: when nobody is left to send to, this line
            # is all the run says about the report.
            self._warn(
                "Already sent the report within the last "
                f"{int(RESEND_WINDOW.total_seconds() // 3600)} hours, not sent "
                f"again: {', '.join(mm.full_display_name for mm in already_sent)}. "
                "Use --resend to send it to them again."
            )
        return [mm for mm in recipients if mm.pk not in notified], already_sent

    def _send_delinquency_report(
        self, duty_delinquents, lookback_months, today, resend=False
    ):
        """E-mail the report to each recipient and notify them in-app.

        Nothing is sent when ``_plan_delivery`` leaves nobody to send to, or
        when e-mail dev mode is on (a warning is written); an e-mail backend
        that does not deliver raises ``CommandError``. Both are decided
        before the report is rendered.

        Each recipient gets their own message (addresses are unique among
        members). A send that raises ``OSError`` (which covers
        ``SMTPException``) or ``ValueError`` (an address the backend cannot
        use), or that reports nothing sent, leaves that recipient without a
        notification; the others are still tried, and ``CommandError`` is
        raised at the end with the number reached, counting those held back
        as already sent. An error from creating a notification propagates at
        once.
        """
        plan = self._plan_delivery(resend)
        if plan is None:
            return
        recipients, already_sent = plan
        if not recipients:
            return
        if get_dev_mode_info()[0]:
            self._warn(self.DEV_MODE_MESSAGE)
            return
        if not self._backend_delivers():
            raise CommandError(self._no_delivery_message())
        reached_earlier = len(already_sent)

        # Build report content
        subject = f"Monthly Duty Delinquency Report - {len(duty_delinquents)} Member(s)"

        # Prepare template context
        config = SiteConfiguration.objects.first()

        # Build URLs using canonical base to avoid redundant DB queries
        site_url = get_canonical_url()
        detail_report_url = build_absolute_url(
            "/duty_roster/duty-delinquents/detail/", canonical=site_url
        )
        member_directory_url = build_absolute_url("/members/", canonical=site_url)
        duty_roster_url = build_absolute_url("/duty_roster/", canonical=site_url)

        # Sort by flight count (most active first)
        duty_delinquents.sort(key=lambda x: x["flight_count"], reverse=True)

        # Format delinquent data for templates
        formatted_delinquents = [
            {
                "name": delinquent["member"].full_display_name,
                "email": delinquent["member"].email or "No email on file",
                "membership_status": delinquent["member"].membership_status,
                "membership_duration": delinquent["membership_duration"],
                "flight_count": delinquent["flight_count"],
                "most_recent_flight": delinquent["most_recent_flight"],
            }
            for delinquent in duty_delinquents
        ]

        context = {
            "report_date": today.strftime("%B %Y"),
            "delinquent_count": len(duty_delinquents),
            "lookback_months": lookback_months,
            "delinquents": formatted_delinquents,
            "club_name": config.club_name if config else "Soaring Club",
            "club_logo_url": get_absolute_club_logo_url(config),
            "detail_report_url": detail_report_url,
            "member_directory_url": member_directory_url,
            "duty_roster_url": duty_roster_url,
        }

        # Render email templates
        html_message = render_to_string(
            "duty_roster/emails/duty_delinquency_report.html", context
        )
        text_message = render_to_string(
            "duty_roster/emails/duty_delinquency_report.txt", context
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

        # Each message and its notification share a transaction, with the
        # send last: a failed send leaves no notification, and a failed
        # notification stops the job before that message has left. The
        # notification is also what tells a later run not to send again.
        delivered, refused = [], []
        for member_manager in recipients:
            try:
                with transaction.atomic():
                    Notification.objects.create(
                        user=member_manager,
                        message=(
                            f"{NOTIFICATION_PREFIX} {len(duty_delinquents)} "
                            "member(s) need follow-up"
                        ),
                        url=REPORT_URL,
                    )
                    try:
                        sent = send_mail(
                            subject=subject,
                            message=text_message,
                            from_email=from_email,
                            recipient_list=[member_manager.email.strip()],
                            html_message=html_message,
                            fail_silently=False,
                        )
                    except (OSError, ValueError) as error:
                        raise _NotAccepted(
                            f"{type(error).__name__}: {error}"
                        ) from error
                    if not sent:
                        raise _NotAccepted("the e-mail backend sent nothing")
            except _NotAccepted as error:
                refused.append(member_manager)
                self.log_error(
                    "Duty delinquency report not accepted for "
                    f"{member_manager.full_display_name}: {error}"
                )
                continue
            delivered.append(member_manager)

        if delivered:
            self.log_success(
                f"Duty delinquency report accepted for delivery to {len(delivered)} "
                f"Member Manager(s): {', '.join(mm.full_display_name for mm in delivered)}"
            )
        if refused:
            raise CommandError(
                f"The duty delinquency report reached {len(delivered) + reached_earlier} "
                f"of {len(recipients) + reached_earlier} Member Manager(s). Not "
                f"accepted for: {', '.join(mm.full_display_name for mm in refused)}. "
                "Running the job again within "
                f"{int(RESEND_WINDOW.total_seconds() // 3600)} hours sends only "
                "to them."
            )
