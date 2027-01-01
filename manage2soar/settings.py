"""Default Django settings for local development, tests, and GKE.

Shared application settings live in settings_common.py. This module configures
GKE and local database, storage, mail, logging, and HTTPS behavior.
"""

import json
import logging
import os
import tempfile
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.shortcuts import redirect
from google.oauth2 import service_account

from manage2soar import settings_common as _common
from manage2soar.settings_common import *  # noqa: F403

if not _common._dotenv_path.exists() and not _common.TESTING:
    logging.getLogger(__name__).warning(
        f".env file not found at {_common._dotenv_path}. Relying on system environment variables."
    )

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DJANGO_DEBUG", "True").lower() in ("true", "1", "yes")
STATIC_ROOT = _common.BASE_DIR / "staticfiles"

INSTALLED_APPS = [*_common.INSTALLED_APPS, "storages"]

_parse_turnstile_verify_timeout = _common._parse_turnstile_verify_timeout

LOGIN_REQUIRED_MIDDLEWARE = ("django.contrib.auth.middleware.AuthenticationMiddleware",)


def login_required_middleware(get_response):
    def middleware(request):
        if not request.user.is_authenticated and not request.path.startswith(
            "/accounts/login/"
        ):
            return redirect("login")
        return get_response(request)

    return middleware


DEFAULT_AIRFIELD_ID = 1


# Database
# https://docs.djangoproject.com/en/5.1/ref/settings/#databases

DATABASES = {
    "default": {
        **_common.postgres_database(),
        "OPTIONS": {"sslmode": os.getenv("DB_SSLMODE", "require")},
    },
    "legacy": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("LEGACY_DB_NAME"),
        "USER": os.getenv("LEGACY_DB_USER"),
        "PASSWORD": os.getenv("LEGACY_DB_PASSWORD"),
        "HOST": os.getenv("LEGACY_DB_HOST", "localhost"),
        "PORT": os.getenv("LEGACY_DB_PORT", "5555"),
    },
}


SOCIAL_AUTH_PIPELINE = (
    # Standard steps
    # Get user details from provider
    "social_core.pipeline.social_auth.social_details",
    "social_core.pipeline.social_auth.social_uid",  # Get provider UID
    # Check if auth is allowed
    "social_core.pipeline.social_auth.auth_allowed",
    # Try to find existing social user
    "social_core.pipeline.social_auth.social_user",
    # 🔁 NEW: Associate by email if not linked yet (password-first → OAuth2)
    "social_core.pipeline.social_auth.associate_by_email",
    # 🛠️ Custom steps — insert after association
    "members.pipeline.debug_pipeline_data",  # Log details
    # 🚫 Issue #164: Redirect unknown users to membership application
    "members.pipeline.redirect_unknown_users_to_application",
    # Create proper username format (only for existing users)
    "members.pipeline.create_username",
    # Default username getter
    "social_core.pipeline.user.get_username",
    # 🚫 REMOVED: No longer create users automatically
    # "social_core.pipeline.user.create_user",  # Issue #164
    "members.pipeline.set_default_membership_status",  # Set membership status
    # Fetch profile picture from Google
    "members.pipeline.fetch_google_profile_picture",
    # Standard steps to finalize
    "social_core.pipeline.social_auth.associate_user",  # Link social to user
    "social_core.pipeline.social_auth.load_extra_data",  # Load extras
    "social_core.pipeline.user.user_details",  # Update user fields
)

# ---- Google Cloud Storage (GCS) / django-storages config ----
# All GCS-related settings consolidated here for clarity
# GCS is optional - if GS_BUCKET_NAME is not set, use local storage
#############################################################
GS_BUCKET_NAME = os.getenv("GS_BUCKET_NAME")

GS_MEDIA_LOCATION = os.getenv("GS_MEDIA_LOCATION", f"{_common.CLUB_PREFIX}/media")
GS_STATIC_LOCATION = os.getenv("GS_STATIC_LOCATION", f"{_common.CLUB_PREFIX}/static")
STATS_DUMP_ROOT = os.getenv("STATS_DUMP_ROOT")

# Newsletter PDF storage (issue #1235): genuinely private, never the public
# media bucket. GCS mode requires GS_NEWSLETTER_BUCKET_NAME (a dedicated
# bucket, distinct from GS_BUCKET_NAME); local mode uses
# NEWSLETTER_STORAGE_ROOT, validated to sit outside every served directory.
GS_NEWSLETTER_BUCKET_NAME = os.getenv("GS_NEWSLETTER_BUCKET_NAME")
NEWSLETTER_STORAGE_ROOT = os.getenv("NEWSLETTER_STORAGE_ROOT")
# Redirects stay disabled until archive import validation is complete.
try:
    NEWSLETTER_CUTOVER_REDIRECTS = json.loads(
        os.getenv("NEWSLETTER_CUTOVER_REDIRECTS") or "{}"
    )
