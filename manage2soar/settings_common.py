"""Settings shared by local development, GKE, and single-host deployments."""

import json
import logging
import os
import re
from datetime import timedelta
from pathlib import Path

from django.contrib.messages import constants as messages
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from manage2soar.settings_env import is_testing

BASE_DIR = Path(__file__).resolve().parent.parent
_dotenv_path = BASE_DIR / ".env"
load_dotenv(_dotenv_path)

# Test detection must never enable DEBUG or weaken production defaults.
TESTING = is_testing()

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("DJANGO_SECRET_KEY not set in environment!")


INSTALLED_APPS = [
    "import_export",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "social_django",
    # Issue #1110: Rate-limit /login/ against brute force, password spraying,
    # and credential stuffing.  Counters persist in PostgreSQL (axes'
    # AccessAttempt / AccessFailureLog models), shared across the 3 gunicorn
    # workers in the GKE pod.
    "axes",
    "tinymce",
    "members",
    "billing.apps.BillingConfig",
    "logsheet",
    "duty_roster",
    "analytics",
    "cms",
    "newsletters",
    "django.contrib.humanize",
    "reversion",
    "django_htmx",
    "django_extensions",
    "instructors.apps.InstructorsConfig",
    "knowledgetest.apps.KnowledgetestConfig",
    "siteconfig",
    "notifications",
    "utils",
    "widget_tweaks",
]

MIDDLEWARE = [
    "utils.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Issue #1110: Login throttling middleware (django-axes).
    "axes.middleware.AxesMiddleware",
    "members.role_preview.RolePreviewMiddleware",
    # Issue #709: KioskAutoLoginMiddleware MUST run before CsrfViewMiddleware.
    # login() calls rotate_token(), which replaces request.META["CSRF_COOKIE"].
    # CsrfViewMiddleware.process_request (running after) overwrites that with
    # the original cookie secret, so process_view validates against the correct
    # token.  If Kiosk ran after CSRF, the rotated secret would cause a 403.
    "utils.middleware.KioskAutoLoginMiddleware",  # Issue #364: Kiosk auto-reauth
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
]

ROOT_URLCONF = "manage2soar.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "members.role_preview.role_preview_context",
                "members.context_processors.authorization",
                "django.contrib.messages.context_processors.messages",
                "social_django.context_processors.backends",
                "social_django.context_processors.login_redirect",
                "django.template.context_processors.static",
                "django.template.context_processors.media",
                "notifications.context_processors.notifications",
                "cms.context_processors.footer_content",
                "duty_roster.context_processors.instructor_pending_requests",
            ],
        },
    },
]

WSGI_APPLICATION = "manage2soar.wsgi.application"


def postgres_database():
    """Build the primary database options shared by both deployments."""
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "300")),
        # Validate the connection before reusing it after idle time.
        "CONN_HEALTH_CHECKS": True,
    }


AUTH_USER_MODEL = "members.Member"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

SOCIAL_AUTH_GOOGLE_OAUTH2_KEY = os.getenv("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY")
SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET = os.getenv("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET")

# Issue #462: Protect member names from being overwritten by Google OAuth data.
# The user_details pipeline step would otherwise update first_name/last_name
# from the Google account on every login. These fields should remain independent
# and editable only by the member or admin.
SOCIAL_AUTH_PROTECTED_USER_FIELDS = ["first_name", "last_name", "email"]

# Issue #674: Preserve the ?next= redirect parameter through the Google OAuth2
# redirect cycle so users land on the page they originally requested.
SOCIAL_AUTH_FIELDS_STORED_IN_SESSION = ["next"]


MESSAGE_TAGS = {
    messages.ERROR: "danger",  # maps Django "error" to Bootstrap "danger"
}


# Password validation
# https://docs.djangoproject.com/en/5.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Multi-tenant support: Club-specific storage paths
CLUB_PREFIX = os.getenv("CLUB_PREFIX", "ssc")  # Default to Skyline Soaring Club

# Validate CLUB_PREFIX to prevent path traversal attacks
if not re.match(r"^[a-zA-Z0-9-]+$", CLUB_PREFIX):
    raise Exception(
        f"Invalid CLUB_PREFIX '{CLUB_PREFIX}'. "
        "CLUB_PREFIX must contain only alphanumeric characters and hyphens. "
        "This prevents path traversal security issues."
    )

# Use a dedicated private storage alias so member import files are not public.
# Its GCS bucket is shared across pods and has an IaC-managed expiration policy.
# See issue #1071.
IMPORT_EXPORT_TMP_STORAGE_CLASS = "import_export.tmp_storages.MediaStorage"


def tinymce_js_url(static_url):
    return os.getenv("TINYMCE_JS_URL", f"{static_url}tinymce/tinymce.min.js")


# Local static files directory (source for collectstatic)
STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("DJANGO_TIMEZONE", "America/New_York")
USE_I18N = True
USE_TZ = True

