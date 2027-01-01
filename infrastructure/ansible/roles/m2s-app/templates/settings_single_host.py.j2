"""Single-host Django settings for nginx and local filesystem storage."""

import os
import tempfile
from pathlib import Path

from manage2soar import settings_common as _common
from manage2soar.settings_common import *  # noqa: F403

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
    if DEBUG or _common.TESTING:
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

# WhiteNoise serves local assets after SecurityMiddleware. Handle social-auth
# exceptions at the end of the request middleware chain.
_after_security = (
    _common.MIDDLEWARE.index("django.middleware.security.SecurityMiddleware") + 1
)
MIDDLEWARE = [
    *_common.MIDDLEWARE[:_after_security],
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *_common.MIDDLEWARE[_after_security:],
    "social_django.middleware.SocialAuthExceptionMiddleware",
]

# Database - PostgreSQL (single-host deployment)
DATABASES = {"default": _common.postgres_database()}

# Leave sslmode to libpq unless the deployment explicitly sets DB_SSLMODE.
# This preserves libpq's default and honors PGSSLMODE for existing installs.
if os.getenv("DB_SSLMODE"):
    DATABASES["default"]["OPTIONS"] = {"sslmode": os.environ["DB_SSLMODE"]}

# Static files (CSS, JavaScript, Images) - LOCAL FILESYSTEM
STATIC_URL = "/static/"
STATIC_ROOT = os.getenv("STATIC_ROOT", "/var/www/m2s/static")
TINYMCE_JS_URL = _common.tinymce_js_url(STATIC_URL)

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
        if _common.TESTING or DEBUG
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
        if _common.TESTING or DEBUG
        else "/opt/m2s/newsletters"
    ),
)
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
            if _common.TESTING
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}

# The single-host topology is a single-hop reverse proxy in front of the app
# (the public proxy owns 80/443 and forwards to this backend), so the XFF chain
# carries only the real client — the last entry.  CLIENT_IP_TRAILING_PROXIES=0
# selects that last entry (see utils.ip_utils.get_client_ip).
CLIENT_IP_TRAILING_PROXIES = 0
# nginx connects to the app locally and replaces XFF with its observed peer.
CLIENT_IP_TRUSTED_PROXIES = os.getenv(
    "CLIENT_IP_TRUSTED_PROXIES", "127.0.0.1/32,::1/128"
).split(",")

# Social Auth configuration (Google OAuth)
SOCIAL_AUTH_GOOGLE_OAUTH2_SCOPE = [
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]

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

# Email configuration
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
    "KIOSK_COOKIE_SECURE", "False" if _common.TESTING or DEBUG else "True"
).lower() in ("true", "1", "yes")

# TinyMCE configuration
TINYMCE_PDF_TRUSTED_URL_PREFIXES = _common.tinymce_pdf_trusted_url_prefixes(DEBUG)

TINYMCE_DEFAULT_CONFIG = {
    **_common._common_tinymce_config,
    "height": 400,
    "plugins": "advlist autolink lists link image charmap preview anchor searchreplace visualblocks code fullscreen insertdatetime media table paste code help wordcount",
    "toolbar": "undo redo | formatselect | bold italic backcolor | alignleft aligncenter alignright alignjustify | bullist numlist outdent indent | removeformat | insertpdf | help",
    "pdf_trusted_url_prefixes": TINYMCE_PDF_TRUSTED_URL_PREFIXES,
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