except json.JSONDecodeError as exc:
    raise ImproperlyConfigured(
        f"NEWSLETTER_CUTOVER_REDIRECTS must be a JSON object: {exc}"
    ) from exc

# Credentials for GCS (only load if using GCS)
if GS_BUCKET_NAME:
    GS_PROJECT_ID = os.getenv("GS_PROJECT_ID")  # optional
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if cred_path:
        GS_CREDENTIALS = service_account.Credentials.from_service_account_file(
            cred_path
        )

    # Django 5.1+ storage backend configuration
    # Use GCP for both media and static files (multi-tenant ready)
    STORAGES = {
        "default": {
            "BACKEND": "manage2soar.storage_backends.MediaRootGCS",
        },
        "import_export": {
            "BACKEND": "manage2soar.storage_backends.PrivateImportExportGCS",
        },
        "stats_dumps": {
            "BACKEND": "manage2soar.storage_backends.PrivateStatsDumpGCS",
        },
        # Newsletter PDFs: dedicated private bucket (GS_NEWSLETTER_BUCKET_NAME),
        # fail-closed if unset or equal to the public media bucket (issue #1235).
        "newsletters": {
            "BACKEND": "manage2soar.storage_backends.NewsletterPDFGCS",
        },
        "staticfiles": {
            "BACKEND": "manage2soar.storage_backends.StaticRootGCS",
        },
    }

    GS_IMPORT_EXPORT_BUCKET_NAME = os.getenv("GS_IMPORT_EXPORT_BUCKET_NAME")
    GS_DEFAULT_ACL = os.getenv("GS_DEFAULT_ACL", "publicRead")

    # Multi-tenant GCP URLs
    if DEBUG:
        # Development: Serve static files locally
        STATIC_URL = f"/{_common.CLUB_PREFIX}/static/"
        MEDIA_URL = f"/{_common.CLUB_PREFIX}/media/"
    else:
        # Production: Serve static files from Google Cloud Storage
        MEDIA_URL = os.getenv(
            "MEDIA_URL",
            f"https://storage.googleapis.com/{GS_BUCKET_NAME}/{GS_MEDIA_LOCATION}/",
        )
        STATIC_URL = os.getenv(
            "STATIC_URL",
            f"https://storage.googleapis.com/{GS_BUCKET_NAME}/{GS_STATIC_LOCATION}/",
        )
else:
    # Local development without GCS - use Django's default file storage.
    # The import/export alias is deliberately OUTSIDE MEDIA_ROOT: when DEBUG=True,
    # urls.py serves the entire MEDIA_ROOT tree unauthenticated via static(),
    # which would expose member import CSVs (PII) over /media/.
    # It is also deliberately placed OUTSIDE the repository checkout (in the
    # OS-managed temp dir), so an abandoned preview CSV never becomes an
    # untracked file that could be committed by accident (issue #1071).
    _import_export_dev_dir = os.getenv(
        "IMPORT_EXPORT_TMP_DIR",
        str(Path(tempfile.gettempdir()) / "m2s-import-export-tmp"),
    )
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "stats_dumps": {
            "BACKEND": "manage2soar.storage_backends.PrivateStatsDumpFileSystemStorage",
        },
        "import_export": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {
                "location": _import_export_dev_dir,
            },
        },
        # Newsletter PDFs (issue #1235): private directory outside MEDIA_ROOT
        # (which DEBUG-mode urls.py serves unauthenticated via static()).
        "newsletters": {
            "BACKEND": "manage2soar.storage_backends.NewsletterPrivateFileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    STATIC_URL = "/static/"
    MEDIA_URL = "/media/"
    MEDIA_ROOT = _common.BASE_DIR / "media"

TINYMCE_JS_URL = _common.tinymce_js_url(STATIC_URL)


# The GKE global external LB appends exactly one trusted address (its own IP)
# after the real client in the XFF chain, so the client is second-from-right.
# See utils.ip_utils.get_client_ip and the GCP external LB X-Forwarded-For docs.
CLIENT_IP_TRAILING_PROXIES = 1
# Only accept forwarded addresses from explicitly configured pod-facing proxies.
# Set to the actual GKE proxy/node CIDRs at deployment; empty is fail-closed.
CLIENT_IP_TRUSTED_PROXIES = os.getenv("CLIENT_IP_TRUSTED_PROXIES", "").split(",")

# ALLOWED_HOSTS configuration
# Multi-tenant system: Populated via DJANGO_ALLOWED_HOSTS environment variable
# The IaC deployment (Ansible) dynamically builds this from tenant domain configurations
# Never hardcode specific club domains here - breaks multi-tenant model
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Trust X-Forwarded-Proto header for HTTPS detection (required for OAuth2 redirect URI to use https)
# Only enable in production behind a reverse proxy (causes issues in development)
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


#############################################################
# Email Configuration
#############################################################

# Mail server API key for fetching member lists
# Email backend configuration. Deployment templates provide an environment
# value; the fallback preserves console output in DEBUG and SMTP in production.
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND",
    (
        "django.core.mail.backends.console.EmailBackend"
        if DEBUG
        else "django.core.mail.backends.smtp.EmailBackend"
    ),
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "localhost" if DEBUG else "mail.smtp2go.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() == "true"
if os.getenv("EMAIL_HOST_USER"):
    EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER")
    EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "30"))