# Django 6.0 changes the default scheme for URL fields from http to https.
# Opt into that behavior now (our URLs are served over HTTPS) so we stop
# emitting the RemovedInDjango60Warning transitional deprecation.
FORMS_URLFIELD_ASSUME_HTTPS = True

# Default primary key field type
# https://docs.djangoproject.com/en/5.1/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTHENTICATION_BACKENDS = (
    # Issue #1110: Must be FIRST.  Checks the lockout status and raises
    # AxesBackendPermissionDenied if the username or IP has exceeded
    # AXES_FAILURE_LIMIT.  The other backends below still run for non-locked-out
    # attempts and perform the actual authentication.  We use AxesCompatBackend
    # (a thin wrapper) so it tolerates Django's test-client
    # Client.login(username, password) shortcut, which calls authenticate() with
    # no request — see utils/auth_backends.py for the full rationale.
    "utils.auth_backends.AxesCompatBackend",
    "social_core.backends.google.GoogleOAuth2",
    "django.contrib.auth.backends.ModelBackend",
    "members.auth_backends.QualificationPermissionBackend",
)


# Limit both per-IP brute force and per-username password spraying (Issue #1110).
AXES_ENABLED = True
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=15)
AXES_CLIENT_IP_CALLABLE = "utils.ip_utils.get_client_ip"
AXES_LOCKOUT_PARAMETERS = ["username", "ip_address"]
# Do NOT wipe the failure counters on a successful login.  Keeping the
# counters means a correct password cannot be used to "reset" a lockout that
# is already in flight (e.g. an attacker who learns a valid credential keeps
# throttling the victim until the cooldown expires), and it preserves the
# audit trail of prior failures in the same window.  Stale rows are still
# cleaned up by the cleanup_login_attempts CronJob (retention-based).
AXES_RESET_ON_SUCCESS = False
# Do NOT extend the cooldown when a failed attempt is made while already
# locked out.  With the default (True) every additional failed attempt
# during the cooldown refreshes the lockout, effectively letting an attacker
# keep a victim (or a shared-office NAT) locked out indefinitely by retrying.
# False keeps the cooldown fixed to its original start time so it expires
# after a bounded window.
AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False
AXES_VERBOSE = False
AXES_HTTP_RESPONSE_CODE = 200
# Issue #1110: custom lockout rendering.  Instead of the default bare-text/
# JSON/redirect lockout body, this callable re-renders the real login form
# with the same generic "correct username and password" error and returns a
# same 200 status and HTML body for both HTML and XHR clients. The result is
# indistinguishable from an ordinary failed login — no lockout disclosure.
AXES_LOCKOUT_CALLABLE = "utils.axes_views.lockout_response"
# Issue #1110: the lockout response must NOT reveal that the account is
# "locked" — an attacker could use the message difference to fingerprint
# which usernames exist.  Mirror the same generic error text that
# AuthenticationForm uses for a wrong password ("Please enter a correct
# username and password...") so the throttled path is indistinguishable
# from an ordinary failed login.
AXES_COOLOFF_MESSAGE = (
    "Please enter a correct username and password. "
    "Note that both fields may be case-sensitive."
)

# Mail API key used to fetch distribution lists.
M2S_MAIL_API_KEY = os.getenv("M2S_MAIL_API_KEY", "")
# Redirect outgoing messages to these recipients when email dev mode is enabled.
EMAIL_DEV_MODE_REDIRECT_TO = os.getenv("EMAIL_DEV_MODE_REDIRECT_TO", "")

# Legacy import source for the tenant's Turnstile secret. This variable is
# read exactly once, by migration siteconfig.0065, which encrypts its value
# into SiteConfiguration.turnstile_secret_encrypted. Runtime verification
# reads only the admin-entered encrypted field, so once that migration has
# run this variable can be removed from deployment configuration. NEVER put a
# real value in source control or fixtures.
CLOUDFLARE_TURNSTILE_SECRET_KEY = os.getenv("CLOUDFLARE_TURNSTILE_SECRET_KEY", "")

# Fernet key that encrypts the tenant's Turnstile secret before it is stored
# in SiteConfiguration.turnstile_secret_encrypted (issue #1099). Generated
# ONCE per deployment and provisioned from Ansible Vault
# (vault_turnstile_encryption_key); deployment tooling never generates,
# rotates, or logs it. Never derived from SECRET_KEY and never shared between
# deployments. Changing it makes stored ciphertext undecryptable: rotation
# requires re-encrypting credentials (docs/turnstile-contact-protection.md).
# Empty means "not configured": the credential flow fails closed with a safe
# error and never exposes key material.
TURNSTILE_SECRET_ENCRYPTION_KEY = os.getenv("TURNSTILE_SECRET_ENCRYPTION_KEY", "")

