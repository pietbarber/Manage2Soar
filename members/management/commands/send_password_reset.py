"""E-mail password reset links to one or more members from the command line.

Usage::

    python manage.py send_password_reset member@example.com [other@example.com ...]
    python manage.py send_password_reset --dry-run member@example.com

The message is built and sent by the code behind the "Forgot your password?"
page: a subclass of the same form (``DirectRecipientPasswordResetForm``), the
same templates and the same canonical link. The link is Django's ordinary
reset link, valid for ``PASSWORD_RESET_TIMEOUT``. No password is changed
unless the member follows the link and sets a new one. One detail differs:
the site name in the subject and footer is always the canonical host (and
port, if any), where the web page uses the host the member was browsing.

Unlike the web page, which never reveals whether an address belongs to an
account, the command tells the operator which addresses were not sent a link
and why.

As on the web page, ``EMAIL_DEV_MODE`` redirection is not applied (see
``DirectRecipientPasswordResetForm``), so messages go to the members' own
addresses. Because an operator can reach many members at once, the command
refuses to send while dev mode is on unless ``--allow-dev-mode`` is given.

Before sending anything it prints the address the links will point to and the
e-mail backend in use. A real run is then refused, before any reset link is
built, when:

- the e-mail backend does not deliver mail (console, file, in-memory, dummy).
  The console and file backends would write working reset links to the
  terminal or to disk. ``--dry-run`` checks addresses and accounts without
  building a link. ``--allow-non-delivering-backend`` is the opt-in for a
  test instance: messages are handed to the backend and reported as not
  delivered. The flag is refused on a backend that delivers.
- the links would not be ``https://``, or would only work on this machine;
- dev mode is on and ``--allow-dev-mode`` was not given.

The last two apply only when mail would really be delivered: ``--dry-run``
and ``--allow-non-delivering-backend`` runs warn instead.

"Sent" means the e-mail backend accepted the message, not that it reached the
member's inbox. A message the backend does not accept is reported as not sent.
"""

import logging
import smtplib
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from members.email_identity import email_matches, normalize_email
from members.forms import DirectRecipientPasswordResetForm
from utils.email import get_dev_mode_info
from utils.url_helpers import _is_loopback_host, get_canonical_url

logger = logging.getLogger(__name__)

# The templates the "password_reset" URL in manage2soar/urls.py ends up using,
# so the command and the web page send the same message. That URL sets the
# subject and HTML templates and leaves the plain-text body on Django's
# default, which is also the .html template. (password_reset_email.txt exists
# but that URL does not use it; if that changes, change TEXT_TEMPLATE too.)
SUBJECT_TEMPLATE = "registration/password_reset_subject.txt"
TEXT_TEMPLATE = "registration/password_reset_email.html"
HTML_TEMPLATE = "registration/password_reset_email.html"

# Django backends that accept a message without delivering it to anyone.
NON_DELIVERING_BACKENDS = (
    "django.core.mail.backends.console.",
    "django.core.mail.backends.dummy.",
    "django.core.mail.backends.filebased.",
    "django.core.mail.backends.locmem.",
)

# Failures the mail transport raises. They are recorded per address so that a
# refused recipient does not stop a batch (an unreachable server fails every
# address, each reported). Anything else is treated as a bug and stops the run.
SEND_ERRORS = (smtplib.SMTPException, OSError)

# The reset form's own address field, so --dry-run and a real run reject the
# same addresses.
_EMAIL_FIELD = DirectRecipientPasswordResetForm.base_fields["email"]


