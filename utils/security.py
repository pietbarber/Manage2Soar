"""
Security utility functions for the Manage2Soar application.

This module provides helper functions for common security operations
like URL validation, input sanitization, and safe redirects.
"""

import bleach
from bleach.css_sanitizer import CSSSanitizer
from django.utils.http import url_has_allowed_host_and_scheme


def is_safe_redirect_url(url: str | None, request=None) -> bool:
    """
    Check if a URL is safe to redirect to.

    A safe URL is one that:
    1. Is a relative path (no scheme or host)
    2. Points to the same host as the request (if provided)

    Args:
        url: The URL to check
        request: Optional Django request object to get allowed hosts from

    Returns:
        True if the URL is safe to redirect to, False otherwise
    """
    if not url:
        return False

    # Get allowed hosts from request or use None (same host only)
    allowed_hosts = None
    if request and hasattr(request, "get_host"):
        try:
            allowed_hosts = {request.get_host()}
        except Exception:
            # Silently handle any errors getting host (request may be mocked or incomplete)
            pass

    return url_has_allowed_host_and_scheme(url, allowed_hosts=allowed_hosts)


def get_safe_redirect_url(url: str | None, default: str = "/", request=None) -> str:
    """
    Get a safe redirect URL, falling back to a default if the URL is unsafe.

    Args:
        url: The URL to check
        default: The default URL to use if the provided URL is unsafe
        request: Optional Django request object for host validation

    Returns:
        The original URL if safe, otherwise the default URL
    """
    if is_safe_redirect_url(url, request):
        return url  # type: ignore[return-value]
    return default


# ---------------------------------------------------------------------------
# Member-authored HTML sanitization (stored XSS protection)
# ---------------------------------------------------------------------------

# Tags permitted in member-authored rich text (TinyMCE closeout notes, etc.)
# when rendered read-only in the web UI.  Anything else -- <script>, <style>,
# <iframe>, <object>, <form>, <svg>, ... -- is stripped by bleach because it
# is not in this list.  Mirrors the email allowlist in
# logsheet/utils/finalization_email.py.
_MEMBER_HTML_ALLOWED_TAGS = [
    # Inline text formatting
    "a",
    "abbr",
    "acronym",
    "b",
    "blockquote",
    "br",
    "code",
    "em",
    "i",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
    "ul",
    # Headings
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    # Tables (TinyMCE frequently produces these)
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    # Images / layout
    "div",
    "hr",
    "img",
]

# Protocols allowed in href/src values; any other scheme (javascript:, data:,
# vbscript:, ...) causes the attribute to be dropped.  Scheme-less (relative)
# URLs are always kept, so /media/... image and link paths still work.
_MEMBER_HTML_ALLOWED_PROTOCOLS = ["http", "https", "mailto"]

# Inline style is permitted, but only these CSS properties survive the
# sanitizer (same list and rationale as the email sanitizer: the
# "background" shorthand is intentionally omitted -- it can carry external
# url() references).
_MEMBER_HTML_CSS_SANITIZER = CSSSanitizer(
    allowed_css_properties=[
        "background-color",
        "border",
        "border-collapse",
        "border-color",
        "border-radius",
        "border-spacing",
        "border-style",
        "border-width",
        "color",
        "display",
        "font-family",
        "font-size",
        "font-style",
        "font-weight",
        "height",
        "line-height",
        "margin",
        "margin-bottom",
        "margin-left",
        "margin-right",
        "margin-top",
        "max-width",
        "min-width",
        "padding",
        "padding-bottom",
        "padding-left",
        "padding-right",
        "padding-top",
        "text-align",
        "text-decoration",
        "vertical-align",
        "white-space",
        "width",
    ]
)


def _member_html_allowed_attribute(tag, name, value):
    """Bleach attribute filter for member-authored HTML rendered in the UI.

    ``style`` is allowed on every element but is additionally run through
    ``_MEMBER_HTML_CSS_SANITIZER`` (see ``sanitize_member_html``).  Event
    handler attributes (``onclick``, ``onerror``, ...) are rejected because
    they are not in these lists.
    """
    if name in ("style", "class", "title"):
        return True
    if tag == "a":
        return name in ("href", "rel", "target")
    if tag == "img":
        return name in ("src", "alt", "width", "height")
    if tag in ("td", "th"):
        return name in ("colspan", "rowspan", "align", "valign")
    if tag == "table":
        return name in ("border", "cellpadding", "cellspacing", "width", "align")
    return False


