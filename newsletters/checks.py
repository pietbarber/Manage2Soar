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
the legacy CMS page (fail-safe by design). Config keys are validated too:
a slug that can never match the legacy CMS catch-all route would keep its
redirect silently inactive, which the entry validator cannot see.
"""

import re

from django.conf import settings
from django.core.checks import Error, register

from newsletters.cutover import validate_cutover_entry

# Sentinel so the check can tell "setting not defined" from an explicit
# ``NEWSLETTER_CUTOVER_REDIRECTS = None`` (json.loads("null")): the latter
# is a malformed config that must be flagged, not treated as absent.
_SETTING_UNSET = object()

# Mirrors the legacy CMS catch-all route in cms/urls.py (its ``path`` group,
# the reserved-word lookahead, and the named routes declared before the
# catch-all that shadow slugs the lookahead does not exclude). A config key
# that cannot reach the catch-all view -- bad charset, empty segments,
# trailing slash, a reserved word bare (``contact``) or prefixed (``admin/``),
# or a key exactly matching a dedicated route -- can never reach the
# resolver, so the redirect would silently never fire; the check flags it
# instead (issue #1235). The shadow forms mirror the named routes exactly:
# ``document-pdf/<int>`` shadows only integer last segments (deeper or
# non-integer keys fall through to the catch-all), ``pdf-viewer/<path>``
# shadows any prefixed key but not the bare word, and
# ``external-pdf-proxy``/``external-pdf-sign`` are exact-path routes, so only
# the bare keys are shadowed. Keep in sync with cms/urls.py if that file
# changes; the parity tests in test_cutover.py pin this against real URL
# resolution in both directions.
CUTOVER_SLUG_RE = re.compile(
    r"(?!(?:admin|debug|api|static|media|favicon\.ico|robots\.txt"
    r"|feedback|contact|edit|create)(?:/|$))"
    # [0-9], not \d: Django's <int:> converter is ASCII-only, so
    # Unicode-digit keys are routable and must not be flagged.
    r"(?!(?:pdf-viewer/|document-pdf/[0-9]+$"
    r"|external-pdf-proxy$|external-pdf-sign$))"
    r"[-\w]+(?:/[-\w]+)*"
)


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
    """Validate ``NEWSLETTER_CUTOVER_REDIRECTS`` keys and entry shapes.

    Each entry maps a legacy CMS slug to a newsletter app route and must
    carry an integer publication PK plus a target (landing/archive/year/
    decade, with a valid year or decade where required). Keys must also be
    slugs the legacy CMS catch-all route can actually serve -- an
    unservable key is likewise silently inactive. Malformed entries and
    keys are safe at request time (they fall back to the legacy page) but
    must still be flagged so an operator can fix the configuration instead
    of silently keeping the cutover inactive.
    """
    errors = []
    config = getattr(settings, "NEWSLETTER_CUTOVER_REDIRECTS", _SETTING_UNSET)
    if config is _SETTING_UNSET:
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
        if not isinstance(slug, str) or not CUTOVER_SLUG_RE.fullmatch(slug):
            errors.append(
                Error(
                    f"Invalid newsletter cutover configuration: legacy slug "
                    f"{slug!r} can never match a CMS page URL (the legacy "
                    r"catch-all serves [-\w]+ segments only, without reserved "
                    "prefixes, or the slug is shadowed by a dedicated cms "
                    "route: document-pdf/<int>, pdf-viewer/<path>, "
                    "external-pdf-proxy, external-pdf-sign), so its redirect "
                    "would silently never fire.",
                    id="newsletters.E004",
                )
            )
        problem = validate_cutover_entry(slug, entry)
        if problem:
            errors.append(
                Error(
                    f"Invalid newsletter cutover configuration: {problem}.",
                    id="newsletters.E004",
                )
            )
    return errors
