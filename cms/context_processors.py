"""Context processor supplying the footer and Resources drawer to templates.

``footer_content`` is registered as a template context processor in
settings, so it runs for each template rendered with a request context
and its queries are paid on each of those renders. It adds
``footer_content`` (the ``HomePageContent`` row with slug ``footer`` for
authenticated users, ``public-footer`` otherwise), ``resources_nav_items``
and ``google_oauth_configured``.

The Resources list is built per request from ``Page`` rows with
``promote_to_navbar`` set, filtered through ``Page.can_user_access``, plus
utility links that depend on the user, and, for active members, the links
found in the member footer's HTML. Footer links are kept only when they
are relative or ``http``/``https`` URLs.

Errors are caught and logged, and the processor falls back to a list
holding just the Resources index link, so that a CMS or database problem
does not break page rendering.
"""

import logging
from html.parser import HTMLParser
from urllib.parse import urlparse

from django.conf import settings
from django.urls import reverse

from cms.constants import MAX_CMS_DEPTH
from cms.models import HomePageContent, Page
from members.utils import is_active_member, is_kiosk_session
from members.utils.permissions import SAFETY_REPORT_PERMISSION
from siteconfig.templatetags.siteconfig_tags import webcam_enabled

logger = logging.getLogger(__name__)


class _AnchorExtractor(HTMLParser):
    """Extract simple anchor tags from HTML content."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._current_href = None
        self._text_parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        attrs_map = dict(attrs)
        self._current_href = attrs_map.get("href")
        self._text_parts = []

    def handle_data(self, data):
        if self._current_href is not None:
            self._text_parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() != "a" or self._current_href is None:
            return
        title = "".join(self._text_parts).strip()
        if self._current_href and title:
            self.links.append((title, self._current_href))
        self._current_href = None
        self._text_parts = []


def _extract_footer_links(footer):
    """Extract title/url tuples from CMS footer rich text."""
    if not footer or not footer.content:
        return []
    parser = _AnchorExtractor()
    parser.feed(footer.content)
    parser.close()
    return parser.links


def _is_safe_nav_url(url):
    """Allow relative URLs and absolute http(s) URLs only."""
    if not url:
        return False
    normalized_url = url.strip()
    if not normalized_url:
        return False

    parsed = urlparse(normalized_url)
    scheme = parsed.scheme.lower()
    if not scheme:
        # Reject protocol-relative URLs (e.g. //example.com).
        return not parsed.netloc
    return scheme in {"http", "https"}


def _dedupe_resource_items(items):
    """Remove duplicate entries by URL while preserving first occurrence order."""
    seen_urls = set()
    deduped = []
    for item in items:
        url = item.get("url")
        if url is None:
            if item.get("is_divider"):
                deduped.append(item)
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        deduped.append(item)
    return deduped


def _build_resources_nav_items(request, footer=None):
    """Build ordered Resources drawer links for the current user."""
    items = [
        {
            "title": "Document Root",
            "url": reverse("cms:resources"),
            "rank": 0,
        }
    ]

    access_request = request if hasattr(request, "session") else None
    is_kiosk = bool(access_request and is_kiosk_session(access_request))

    parent_select_related = ["parent"]
    parent_path = "parent"
    for _ in range(1, MAX_CMS_DEPTH):
        parent_path = f"{parent_path}__parent"
        parent_select_related.append(parent_path)

    promoted_pages = Page.objects.filter(
        promote_to_navbar=True,
        navbar_rank__isnull=False,
    ).defer("content")
    promoted_pages = promoted_pages.select_related(*parent_select_related)
    if request.user.is_authenticated or is_kiosk:
        promoted_pages = promoted_pages.prefetch_related(
            "role_permissions",
            "member_permissions",
        )
    else:
        promoted_pages = promoted_pages.filter(is_public=True)

    promoted_pages = promoted_pages.order_by("navbar_rank", "id")
    has_promoted_pages = False
    for page in promoted_pages:
        if page.can_user_access(request.user, access_request):
            has_promoted_pages = True
            items.append(
                {
                    "title": page.effective_navbar_title(),
                    "url": page.get_absolute_url(),
                    "rank": page.navbar_rank,
                    "is_promoted": True,
                }
            )

    has_member_utility_links = request.user.is_authenticated and is_active_member(
        request.user
    )
    has_safety_utility_links = request.user.is_authenticated and (
        request.user.is_superuser or request.user.has_perm(SAFETY_REPORT_PERMISSION)
    )

    # Separator between promoted pages and utility links.
    # Only add if there is at least one promoted page and at least one utility link.
    if has_promoted_pages and (has_member_utility_links or has_safety_utility_links):
        items.append({"title": "", "url": None, "rank": 800, "is_divider": True})

    if has_member_utility_links:
        # Relocated utility links (issue #746 IA update).
        items.append(
            {
                "title": "Report Website Issue",
                "url": reverse("cms:feedback"),
                "rank": 910,
            }
        )
        items.append(
            {
                "title": "Safety Suggestion Box",
                "url": reverse("members:safety_report_submit"),
                "rank": 920,
            }
        )

        # Promote member footer links (Weather/WeGlide/etc.) into Resources drawer.
        for idx, (title, url) in enumerate(_extract_footer_links(footer), start=0):
            normalized_url = url.strip() if url is not None else None
            if not normalized_url or not _is_safe_nav_url(normalized_url):
                continue
            items.append(
                {
                    "title": title,
                    "url": normalized_url,
                    "rank": 950 + idx,
                }
            )

    if has_safety_utility_links:
        items.append(
            {
                "title": "Safety Dashboard",
                "url": reverse("members:safety_officer_dashboard"),
                "rank": 925,
            }
        )
        items.append(
            {
                "title": "Suggestion Box Reports",
                "url": reverse("members:safety_report_list"),
                "rank": 930,
            }
        )

    if request.user.is_authenticated and is_active_member(request.user):
        if webcam_enabled():
            items.append(
                {
                    "title": "Webcam",
                    "url": reverse("siteconfig:webcam"),
                    "rank": 940,
                }
            )

    items = _dedupe_resource_items(items)
    return sorted(items, key=lambda item: (item["rank"], item["title"].lower()))


def _minimal_resources_nav_items():
    """Return a DB-free minimal Resources list used by fail-safe paths."""
    return [
        {
            "title": "Document Root",
            "url": reverse("cms:resources"),
            "rank": 0,
        }
    ]


def _safe_resources_nav_items(request, footer=None):
    """Build resources items with a safe fallback when DB/CMS access fails."""
    try:
        return _build_resources_nav_items(request, footer)
    except Exception:
        logger.exception("Failed to build resources navigation items; using fallback")
        return _minimal_resources_nav_items()


def footer_content(request):
    """
    Context processor to add footer content to all templates.

    Authenticated users get the member footer (slug ``footer``); its links are
    promoted into the Resources drawer.  Anonymous users get the public footer
    (slug ``public-footer``); its links deliberately do NOT feed the Resources
    drawer (that is a member-only concept).
    """
    google_oauth_configured = bool(
        getattr(settings, "SOCIAL_AUTH_GOOGLE_OAUTH2_KEY", None)
    )

    if request.user.is_authenticated:
        try:
            footer = HomePageContent.objects.filter(
                slug="footer", audience="member"
            ).first()
            return {
                "footer_content": footer,
                "google_oauth_configured": google_oauth_configured,
                "resources_nav_items": _safe_resources_nav_items(request, footer),
            }
        except Exception:
            # If CMS is not available or an unexpected error occurs, fail gracefully.
            logger.exception("Failed to load footer content; using minimal resources")
            return {
                "footer_content": None,
                "google_oauth_configured": google_oauth_configured,
                "resources_nav_items": _minimal_resources_nav_items(),
            }
    else:
        try:
            footer = HomePageContent.objects.filter(
                slug="public-footer", audience="public"
            ).first()
            return {
                "footer_content": footer,
                "google_oauth_configured": google_oauth_configured,
                "resources_nav_items": _safe_resources_nav_items(request),
            }
        except Exception:
            # If CMS is not available or an unexpected error occurs, fail gracefully.
            logger.exception("Failed to load footer content; using minimal resources")
            return {
                "footer_content": None,
                "google_oauth_configured": google_oauth_configured,
                "resources_nav_items": _minimal_resources_nav_items(),
            }
