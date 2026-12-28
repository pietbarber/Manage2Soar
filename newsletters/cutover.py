"""Cutover redirects from legacy CMS pages to the newsletters app.

After the legacy archive import is validated (PR 4), an operator activates
the cutover by setting ``NEWSLETTER_CUTOVER_REDIRECTS`` (a JSON object) in
the environment. The ``cms_page`` view consults :func:`resolve_cutover_redirect`
before serving anything: a configured legacy slug gets a temporary 302 to
the newsletter app route, carrying the same ``Cache-Control: private,
no-store`` policy the app's own views use.

Design constraints (settled policy, issue #1235):

- No club-specifics in app code: legacy slug names, publication ids and
  targets come only from configuration, so other tenants configure their
  own mappings and nothing is hardcoded here.
- Temporary and reversible: removing the environment variable, deleting the
  entry, or disabling the publication restores legacy serving with no code
  change. The legacy CMS pages are never modified -- they are the rollback
  path.
- Never an authorization bypass: the redirect fires only for a requester
  who passes the legacy page's own access rules (page plus its full
  ancestor chain), so a reader the legacy archive keeps out never follows
  the cutover into a possibly broader destination. The redirect target is
  an app route that re-checks page access and the enabled flag on every
  request, and the Location is always an app route, never a storage URL.
- Fail-safe resolution: a malformed entry, a missing publication, or a
  disabled publication all fall through to the legacy CMS page (each with
  a log message; the disabled case logs at info because it is the
  documented rollback path) rather than redirecting to an error or a 404.
  The same shape validation backs system check ``newsletters.E004``.
"""

import logging

from django.conf import settings
from django.http import HttpResponseRedirect
from django.urls import reverse

from cms.models import Page
from newsletters.models import NewsletterPublication
from newsletters.views import MAX_YEAR, MIN_YEAR

logger = logging.getLogger(__name__)

# Valid redirect targets: target name -> (route name, extra entry keys whose
# values are appended as URL args after the publication pk). The reader views
# re-validate year/decade ranges, but bad values here would redirect to a
# 404, so they are rejected at resolution time instead (fail-safe fallthrough).
CUTOVER_TARGETS = {
    "landing": ("newsletters:publication_landing", ()),
    "archive": ("newsletters:archive_index", ()),
    "year": ("newsletters:archive_year", ("year",)),
    "decade": ("newsletters:archive_decade", ("decade",)),
}


def validate_cutover_entry(slug, entry):
    """Return a human-readable error for a malformed entry, or None.

    Shared by the runtime resolver and the ``newsletters.E004`` system
    check so both judge a configuration entry identically.
    """
    if not isinstance(entry, dict):
        return f"entry for {slug!r} must be a JSON object"
    publication = entry.get("publication")
    if (
        not isinstance(publication, int)
        or isinstance(publication, bool)
        or publication <= 0
    ):
        return (
            f"entry for {slug!r}: 'publication' must be a positive integer "
            "(the NewsletterPublication primary key)"
        )
    target = entry.get("target")
    # isinstance first: json.loads can produce unhashable values (lists,
    # objects), and the membership test would raise TypeError on them
    # instead of reporting a malformed entry (PR review, issue #1235).
    if not isinstance(target, str) or target not in CUTOVER_TARGETS:
        return (
            f"entry for {slug!r}: 'target' must be one of "
            f"{', '.join(sorted(CUTOVER_TARGETS))}"
        )
    for key in CUTOVER_TARGETS[target][1]:
        value = entry.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return (
                f"entry for {slug!r}: '{key}' must be an integer for target {target!r}"
            )
        if key == "year" and not MIN_YEAR <= value <= MAX_YEAR:
            return (
                f"entry for {slug!r}: 'year' {value} is outside {MIN_YEAR}-{MAX_YEAR}"
            )
        if key == "decade" and (value % 10 != 0 or not MIN_YEAR <= value <= MAX_YEAR):
            return (
                f"entry for {slug!r}: 'decade' {value} is not a multiple of ten "
                f"within {MIN_YEAR}-{MAX_YEAR}"
            )
    return None