# Bounded timeout (seconds) for the siteverify HTTP call. Validated at
# settings load: parse failures, NaN/inf, and non-positive values fall back
# to the 5s default and log a warning naming the variable; the result is
# clamped to [0.5, 30].
TURNSTILE_VERIFY_TIMEOUT_DEFAULT = 5.0
TURNSTILE_VERIFY_TIMEOUT_MIN = 0.5
TURNSTILE_VERIFY_TIMEOUT_MAX = 30.0


def _parse_turnstile_verify_timeout():
    raw = os.getenv("TURNSTILE_VERIFY_TIMEOUT", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        if raw:
            logging.getLogger(__name__).warning(
                "Ignoring malformed TURNSTILE_VERIFY_TIMEOUT; using the default."
            )
        return TURNSTILE_VERIFY_TIMEOUT_DEFAULT
    # NaN fails every comparison, so `not value > 0` also rejects NaN and
    # non-positive values; +inf passes `> 0` and needs the explicit check.
    if not value > 0 or value == float("inf"):
        if raw:
            logging.getLogger(__name__).warning(
                "Ignoring out-of-range TURNSTILE_VERIFY_TIMEOUT; using the default."
            )
        return TURNSTILE_VERIFY_TIMEOUT_DEFAULT
    return max(TURNSTILE_VERIFY_TIMEOUT_MIN, min(TURNSTILE_VERIFY_TIMEOUT_MAX, value))


TURNSTILE_VERIFY_TIMEOUT = _parse_turnstile_verify_timeout()


# Serve PDF.js through Django so the viewer keeps its same-origin credentials.
PDF_VIEWER_URL = "/cms/pdf-viewer/pdfjs-viewer/viewer.html"

# External PDF proxy (Issue #1069 Phase 3): lets the pdf.js viewer render a
# genuinely external (non-uploaded) PDF without depending on that host's CORS
# configuration, by fetching/validating/caching it same-origin instead. Off
# by default (empty allowlist) - a deployment must opt in per external host.
CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS = [
    host.strip().lower()
    for host in os.getenv("CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS", "").split(",")
    if host.strip()
]
CMS_EXTERNAL_PDF_PROXY_CACHE_TTL_SECONDS = int(
    os.getenv("CMS_EXTERNAL_PDF_PROXY_CACHE_TTL_SECONDS", str(60 * 60 * 24))
)
# Relative path only - urlconf isn't loaded yet at settings import time, so
# this can't be reverse()'d; it must match cms/urls.py's "external-pdf-proxy/".
CMS_EXTERNAL_PDF_PROXY_URL = "/cms/external-pdf-proxy/"
CMS_EXTERNAL_PDF_PROXY_SIGN_URL = "/cms/external-pdf-sign/"
# Exposed to the client only when the feature is actually enabled for this
# deployment, so the TinyMCE JS knows whether to route cross-origin PDFs
# through the proxy or fall back to a direct (CORS-dependent) fetch.
PDF_EXTERNAL_PROXY_URL_FOR_CLIENT = (
    CMS_EXTERNAL_PDF_PROXY_URL if CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS else ""
)

_common_tinymce_config = {
    "relative_urls": False,  # prevent ugly ../../../ paths
    "remove_script_host": True,  # strip protocol+host from URLs
    "convert_urls": False,  # Preserve user input (Issue #207).
    "menubar": "file edit view insert format tools table help",
    # Use PDF.js for approved PDF embeds while keeping iframe sandboxing enabled.
    "sandbox_iframes": True,
    "pdf_viewer_url": PDF_VIEWER_URL,
    "pdf_external_proxy_url": PDF_EXTERNAL_PROXY_URL_FOR_CLIENT,
    "pdf_external_proxy_allowed_hosts": CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS,
    "pdf_external_sign_url": CMS_EXTERNAL_PDF_PROXY_SIGN_URL,
    # Image uploads use the members-only endpoint in both deployment variants.
    "images_upload_url": "/members/tinymce-upload/",
    "images_upload_credentials": True,
    # Preserve PDF iframe markup when saving (Issue #341).
    "extended_valid_elements": (
        "iframe[src|width|height|frameborder|sandbox|referrerpolicy|loading|title|allow|allowfullscreen],"
        "div[class|style]"
    ),
    "valid_children": "+div[iframe|p],+body[div]",
}

# Redirects stay disabled until archive import validation is complete.
try:
    NEWSLETTER_CUTOVER_REDIRECTS = json.loads(
        os.getenv("NEWSLETTER_CUTOVER_REDIRECTS") or "{}"
    )
except json.JSONDecodeError as exc:
    raise ImproperlyConfigured(
        f"NEWSLETTER_CUTOVER_REDIRECTS must be a JSON object: {exc}"
    ) from exc


def tinymce_pdf_trusted_url_prefixes(debug):
    return [
        prefix.strip()
        for prefix in os.getenv(
            "TINYMCE_PDF_TRUSTED_URL_PREFIXES",
            "https://example.com/cms/document-pdf/" if debug else "",
        ).split(",")
        if prefix.strip()
    ]
