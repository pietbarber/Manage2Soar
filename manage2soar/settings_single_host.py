"""
Django settings for single-host deployment (without Google Cloud Storage).

This settings file extends the base settings but uses local filesystem
storage for static and media files instead of Google Cloud Storage.

Usage:
    DJANGO_SETTINGS_MODULE=manage2soar.settings_single_host
"""

import json
import logging
import os
import re
import tempfile

# Basic Django settings
from datetime import timedelta
from pathlib import Path

from django.contrib.messages import constants as messages
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from manage2soar.settings_env import is_testing

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Test detection is limited to explicit configuration and test runner names.
# It must never enable DEBUG or weaken production security defaults.
TESTING = is_testing()

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("DJANGO_SECRET_KEY not set in environment!")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() in (
    "true",
    "1",
    "yes",
)

ALLOWED_HOSTS = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Deployment/bootstrap fallback for links when SiteConfiguration is unavailable.
# Once the database is available, SiteConfiguration.canonical_url is authoritative.
SITE_URL = os.getenv("SITE_URL", "")
if not SITE_URL:
    if DEBUG or TESTING:
        SITE_URL = "http://127.0.0.1:8001"
    else:
        # Validate that SITE_URL is set in production
        raise ValueError(
            "SITE_URL environment variable must be set in production (DEBUG=False). "
            "Example: SITE_URL=https://manage2soar.yourclub.org"
        )

# Keep trusted origins aligned with the base/GKE settings.  The deployment
# template always supplies CSRF_TRUSTED_ORIGINS; fall back to SITE_URL so a
# manually configured single-host install still works without a second source
# of truth for its public origin.
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CSRF_TRUSTED_ORIGINS",
        SITE_URL or "http://127.0.0.1:8001",
    ).split(",")
    if origin.strip()
]

# Application definition
INSTALLED_APPS = [
    "import_export",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "reversion",
    "django_htmx",
    "django_extensions",
    "tinymce",
    "social_django",
    "members",
    "billing.apps.BillingConfig",
    "logsheet",
    "duty_roster",
    "analytics",
    "instructors",
    "cms",
    "newsletters",
    "notifications",
    "siteconfig",
    "knowledgetest",
    "utils",
    "widget_tweaks",
    "axes",  # Issue #1110: login rate limiting
]

MIDDLEWARE = [
    "utils.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "axes.middleware.AxesMiddleware",  # Issue #1110: login rate limiting
    "members.role_preview.RolePreviewMiddleware",
    "utils.middleware.KioskAutoLoginMiddleware",  # Issue #364: Kiosk auto-reauth
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
    "social_django.middleware.SocialAuthExceptionMiddleware",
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

# Database - PostgreSQL (single-host deployment)
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "300")),
        "CONN_HEALTH_CHECKS": True,
    },
}

# Leave sslmode to libpq unless the deployment explicitly sets DB_SSLMODE.
# This preserves libpq's default and honors PGSSLMODE for existing installs.
if os.getenv("DB_SSLMODE"):
    DATABASES["default"]["OPTIONS"] = {"sslmode": os.environ["DB_SSLMODE"]}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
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

# Static files (CSS, JavaScript, Images) - LOCAL FILESYSTEM
STATIC_URL = "/static/"
STATIC_ROOT = os.getenv("STATIC_ROOT", "/var/www/m2s/static")
STATICFILES_DIRS = [BASE_DIR / "static"]
TINYMCE_JS_URL = os.getenv("TINYMCE_JS_URL", f"{STATIC_URL}tinymce/tinymce.min.js")

# Media files - LOCAL FILESYSTEM
MEDIA_URL = "/media/"
MEDIA_ROOT = os.getenv("MEDIA_ROOT", "/var/www/m2s/media")

