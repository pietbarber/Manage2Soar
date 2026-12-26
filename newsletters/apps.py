from django.apps import AppConfig


class NewslettersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "newsletters"

    def ready(self):
        # Importing the module registers the newsletter storage system checks.
        from . import checks  # noqa: F401
