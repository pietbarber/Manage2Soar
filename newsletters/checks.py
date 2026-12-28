"""Django system checks for newsletter storage configuration.

Newsletter PDFs must live in genuinely private storage (issue #1235). The
storage backends are the hard, fail-closed gate: both validate their
configuration at instantiation and raise ``ImproperlyConfigured`` (with no
silent fallback to public storage), and ``url()`` never produces a direct
storage URL. These checks surface the same misconfigurations with stable
error IDs during ``manage.py check`` (deploy gating), and additionally
catch a missing "newsletters" STORAGES alias, which the backends alone
cannot report.
"""

from django.conf import settings
from django.core.checks import Error, register


@register()
def check_newsletter_storage(app_configs, **kwargs):
    """Fail loudly when the newsletter storage alias is missing or public."""
    errors = []
    storages = getattr(settings, "STORAGES", {})
    if "newsletters" not in storages:
        errors.append(
            Error(
                'settings.STORAGES must define a "newsletters" alias backed '
                "by a private backend (issue #1235).",
                id="newsletters.E003",
            )
        )

    gs_bucket = getattr(settings, "GS_BUCKET_NAME", None)
    if not gs_bucket:
        # Local/filesystem mode: NewsletterPrivateFileSystemStorage validates
        # its root at instantiation and raises ImproperlyConfigured itself.
        return errors

    newsletter_bucket = getattr(settings, "GS_NEWSLETTER_BUCKET_NAME", None)
    if not newsletter_bucket:
        errors.append(
            Error(
                "GS_NEWSLETTER_BUCKET_NAME must be set when GCS is configured; "
                "newsletter PDFs require a dedicated private bucket (issue #1235).",
                id="newsletters.E001",
            )
        )
    elif newsletter_bucket == gs_bucket:
        errors.append(
            Error(
                "GS_NEWSLETTER_BUCKET_NAME must be distinct from the public "
                "media bucket GS_BUCKET_NAME; newsletter PDFs may never live "
                "in public storage.",
                id="newsletters.E002",
            )
        )
    return errors