# Use WhiteNoise for serving static files (no GCS needed)
#
# The import/export alias is deliberately placed OUTSIDE MEDIA_ROOT. Nginx
# aliases all of /var/www/m2s/media to the public /media/ URL, so any file
# under MEDIA_ROOT (including member import CSVs) would be web-accessible.
# The dedicated directory is provisioned (and cleaned up by the systemd-tmpfiles
# retention rule) by the m2s-app Ansible role, so it stays owned by the app user
# and is never web-served. The m2s_import_export_tmp_dir Ansible variable is the
# single source of truth and is written into app/.env (IMPORT_EXPORT_TMP_DIR),
# which defaults to this same path. Do not point IMPORT_EXPORT_TMP_DIR at an
# unprovisioned path, or the directory may not exist and abandoned member CSVs
# will bypass the retention policy (issue #1071).
IMPORT_EXPORT_TMP_DIR = os.getenv(
    "IMPORT_EXPORT_TMP_DIR",
    (
        str(Path(tempfile.gettempdir()) / "m2s-import-export-tmp")
        if TESTING or DEBUG
        else "/opt/m2s/import-export-tmp"
    ),
)

STATS_DUMP_ROOT = os.getenv("STATS_DUMP_ROOT", "/opt/m2s/stats-dumps")
# Newsletter PDF storage (issue #1235): a private directory nginx never
# serves, outside MEDIA_ROOT (which is publicly aliased). The storage
# backend validates the root at startup and fails closed on misconfiguration.
# Like IMPORT_EXPORT_TMP_DIR, test/debug runs fall back to the OS temp dir;
# production must use the Ansible-provisioned path.
NEWSLETTER_STORAGE_ROOT = os.getenv(
    "NEWSLETTER_STORAGE_ROOT",
    (
        str(Path(tempfile.gettempdir()) / "m2s-newsletters")
        if TESTING or DEBUG
        else "/opt/m2s/newsletters"
    ),
)
# Newsletter cutover redirects (issue #1235, PR 5): operator-set JSON object
# mapping legacy CMS page slugs to newsletter app routes. Same semantics as
# in manage2soar/settings.py; empty by default so legacy pages keep serving
# until an operator opts in after the archive import is validated.
try:
    NEWSLETTER_CUTOVER_REDIRECTS = json.loads(
        os.getenv("NEWSLETTER_CUTOVER_REDIRECTS") or "{}"
    )
except json.JSONDecodeError as exc:
    raise ImproperlyConfigured(
        f"NEWSLETTER_CUTOVER_REDIRECTS must be a JSON object: {exc}"
    ) from exc
STORAGES = {
    "stats_dumps": {
        "BACKEND": "manage2soar.storage_backends.PrivateStatsDumpFileSystemStorage",
    },
    "newsletters": {
        "BACKEND": "manage2soar.storage_backends.NewsletterPrivateFileSystemStorage",
    },
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "import_export": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": IMPORT_EXPORT_TMP_DIR},
    },
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if TESTING
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}
IMPORT_EXPORT_TMP_STORAGE_CLASS = "import_export.tmp_storages.MediaStorage"

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Custom user model
AUTH_USER_MODEL = "members.Member"

# Authentication backends
# AxesCompatBackend must come first so the login throttle (Issue #1110) applies
# to every password login, including single-host deployments (without it this
# settings file would accept unlimited /login/ attempts).
AUTHENTICATION_BACKENDS = (
    "utils.auth_backends.AxesCompatBackend",
    "social_core.backends.google.GoogleOAuth2",
    "django.contrib.auth.backends.ModelBackend",
    "members.auth_backends.QualificationPermissionBackend",
)

