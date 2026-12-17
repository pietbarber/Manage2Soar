from django.apps import AppConfig


class SiteconfigConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "siteconfig"

    def ready(self):
        # Import signal handlers (e.g. MembershipStatus delete cleanup, which
        # must also cover queryset-level deletes that bypass delete()).
        from . import signals  # noqa: F401
