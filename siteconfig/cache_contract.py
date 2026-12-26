"""Cache keys for the cached copies of ``SiteConfiguration``.

``siteconfig.templatetags.siteconfig_tags`` and ``members.utils.roles``
both read and fill the deferred entry, so they have to agree on the key and
on which fields are deferred. ``clear_site_configuration_caches`` drops
every cached copy; ``SiteConfiguration.save`` and ``delete`` call it, and so
does any code that changes the row with a queryset ``update``, which
bypasses ``save``.
"""

from django.core.cache import cache

SITECONFIG_DEFERRED_CACHE_KEY = "siteconfig_deferred"
SITECONFIG_DEFERRED_CACHE_TTL_SECONDS = 60

# Every cache entry derived from the SiteConfiguration row.
SITECONFIG_CACHE_KEYS = (
    "siteconfig_instance",
    SITECONFIG_DEFERRED_CACHE_KEY,
    "siteconfig_webcam_enabled",
    "duty_default_max_assignments_per_month",
)


def clear_site_configuration_caches():
    """Delete every cached copy of the site configuration."""
    cache.delete_many(list(SITECONFIG_CACHE_KEYS))