#############################################################
# Login throttling (Issue #1110)
#############################################################
# Mirrors manage2soar/settings.py so the single-host deployment enforces the
# same brute-force / spray / stuffing protection on POST /login/.
#
# The single-host topology is a single-hop reverse proxy in front of the app
# (the public proxy owns 80/443 and forwards to this backend), so the XFF chain
# carries only the real client — the last entry.  CLIENT_IP_TRAILING_PROXIES=0
# selects that last entry (see utils.ip_utils.get_client_ip).
CLIENT_IP_TRAILING_PROXIES = 0
# nginx connects to the app locally and replaces XFF with its observed peer.
CLIENT_IP_TRUSTED_PROXIES = os.getenv(
    "CLIENT_IP_TRUSTED_PROXIES", "127.0.0.1/32,::1/128"
).split(",")
AXES_ENABLED = True
AXES_FAILURE_LIMIT = 5  # max failures before throttle (per IP AND per username)
AXES_COOLOFF_TIME = timedelta(minutes=15)
AXES_CLIENT_IP_CALLABLE = "utils.ip_utils.get_client_ip"
AXES_LOCKOUT_PARAMETERS = ["username", "ip_address"]
# Do NOT wipe counters on success (a correct password must not clear an
# in-flight lockout) and do NOT extend the cooldown on retries while locked.
AXES_RESET_ON_SUCCESS = False
AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False
AXES_VERBOSE = False
AXES_HTTP_RESPONSE_CODE = 200
# Re-render the real login form with the generic error and a single consistent
# status for both HTML and XHR — indistinguishable from a normal failed login.
AXES_LOCKOUT_CALLABLE = "utils.axes_views.lockout_response"
AXES_COOLOFF_MESSAGE = (
    "Please enter a correct username and password. "
    "Note that both fields may be case-sensitive."
)

# Social Auth configuration (Google OAuth)
SOCIAL_AUTH_GOOGLE_OAUTH2_KEY = os.getenv("SOCIAL_AUTH_GOOGLE_OAUTH2_KEY")
SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET = os.getenv("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET")
SOCIAL_AUTH_GOOGLE_OAUTH2_SCOPE = [
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]
SOCIAL_AUTH_FIELDS_STORED_IN_SESSION = ["next"]
SOCIAL_AUTH_PROTECTED_USER_FIELDS = ["first_name", "last_name", "email"]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

SOCIAL_AUTH_PIPELINE = (
    "social_core.pipeline.social_auth.social_details",
    "social_core.pipeline.social_auth.social_uid",
    "social_core.pipeline.social_auth.auth_allowed",
    "social_core.pipeline.social_auth.social_user",
    "social_core.pipeline.user.get_username",
    "social_core.pipeline.social_auth.associate_by_email",
    "social_core.pipeline.user.create_user",
    "members.pipeline.fetch_google_profile_picture",
    "social_core.pipeline.social_auth.associate_user",
    "social_core.pipeline.social_auth.load_extra_data",
    "social_core.pipeline.user.user_details",
)

# Club prefix for multi-tenant support
CLUB_PREFIX = os.getenv("CLUB_PREFIX", "ssc")

# Validate CLUB_PREFIX to prevent path traversal attacks

if not re.match(r"^[a-zA-Z0-9-]+$", CLUB_PREFIX):
    raise Exception(
        f"Invalid CLUB_PREFIX '{CLUB_PREFIX}'. "
        "CLUB_PREFIX must contain only alphanumeric characters and hyphens."
    )

# Email configuration
M2S_MAIL_API_KEY = os.getenv("M2S_MAIL_API_KEY", "")
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend"
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "25"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "False").lower() in ("true", "1", "yes")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "20"))
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@example.com")
EMAIL_DEV_MODE = os.getenv("EMAIL_DEV_MODE", "false").lower() in ("true", "1", "yes")
EMAIL_DEV_MODE_REDIRECT_TO = os.getenv("EMAIL_DEV_MODE_REDIRECT_TO", "")

# Cloudflare Turnstile (issue #1099) - public Contact Us form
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

# Security settings for production
# Only enable SSL-related settings if SSL is actually configured
SSL_ENABLED = os.getenv("SSL_ENABLED", "False").lower() in ("true", "1", "yes")