# ---------------------------------------------------------------------------
# Newsletter summary/intro HTML sanitization (issue #1235, extended #1374)
# ---------------------------------------------------------------------------

# Newsletter summaries and publication intro content are rich text:
# paragraphs, headings, inline emphasis, lists, links, and images (issue
# #1374 added headings and images so editors can include photographs,
# article lists, or cover screenshots). Tables and layout markup are still
# stripped: this is deliberately stricter than ``sanitize_member_html``
# because newsletter copy does not need arbitrary layout.
#
# Image access control is split in two (issue #1374 PR review):
#
# - Uploaded images respect publication access. Newsletter editors upload
#   through a gated, publication-scoped endpoint
#   (``newsletters:manage_image_upload``) into the private newsletters
#   storage alias, and delivery runs through ``publication_media``, which
#   re-checks page access on every request. The generic
#   ``members:tinymce_image_upload`` endpoint (public media storage, no
#   editorial-authorization check) is not used by newsletter editors.
#   Publication logos remain public media by decision: a masthead image is
#   branding, not restricted content.
# - Third-party image requests are disclosed separately. External
#   ``http(s)`` sources are still accepted by the sanitizer: a reader's
#   browser fetches the third-party URL directly, so the image host can
#   learn the reader's IP and roughly when they read the issue. That is a
#   property of embedding external URLs, independent of where uploaded
#   images live; editors are pointed at it in the editor guide.
_SUMMARY_HTML_ALLOWED_TAGS = [
    "a",
    "b",
    "br",
    "em",
    "figcaption",
    "figure",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "i",
    "img",
    "li",
    "ol",
    "p",
    "strong",
    "ul",
]

_SUMMARY_HTML_ALLOWED_PROTOCOLS = ["http", "https", "mailto"]


def _summary_html_allowed_attribute(tag, name, value):
    """Bleach attribute filter for newsletter summary/intro HTML.

    Link targets and image sources/dimensions are allowed; no
    ``style``/``class`` attributes and no event handlers, so no CSS
    sanitizer is needed here. Non-``http(s)``/``mailto`` URL schemes
    (``javascript:``, ``data:``) are dropped by the protocol allowlist.
    """
    if tag == "a":
        return name in ("href", "rel", "target")
    if tag == "img":
        return name in ("src", "alt", "width", "height", "title")
    return False


def sanitize_summary_html(html) -> str:
    """
    Sanitize rich text (newsletter issue summaries and publication intro
    content) for safe rendering in the web UI.

    The result is safe to mark as ``|safe`` in a template: only the tags and
    attributes in the summary allowlists above survive. Scripts, iframes,
    tables, style/class attributes, event handlers, and
    ``javascript:``/``data:`` URLs are stripped, while the plain text is
    preserved (``strip=True``). Headings, lists, links, and images
    (relative or absolute ``http(s)`` sources) survive; see the section
    comment for how image access control and third-party requests differ.

    Newsletter models sanitize on save; views should still render the stored
    value as-is (the stored copy is the single authoritative sanitized text).

    Args:
        html: Editor-authored HTML, possibly ``None`` or empty

    Returns:
        Sanitized HTML string; ``""`` for ``None``/empty input
    """
    if not html:
        return ""
    return bleach.clean(
        html,
        tags=_SUMMARY_HTML_ALLOWED_TAGS,
        attributes=_summary_html_allowed_attribute,
        protocols=_SUMMARY_HTML_ALLOWED_PROTOCOLS,
        strip=True,
    )


def sanitize_member_html(html) -> str:
    """
    Sanitize member-authored HTML (e.g. TinyMCE closeout notes) for safe
    rendering in the web UI.

    The result is safe to mark as ``|safe`` in a template: only the benign
    tags/attributes from the allowlists above survive.  Scripts, iframes,
    objects, forms, event handlers, ``javascript:``/``data:`` URLs, and
    disallowed inline CSS are stripped, while the human-readable text of the
    note is preserved (``strip=True``).

    Sanitizing at render time (rather than only on save) also covers notes
    that were stored before the sanitizer existed.

    Args:
        html: Member-authored HTML, possibly ``None`` or empty

    Returns:
        Sanitized HTML string; ``""`` for ``None``/empty input
    """
    if not html:
        return ""
    return bleach.clean(
        html,
        tags=_MEMBER_HTML_ALLOWED_TAGS,
        attributes=_member_html_allowed_attribute,
        css_sanitizer=_MEMBER_HTML_CSS_SANITIZER,
        protocols=_MEMBER_HTML_ALLOWED_PROTOCOLS,
        strip=True,
    )