EMAIL_DEV_MODE = os.getenv("EMAIL_DEV_MODE", "false").lower() == "true"

# Development vs Production URLs
# Use environment variables to configure site URL and CSRF trusted origins
# This allows proper multi-tenant deployment and single-host mode support
#
# Issue #536: Changed from hardcoded URLs to environment variables
#
# Validation behavior:
# - Development (DEBUG=True): Falls back to localhost:8001 defaults if not set
# - Production (DEBUG=False): Raises ValueError if SITE_URL or CSRF_TRUSTED_ORIGINS not set
# - CSRF_TRUSTED_ORIGINS: Comma-separated list, empty strings filtered out after strip()
#
# Testing notes:
# These settings are validated at module import time, which makes unit testing complex
# because pytest-django loads settings before tests run. Validation is manually verified:
# 1. Production mode without SITE_URL → ValueError (verified in K8s deployment testing)
# 2. Production mode without CSRF_TRUSTED_ORIGINS → ValueError (verified in K8s testing)
# 3. Development mode defaults work (verified in local runserver)
# 4. Comma-separated parsing works (verified in multi-domain tenant configs)
# 5. Empty string filtering works (verified in Ansible template rendering)
if DEBUG:
    CSRF_TRUSTED_ORIGINS = [
        origin.strip()
        for origin in os.getenv(
            "CSRF_TRUSTED_ORIGINS", "http://127.0.0.1:8001,http://localhost:8001"
        ).split(",")
        if origin.strip()
    ]
    SITE_URL = os.getenv("SITE_URL", "http://127.0.0.1:8001")
else:
    # Production: require SITE_URL and CSRF_TRUSTED_ORIGINS to be set in environment
    CSRF_TRUSTED_ORIGINS = [
        origin.strip()
        for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",")
        if origin.strip()
    ]
    SITE_URL = os.getenv("SITE_URL", "")

    # Validate that SITE_URL is set in production
    if not SITE_URL:
        raise ValueError(
            "SITE_URL environment variable must be set in production (DEBUG=False). "
            "Example: SITE_URL=https://manage2soar.yourclub.org"
        )

    # Validate that CSRF_TRUSTED_ORIGINS is set in production
    if not CSRF_TRUSTED_ORIGINS:
        raise ValueError(
            "CSRF_TRUSTED_ORIGINS environment variable must be set in production (DEBUG=False). "
            "Example: CSRF_TRUSTED_ORIGINS=https://manage2soar.yourclub.org"
        )

# Default sender address - can be overridden per-club via siteconfig
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@manage2soar.com")
EMAIL_SUBJECT_PREFIX = "[Manage2Soar] "

#############################################################
# Security Settings for Production Deployment
# These can be overridden via environment variables
#############################################################

