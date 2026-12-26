"""App configuration for ``siteconfig``.

``ready`` imports ``siteconfig.checks`` and ``siteconfig.signals`` so that
the system checks and signal receivers they define are registered. The
receivers defined in ``siteconfig.models`` are connected when that module
is imported instead.
"""

from django.apps import AppConfig


class SiteconfigConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "siteconfig"

    def ready(self):
        # Register deployment checks (Turnstile encryption key format, issue
        # #1099) and signal handlers (e.g. MembershipStatus delete cleanup,
        # which must also cover queryset-level deletes that bypass delete()).
        # Importing these modules registers the checks/signals via decorators.
        from . import checks  # noqa: F401
        from . import signals  # noqa: F401
