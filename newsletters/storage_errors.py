"""Storage-failure exception families for the newsletter image path.

The production ``newsletters`` storage alias is Google Cloud Storage
(django-storages), whose API failures — Forbidden, ServiceUnavailable,
NotFound, transport errors — surface as ``google.api_core`` exceptions,
NOT as ``OSError``. Views that promise "storage failures are logged
404s / JSON errors" (``newsletters.views.publication_media``,
``newsletters.manage_views.upload_editorial_image``) must catch both
families or a GCS outage escapes as an unhandled HTML 500.

The google import is guarded so local-filesystem deployments (and test
runs without the GCS libraries) keep working; when the package is
absent the tuple degrades to plain ``OSError``. Only API-call failures
are listed — unrelated programming errors (TypeError, AttributeError)
must keep surfacing.
"""

try:
    from google.api_core.exceptions import GoogleAPICallError

    # OSError covers the filesystem/local-storage failures; GoogleAPICallError
    # is the base class of every Google API HTTP failure (Forbidden,
    # ServiceUnavailable, NotFound, ...).
    STORAGE_ERRORS = (OSError, GoogleAPICallError)
except ImportError:  # pragma: no cover - depends on the deployment's packages
    STORAGE_ERRORS = (OSError,)