def resolve_legacy_chain(path):
    """Return the legacy pages of a slash-separated slug path, or None.

    Walks ``path`` segment by segment (root down) and returns the list of
    :class:`~cms.models.Page` objects the path traverses, in order.
    Returns None as soon as a segment matches no page under the current
    parent, so callers can distinguish "the whole chain exists" from
    "provenance is unresolvable". An empty path resolves to an empty
    list (every chain trivially satisfied) -- callers that must reject a
    missing path check the input first. Shared by the cutover redirect's
    privacy gate and the legacy import's audience guard so both judge the
    same chain identically.
    """
    parent = None
    chain = []
    for slug in [s for s in path.split("/") if s]:
        page = Page.objects.filter(slug=slug, parent=parent).first()
        if page is None:
            return None
        chain.append(page)
        parent = page
    return chain


def _legacy_chain_allows(path, user, request):
    """True when ``user`` passes the legacy page's own access rules.

    Mirrors ``cms.views.cms_page``: requires access to every page and
    ancestor of the slash-separated slug chain, so a public legacy page
    hidden under a restricted parent stays restricted. A missing page
    returns False -- the view then serves its normal 404 and the cutover
    never redirects a slug that has no legacy page to preserve.
    """
    chain = resolve_legacy_chain(path)
    if chain is None:
        return False
    return all(page.can_user_access(user, request) for page in chain)


def resolve_cutover_redirect(path, request):
    """Return a 302 response when ``path`` is a configured legacy slug.

    Called by ``cms.views.cms_page`` with the slash-separated slug before
    any legacy page lookup. Returns None -- meaning "serve the legacy CMS
    page" -- when the slug is unmapped, the entry is malformed, the
    publication does not exist, the publication is disabled (the
    documented rollback path), or the requester fails the legacy page's
    own access rules (privacy gate: the cutover must not move a reader
    past a restriction the legacy archive enforces, and the legacy view
    then applies that restriction itself). A returned redirect carries
    ``Cache-Control: private, no-store`` like every other newsletter
    response, and its Location is always an app route, so no storage URL
    can ever leak through a redirect.
    """
    config = getattr(settings, "NEWSLETTER_CUTOVER_REDIRECTS", None)
    if not isinstance(config, dict):
        # A present-but-non-object value is a malformed deployment (the
        # settings parse only guards JSON syntax): flag it so operators can
        # see why every redirect is inactive. An unset setting is the normal
        # pre-cutover state and stays silent.
        if config is not None:
            logger.warning(
                "Newsletter cutover configuration is present but not a JSON "
                "object; all cutover redirects are inactive."
            )
        return None
    if path not in config:
        return None
    entry = config[path]

    error = validate_cutover_entry(path, entry)
    if error:
        # Fail-safe: a misconfigured entry must not 500 or misroute; the
        # legacy page keeps serving and E004 flags the config at deploy.
        logger.warning("Newsletter cutover ignored: %s", error)
        return None

    publication = NewsletterPublication.objects.filter(pk=entry["publication"]).first()
    if publication is None:
        logger.warning(
            "Newsletter cutover for legacy slug %r ignored: publication %s "
            "does not exist; serving the legacy CMS page.",
            path,
            entry["publication"],
        )
        return None
    if not publication.enabled:
        # Policy: the cutover layer is off when the publication is disabled,
        # mirroring the reader views' unavailable state.
        logger.info(
            "Newsletter cutover for legacy slug %r inactive: publication %s "
            "is disabled; serving the legacy CMS page.",
            path,
            publication.pk,
        )
        return None

    if not _legacy_chain_allows(path, request.user, request):
        # Privacy gate (PR review, issue #1235): the redirect may not carry
        # a reader past the legacy page's own access rules into a
        # destination they could not have reached from the legacy archive.
        # Fall through; the legacy view applies the restriction (login
        # redirect) exactly as before the cutover.
        logger.info(
            "Newsletter cutover for legacy slug %r not applied: the "
            "requester does not pass the legacy page's access rules; "
            "serving the legacy CMS page.",
            path,
        )
        return None

    route_name, extra_keys = CUTOVER_TARGETS[entry["target"]]
    args = [publication.pk] + [entry[key] for key in extra_keys]
    response = HttpResponseRedirect(reverse(route_name, args=args))
    response["Cache-Control"] = "private, no-store"
    return response
