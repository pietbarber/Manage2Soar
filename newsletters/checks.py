"""Django system checks for newsletter storage and cutover configuration.

Newsletter PDFs must live in genuinely private storage (issue #1235). The
storage backends are the hard, fail-closed gate: both validate their
configuration at instantiation and raise ``ImproperlyConfigured`` (with no
silent fallback to public storage), and ``url()`` never produces a direct
storage URL. These checks surface the same misconfigurations with stable
error IDs during ``manage.py check`` (deploy gating), and additionally
catch a missing "newsletters" STORAGES alias, which the backends alone
cannot report.

The cutover check validates the shape of ``NEWSLETTER_CUTOVER_REDIRECTS``
using the same validator the runtime resolver uses, so a malformed entry is
reported at deploy time even though at request time it merely falls back to
the legacy CMS page (fail-safe by design).
"""

from django.conf import settings
from django.core.checks import Error, register

from newsletters.cutover import validate_cutover_entry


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


@register()
def check_newsletter_cutover_config(app_configs, **kwargs):
    """Validate the shape of ``NEWSLETTER_CUTOVER_REDIRECTS`` entries.

    Each entry maps a legacy CMS slug to a newsletter app route and must
    carry an integer publication PK plus a target (landing/archive/year/
    decade, with a valid year or decade where required). Malformed entries
    are safe at request time -- they fall back to the legacy page -- but
    must still be flagged so an operator can fix the configuration instead
    of silently keeping the cutover inactive.
    """
    errors = []
    config = getattr(settings, "NEWSLETTER_CUTOVER_REDIRECTS", None)
    if config is None:
        return errors
    if not isinstance(config, dict):
        errors.append(
            Error(
                "NEWSLETTER_CUTOVER_REDIRECTS must be a JSON object mapping "
                "legacy CMS slugs to redirect entries (issue #1235).",
                id="newsletters.E004",
            )
        )
        return errors
    for slug, entry in config.items():
        problem = validate_cutover_entry(slug, entry)
        if problem:
            errors.append(
                Error(
                    f"Invalid newsletter cutover configuration: {problem}.",
                    id="newsletters.E004",
                )
            )
    return errors
