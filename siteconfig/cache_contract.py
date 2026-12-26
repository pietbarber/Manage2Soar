"""Cache key and lifetime of the shared deferred ``SiteConfiguration`` copy.

``siteconfig.templatetags.siteconfig_tags`` and ``members.utils.roles``
both read and fill this cache entry, so they have to agree on the key and
on which fields are deferred. ``SiteConfiguration.save`` and ``delete``
clear the entry using the literal key string, not this constant; keep the
two in step if the key ever changes.
"""

SITECONFIG_DEFERRED_CACHE_KEY = "siteconfig_deferred"
SITECONFIG_DEFERRED_CACHE_TTL_SECONDS = 60