if not DEBUG:
    if SSL_ENABLED:
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
        SECURE_SSL_REDIRECT = True
        SESSION_COOKIE_SECURE = True
        CSRF_COOKIE_SECURE = True
        # Match the base/GKE production policy.  HSTS is only safe once the
        # deployment is actually serving HTTPS end to end.
        SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))
        if SECURE_HSTS_SECONDS > 0:
            SECURE_HSTS_INCLUDE_SUBDOMAINS = True
            SECURE_HSTS_PRELOAD = True
    # SameSite cookie settings to prevent CSRF attacks.  Lax keeps ordinary
    # same-site requests and top-level navigation working.
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax")
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"

# Kiosk cookies follow the same rule as session/CSRF cookies: secure by
# default for a real single-host deployment, but usable over HTTP in local
# development and tests.  Always define the setting because kiosk views are
# also exercised while migrations are being applied.
KIOSK_COOKIE_SECURE = os.getenv(
    "KIOSK_COOKIE_SECURE", "False" if TESTING or DEBUG else "True"
).lower() in ("true", "1", "yes")

# TinyMCE configuration
TINYMCE_PDF_TRUSTED_URL_PREFIXES = [
    prefix.strip()
    for prefix in os.getenv(
        "TINYMCE_PDF_TRUSTED_URL_PREFIXES",
        "https://example.com/cms/document-pdf/" if DEBUG else "",
    ).split(",")
    if prefix.strip()
]

PDF_VIEWER_URL = "/cms/pdf-viewer/pdfjs-viewer/viewer.html"
CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS = [
    host.strip().lower()
    for host in os.getenv("CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS", "").split(",")
    if host.strip()
]
CMS_EXTERNAL_PDF_PROXY_CACHE_TTL_SECONDS = int(
    os.getenv("CMS_EXTERNAL_PDF_PROXY_CACHE_TTL_SECONDS", str(60 * 60 * 24))
)
CMS_EXTERNAL_PDF_PROXY_URL = "/cms/external-pdf-proxy/"
CMS_EXTERNAL_PDF_PROXY_SIGN_URL = "/cms/external-pdf-sign/"
PDF_EXTERNAL_PROXY_URL_FOR_CLIENT = (
    CMS_EXTERNAL_PDF_PROXY_URL if CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS else ""
)

TINYMCE_DEFAULT_CONFIG = {
    "relative_urls": False,
    "remove_script_host": True,
    "convert_urls": False,
    "height": 400,
    "menubar": "file edit view insert format tools table help",
    "plugins": "advlist autolink lists link image charmap preview anchor searchreplace visualblocks code fullscreen insertdatetime media table paste code help wordcount",
    "toolbar": "undo redo | formatselect | bold italic backcolor | alignleft aligncenter alignright alignjustify | bullist numlist outdent indent | removeformat | insertpdf | help",
    "sandbox_iframes": True,
    "pdf_trusted_url_prefixes": TINYMCE_PDF_TRUSTED_URL_PREFIXES,
    "pdf_viewer_url": PDF_VIEWER_URL,
    "pdf_external_proxy_url": PDF_EXTERNAL_PROXY_URL_FOR_CLIENT,
    "pdf_external_proxy_allowed_hosts": CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS,
    "pdf_external_sign_url": CMS_EXTERNAL_PDF_PROXY_SIGN_URL,
    # Image uploads for the rich-text editors (including the newsletter
    # masthead/summary editor, issue #1374) hit the members-only endpoint
    # that saves into public media storage; kept in sync with settings.py.
    "images_upload_url": "/members/tinymce-upload/",
    "images_upload_credentials": True,  # include CSRF token
    "extended_valid_elements": (
        "iframe[src|width|height|frameborder|sandbox|referrerpolicy|loading|title|allow|allowfullscreen],"
        "div[class|style]"
    ),
    "valid_children": "+div[iframe|p],+body[div]",
}

# Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "file": {
            "level": "INFO",
            "class": "logging.FileHandler",
            "filename": os.getenv("DJANGO_LOG_FILE", "/var/log/m2s/django.log"),
            "formatter": "verbose",
        },
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["file", "console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["file", "console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

# Django messages framework tags

MESSAGE_TAGS = {
    messages.ERROR: "danger",
}
