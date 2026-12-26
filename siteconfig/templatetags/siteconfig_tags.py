"""Template tags that expose the site configuration to templates.

Both tags cache their result for 60 seconds, and ``SiteConfiguration.save``
and ``delete`` clear both cache entries. ``get_siteconfig`` caches a model
instance loaded with ``webcam_snapshot_url`` and
``turnstile_secret_encrypted`` deferred, under the key defined in
``siteconfig.cache_contract``; ``members.utils.roles`` shares that cache
entry. Reading either deferred field on the returned object triggers a
query for it, so templates should use ``webcam_enabled`` to test whether a
webcam is configured. A change made with ``QuerySet.update`` does not
clear the cache entries.
"""

from django import template
from django.core.cache import cache

from siteconfig.cache_contract import (
    SITECONFIG_DEFERRED_CACHE_KEY,
    SITECONFIG_DEFERRED_CACHE_TTL_SECONDS,
)
from siteconfig.models import SiteConfiguration

register = template.Library()

_MISS = object()


@register.simple_tag
def get_siteconfig():
    """Return the SiteConfiguration instance, cached for 60 s.

    Uses its own ``siteconfig_deferred`` cache key.  ``webcam_snapshot_url``
    and ``turnstile_secret_encrypted`` are deferred so camera credentials and
    the encrypted Turnstile credential are not serialised into the cache
    backend when the object is first cached.  A deferred field can still be
    lazy-loaded by later attribute access; callers must use presence-only or
    explicit scalar helpers for credentials rather than reading the field.
    Use the ``webcam_enabled`` tag for the simple boolean nav-visibility check
    to avoid a webcam URL query.
    """
    cfg = cache.get(SITECONFIG_DEFERRED_CACHE_KEY, _MISS)
    if cfg is _MISS:
        cfg = SiteConfiguration.objects.defer(
            "webcam_snapshot_url", "turnstile_secret_encrypted"
        ).first()
        cache.set(
            SITECONFIG_DEFERRED_CACHE_KEY,
            cfg,
            timeout=SITECONFIG_DEFERRED_CACHE_TTL_SECONDS,
        )
    return cfg


@register.simple_tag
def webcam_enabled():
    """Return True when a webcam snapshot URL is configured (cached boolean, 60 s).

    Stored under a separate ``siteconfig_webcam_enabled`` cache key so the
    credential-bearing URL is never written to the cache backend.  Use this
    tag in nav conditions rather than accessing
    ``siteconfig.webcam_snapshot_url`` directly.
    """
    result = cache.get("siteconfig_webcam_enabled", _MISS)
    if result is _MISS:
        url = SiteConfiguration.objects.values_list(
            "webcam_snapshot_url", flat=True
        ).first()
        result = bool(url)
        cache.set("siteconfig_webcam_enabled", result, timeout=60)
    return result