class _SingleMemberResetForm(DirectRecipientPasswordResetForm):
    """Reset form bound to the one member the command already resolved.

    The command looks the account up itself so that it can report why an
    address is skipped. Sending to that same member, rather than letting the
    form look the address up again, keeps "Sent" tied to an actual send.

    This replaces ``DirectRecipientPasswordResetForm.get_users``, which holds
    the form's account rules; ``Command._resolve`` applies the same rules and
    has to be kept in step with it.
    """

    def __init__(self, member, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._member = member
        # Messages the e-mail backend accepted. PasswordResetForm.save()
        # discards what send_mail returns, so it is collected here.
        self.accepted = 0

    def get_users(self, email):
        return [self._member]

    def send_mail(self, *args, **kwargs):
        accepted = super().send_mail(*args, **kwargs)
        self.accepted += accepted or 0
        return accepted


class Command(BaseCommand):
    help = (
        "E-mail a password reset link to each address given, using the "
        "'Forgot your password?' message. Messages go to the members' own "
        "addresses; EMAIL_DEV_MODE does not redirect them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "emails",
            nargs="+",
            metavar="email",
            help="E-mail address of a member account. Give several to send in bulk.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show who would be e-mailed without sending anything.",
        )
        parser.add_argument(
            "--allow-dev-mode",
            action="store_true",
            help=(
                "Send even though EMAIL_DEV_MODE is on. The messages are not "
                "redirected: they go to the members' own addresses."
            ),
        )
        parser.add_argument(
            "--allow-non-delivering-backend",
            action="store_true",
            help=(
                "For test instances only: hand the messages to an e-mail "
                "backend that does not deliver mail (console, file, "
                "in-memory, dummy). The console and file backends write each "
                "message, with its working reset link, to the terminal or to "
                "disk. Refused on a backend that delivers. To check addresses "
                "and accounts without building links, use --dry-run instead."
            ),
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        canonical_url = get_canonical_url()
        canonical = urlparse(canonical_url)
        delivers = self._check_environment(
            canonical_url,
            canonical,
            dry_run,
            options["allow_dev_mode"],
            options["allow_non_delivering_backend"],
        )

        emails = []
        seen = set()
        for raw_email in options["emails"]:
            email = normalize_email(raw_email)
            if email.lower() in seen:
                self.stdout.write(f"Ignoring repeated address {email}")
                continue
            seen.add(email.lower())
            emails.append(email)

        sent = 0
        not_sent = []
        position = 0
        try:
            for position, email in enumerate(emails):
                if self._send_one(email, canonical, dry_run, delivers, not_sent):
                    sent += 1
        except BaseException:
            # Something other than a send failure (a database error, Ctrl-C,
            # a template bug). Say where the run got to before the traceback,
            # so the operator does not have to work it out from the scrollback.
            remaining = ", ".join(emails[position + 1 :]) or "none"
            self.stderr.write(
                f"Stopped early: {sent} {self._verb(dry_run, delivers)}, "
                f"{len(not_sent)} not sent. "
                f"Stopped while handling: {emails[position]} (it may or may "
                "not have been sent; check before re-running). "
                f"Not attempted: {remaining}."
            )
            raise

        summary = f"{sent} {self._verb(dry_run, delivers)}, {len(not_sent)} not sent."
        details = "; ".join(f"{email} ({reason})" for email, reason in not_sent)
        if not_sent:
            self.stdout.write(self.style.WARNING(summary))
            raise CommandError(f"No password reset link was sent to: {details}")
        self.stdout.write(self.style.SUCCESS(summary))

    @staticmethod
    def _verb(dry_run, delivers):
        if dry_run:
            return "would be sent"
        if delivers:
            return "sent"
        return "passed to the e-mail backend but not delivered"

    def _send_one(self, email, canonical, dry_run, delivers, not_sent):
        """Handle one address; return True if its message was handed to the
        e-mail backend (or, in a dry run, would be)."""
        member, reason = self._resolve(email)
        if member is None:
            self._skip(not_sent, email, reason)
            return False

        if dry_run:
            self.stdout.write(f"Would send a password reset link to {email}")
            return True

        form = _SingleMemberResetForm(member, {"email": email})
        if not form.is_valid():
            # _resolve validated the address with the same field, so this is
            # not expected; report what the form said rather than guess.
            self._skip(not_sent, email, form.errors.as_text().replace("\n", " "))
            return False
        try:
            form.save(
                domain_override=canonical.netloc,
                use_https=canonical.scheme == "https",
                subject_template_name=SUBJECT_TEMPLATE,
                email_template_name=TEXT_TEMPLATE,
                html_email_template_name=HTML_TEMPLATE,
            )
        except SEND_ERRORS as exc:
            # One refused recipient should not stop the rest of a batch.
            # Record it and carry on; the CommandError at the end still makes
            # the run exit non-zero. The log gets the member ID and error type
            # only: smtplib puts the refused address in the exception text.
            logger.error(
                "send_password_reset: sending to member %s failed (%s)",
                member.pk,
                type(exc).__name__,
            )
            self._skip(
                not_sent,
                email,
                f"could not be sent ({type(exc).__name__}: {exc})",
            )
            return False

        if not form.accepted:
            # The backend returned 0 without raising: nothing went out.
            logger.error(
                "send_password_reset: the e-mail backend did not accept the "
                "message for member %s",
                member.pk,
            )
            self._skip(not_sent, email, "the e-mail backend did not accept the message")
            return False

        if delivers:
            self.stdout.write(f"Sent a password reset link to {email}")
        else:
            self.stdout.write(
                f"Not delivered (the e-mail backend does not deliver): {email}"
            )
        return True

    def _resolve(self, email):
        """Return ``(member, None)``, or ``(None, reason)`` if no link can go out.

        Rejects a malformed address, then applies the account rules of
        ``DirectRecipientPasswordResetForm.get_users``: the address must
        identify exactly one account and that account must be active.
        """
        try:
            _EMAIL_FIELD.clean(email)
        except ValidationError:
            return None, "not a valid e-mail address"

        matches = list(email_matches(get_user_model()._default_manager.all(), email))
        if not matches:
            return None, "no account has this address"
        if len(matches) > 1:
            member_ids = ", ".join(str(member.pk) for member in matches)
            return None, (
                f"{len(matches)} accounts share this address "
                f"(member IDs {member_ids}); see audit_member_emails"
            )
        if not matches[0].is_active:
            return None, "the account is inactive"
        return matches[0], None

    def _skip(self, not_sent, email, reason):
        # Written as it happens, so the operator still has it if a later
        # address brings the run down.
        self.stderr.write(f"Not sent to {email}: {reason}")
        not_sent.append((email, reason))

    def _check_environment(
        self, canonical_url, canonical, dry_run, allow_dev_mode, allow_non_delivering
    ):
        """Report where links point and how mail is sent; refuse unsafe sends.

        Returns True if the e-mail backend delivers mail. Runs before any
        reset link is built. Always refuses when the site address is not an
        http(s) URL with a host, since no link can be built, and when
        ``--allow-non-delivering-backend`` is given on a backend that
        delivers. A real run on a backend that does not deliver is refused
        unless that flag is given. When mail would be delivered, a real run
        is also refused if the links only work on this machine, are not
        https, or dev mode is on without ``--allow-dev-mode``; ``--dry-run``
        and ``--allow-non-delivering-backend`` runs turn those three
        refusals into warnings.
        """
        backend = settings.EMAIL_BACKEND
        delivers = not backend.startswith(NON_DELIVERING_BACKENDS)
        would_deliver = delivers and not dry_run

        if canonical.scheme not in ("http", "https") or not canonical.netloc:
            raise CommandError(
                f"The site address {canonical_url!r} is not an http:// or "
                "https:// URL with a host, so reset links cannot be built. Set "
                "the canonical URL in the site configuration (or SITE_URL)."
            )

        self.stdout.write(f"Links will point to: {canonical_url}")
        self.stdout.write(f"E-mail backend: {backend}")

        if allow_non_delivering and delivers:
            raise CommandError(
                "Nothing was sent: --allow-non-delivering-backend is for test "
                f"instances, but the e-mail backend {backend} delivers mail. "
                "Run the command again without the flag."
            )
        if not delivers and not dry_run and not allow_non_delivering:
            # Refused here, before a link exists: the console and file
            # backends would write working reset links to the terminal or to
            # disk, where they can outlive the operator's session.
            raise CommandError(
                f"Nothing was sent: the e-mail backend {backend} does not "
                "deliver mail, so no member would receive a link. Use "
                "--dry-run to check the addresses and accounts. On a test "
                "instance, --allow-non-delivering-backend hands the messages "
                "to that backend anyway; the console and file backends then "
                "write working reset links to the terminal or to disk."
            )

        if _is_loopback_host(canonical.hostname or ""):
            message = (
                f"links to {canonical_url} only work on this machine. Set the "
                "canonical URL in the site configuration (or SITE_URL) before "
                "e-mailing members."
            )
            if would_deliver:
                raise CommandError(f"Nothing was sent: {message}")
            self.stderr.write(self.style.WARNING(f"Warning: {message}"))
        elif canonical.scheme != "https":
            # A browser that has not visited the site before sends the reset
            # token over plain HTTP before any redirect to HTTPS can happen.
            message = (
                f"links to {canonical_url} are not https, so the reset link "
                "would travel unencrypted. Set an https:// canonical URL in "
                "the site configuration (or SITE_URL) before e-mailing "
                "members."
            )
            if would_deliver:
                raise CommandError(f"Nothing was sent: {message}")
            self.stderr.write(self.style.WARNING(f"Warning: {message}"))

        if not delivers:
            self.stderr.write(
                self.style.WARNING(
                    f"Warning: the e-mail backend {backend} does not deliver "
                    "mail, so nothing will reach members. The console and "
                    "file backends write each message, including its reset "
                    "link, to the terminal or to disk."
                )
            )

        if get_dev_mode_info()[0]:
            message = (
                "EMAIL_DEV_MODE is on, but password reset messages are not "
                "redirected: they are addressed to the members' own addresses."
            )
            if would_deliver and not allow_dev_mode:
                raise CommandError(
                    f"Nothing was sent: {message} Use --dry-run to check the "
                    "list, or --allow-dev-mode to send anyway."
                )
            self.stderr.write(self.style.WARNING(f"Warning: {message}"))

        return delivers