# HTTPS Security Settings - Only enable in production
if not DEBUG:
    # HTTP Strict Transport Security (HSTS)
    # Only enable in production with HTTPS - prevents man-in-the-middle attacks
    # WARNING: Once enabled, this cannot be easily reversed!
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))  # 1 year
    if SECURE_HSTS_SECONDS > 0:
        SECURE_HSTS_INCLUDE_SUBDOMAINS = True
        SECURE_HSTS_PRELOAD = True

    # Force HTTPS redirect - only enable in production
    SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "True").lower() in (
        "true",
        "1",
        "yes",
    )

    # Secure cookies - only sent over HTTPS
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "True").lower() in (
        "true",
        "1",
        "yes",
    )

    # Secure CSRF cookies - only sent over HTTPS
    CSRF_COOKIE_SECURE = os.getenv("CSRF_COOKIE_SECURE", "True").lower() in (
        "true",
        "1",
        "yes",
    )

    # SameSite cookie settings to prevent CSRF attacks
    # Lax = cookies sent with same-site requests and top-level navigation (recommended)
    # Strict = cookies only sent with same-site requests (more restrictive)
    # None = cookies sent with all requests (requires Secure flag)
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax")

    # Secure kiosk cookies - only sent over HTTPS (Issue #364)
    KIOSK_COOKIE_SECURE = os.getenv("KIOSK_COOKIE_SECURE", "True").lower() in (
        "true",
        "1",
        "yes",
    )
else:
    # Development settings - disable all HTTPS enforcement
    SECURE_HSTS_SECONDS = 0
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax")
    # KIOSK_COOKIE_SECURE should be True in production to prevent session hijacking
    # WARNING: Deploying with DEBUG=True in production will set this to False,
    # creating a security vulnerability. Middleware logs warnings if cookies are
    # sent over insecure connections.
    KIOSK_COOKIE_SECURE = False


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        "social": {
            "handlers": ["console"],
            "level": "DEBUG",
        },
        "duty_roster.generator": {
            "handlers": ["console"],
            "level": "WARNING",
        },
        # Log CSRF failures and security warnings to stdout in all environments
        # (Django's default console handler is filtered to DEBUG=True only)
        "django.security": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        # Log CSRF failures (403) and other 4xx/5xx HTTP errors to stdout.
        # Note: django.request only emits WARNING for 4xx and ERROR for 5xx;
        # it does NOT log successful 2xx/3xx requests at any level.
        # For access-log-level visibility, use gunicorn's --access-logfile -
        # (already configured in Dockerfile).
        "django.request": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}

handler403 = "members.views.custom_permission_denied_view"


TINYMCE_PDF_TRUSTED_URL_PREFIXES = _common.tinymce_pdf_trusted_url_prefixes(DEBUG)

TINYMCE_DEFAULT_CONFIG = {
    **_common._common_tinymce_config,
    "height": 500,
    "plugins": "image link media code lists table fullscreen advlist autolink anchor searchreplace visualblocks insertdatetime help wordcount",
    "toolbar": (
        "undo redo | blocks | bold italic underline | alignleft aligncenter alignright alignjustify | "
        "bullist numlist outdent indent | link image media insertpdf | table | code | fullscreen | help"
    ),
    "image_caption": True,
    "automatic_uploads": True,
    "file_picker_types": "image media",
    "media_live_embeds": True,
    "pdf_trusted_url_prefixes": TINYMCE_PDF_TRUSTED_URL_PREFIXES,
    # FIX FOR ISSUE #277 - YOUTUBE ERROR 153: Multiple approaches to ensure proper referrer policy
    # YouTube Error 153 occurs when referrer policy is too restrictive (e.g., 'no-referrer')
    # Using 'strict-origin-when-cross-origin' allows YouTube to verify the embedding domain
    # NOTE: These callbacks cannot be defined here as they require JavaScript functions.
    # They are defined in JavaScript that extends TinyMCE initialization.
    # See: static/js/tinymce-youtube-fix.js for the actual implementation
    "images_upload_url": "/members/tinymce-upload/",
    "images_upload_credentials": True,  # include CSRF token
    # Issue #322: Force tables to use responsive CSS by default
    "table_default_attributes": {"border": "1"},
    "table_default_styles": {
        "width": "100%",
        "max-width": "100%",
        "table-layout": "fixed",
    },
    # Use responsive sizing mode (replaces deprecated table_responsive_width)
    "table_sizing_mode": "responsive",
    "table_toolbar": (
        "tableprops cellprops | "
        "tableinsertrowbefore tableinsertrowafter tabledeleterow | "
        "tableinsertcolbefore tableinsertcolafter tabledeletecol"
    ),
    # Apply content CSS in the editor to match rendered output
    "content_style": """
        table { width: 100% !important; max-width: 100% !important; table-layout: fixed !important; }
        td, th { word-break: break-word; white-space: normal !important; }
        .pdf-container { margin: 1em 0; text-align: center; border: 1px solid #ddd; border-radius: 8px; padding: 10px; background-color: #f9f9f9; }
        .pdf-container iframe { max-width: 100%; border: none; border-radius: 4px; }
    """,
    "promotion": False,  # Disable TinyMCE 'Upgrade' button
    "license_key": "gpl",  # Use GPL license for open source projects
}
