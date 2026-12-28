"""Storage backends named by the ``STORAGES`` aliases in the settings modules.

``manage2soar.settings`` uses the Google Cloud Storage classes when
``GS_BUCKET_NAME`` is set: ``MediaRootGCS`` for the ``default`` alias,
``StaticRootGCS`` for ``staticfiles``, ``PrivateImportExportGCS`` for
``import_export`` and ``PrivateStatsDumpGCS`` for ``stats_dumps``. Without
a bucket, and in ``manage2soar.settings_single_host``, the ``stats_dumps``
alias is ``PrivateStatsDumpFileSystemStorage`` and the other aliases use
Django or third-party backends that are not defined here.

The media and static classes read their bucket and prefix from settings
when this module is imported, and build unsigned URLs. The two private GCS
classes use ``GS_IMPORT_EXPORT_BUCKET_NAME`` and raise
``ImproperlyConfigured`` when they are instantiated without it; the stats
class also requires that bucket to differ from ``GS_BUCKET_NAME``.

Neither stats dump backend hands out URLs: ``url`` raises
``NotImplementedError``. ``logsheet.stats_storage`` looks the
``stats_dumps`` alias up when a file is accessed, not at start-up, so a
configuration error here surfaces at that point.

Instantiating ``PrivateStatsDumpFileSystemStorage`` has side effects on
disk: it creates the root directory if needed and, on POSIX, removes
group and other permissions from it. Among other checks, it refuses a
root that is a symlink, that is owned by another user, or that is inside
or contains ``MEDIA_ROOT``, ``STATIC_ROOT`` or ``BASE_DIR``. The symlink
and overlap checks run before the ``mkdir`` call, and the ownership check
before the ``chmod``; keep that order.
"""

# manage2soar/storage_backends.py

import os
import stat
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles.storage import ManifestFilesMixin
from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage
from storages.backends.gcloud import GoogleCloudStorage


class MediaRootGCS(GoogleCloudStorage):
    # Use your single bucket; keep media under a "media/" prefix
    # Note: bucket_name can be None for local dev; this backend is only used when GCS is configured
    bucket_name = getattr(settings, "GS_BUCKET_NAME", None)
    location = getattr(settings, "GS_MEDIA_LOCATION", "media")
    file_overwrite = False
    default_acl = None  # Use None with uniform bucket-level access
    # Custom querystring auth to force unsigned URLs for public buckets
    querystring_auth = False  # Generate unsigned URLs instead of signed URLs
    object_parameters = {"cache_control": "public, max-age=3600"}


class StaticRootGCS(GoogleCloudStorage):
    # Note: bucket_name can be None for local dev; this backend is only used when GCS is configured
    bucket_name = getattr(settings, "GS_BUCKET_NAME", None)
    location = getattr(settings, "GS_STATIC_LOCATION", "static")
    default_acl = None  # Use None with uniform bucket-level access
    # Custom querystring auth to force unsigned URLs for public buckets
    querystring_auth = False  # Generate unsigned URLs instead of signed URLs
    file_overwrite = True
    # Skip ManifestFilesMixin to avoid post-processing issues on GCP
    # Issue #567: Add CORS headers to fix CORB blocking of CSS/JS files
    object_parameters = {
        "cache_control": "public, max-age=31536000, immutable",
        "content_disposition": "inline",  # Serve files inline, not as downloads
    }


class PrivateImportExportGCS(GoogleCloudStorage):
    location = "django-import-export"
    default_acl = None
    querystring_auth = True
    file_overwrite = False

    def __init__(self, *args, **kwargs):
        bucket_name = getattr(settings, "GS_IMPORT_EXPORT_BUCKET_NAME", None)
        if not bucket_name:
            raise ImproperlyConfigured(
                "GS_IMPORT_EXPORT_BUCKET_NAME must be set for private import/export storage."
            )
        super().__init__(*args, **kwargs)
        self.bucket_name = bucket_name


class PrivateStatsDumpGCS(GoogleCloudStorage):
    """Reuse the private bucket, outside the one-day import staging prefix."""

    def __init__(self, **kwargs):
        bucket = getattr(settings, "GS_IMPORT_EXPORT_BUCKET_NAME", None)
        if not bucket or bucket == getattr(settings, "GS_BUCKET_NAME", None):
            raise ImproperlyConfigured(
                "Stats exports require GS_IMPORT_EXPORT_BUCKET_NAME distinct from public media."
            )
        kwargs.update(
            bucket_name=bucket,
            location="stats-dumps",
            default_acl=None,
            querystring_auth=True,
            file_overwrite=False,
            object_parameters={"cache_control": "private, no-store, max-age=0"},
        )
        super().__init__(**kwargs)

    def url(self, name, parameters=None):
        raise NotImplementedError(
            "Stats exports require the authenticated download view."
        )


class PrivateStatsDumpFileSystemStorage(FileSystemStorage):
    def __init__(self, **kwargs):
        root = getattr(settings, "STATS_DUMP_ROOT", None)
        if not root:
            if not settings.DEBUG:
                raise ImproperlyConfigured(
                    "STATS_DUMP_ROOT is required outside development."
                )
            user_id = os.getuid() if hasattr(os, "getuid") else "dev"
            root = Path(tempfile.gettempdir()) / f"m2s-stats-dumps-{user_id}"

        # Validate the canonical path before creating it or tightening its
        # permissions. In particular, never chmod a served directory when a
        # misconfiguration points STATS_DUMP_ROOT at MEDIA_ROOT or STATIC_ROOT.
        configured_root = Path(root).expanduser().absolute()
        try:
            configured_root_stat = configured_root.lstat()
        except FileNotFoundError:
            configured_root_stat = None
        except OSError as exc:
            raise ImproperlyConfigured(
                "STATS_DUMP_ROOT must be accessible as a private directory."
            ) from exc
        if configured_root_stat and stat.S_ISLNK(configured_root_stat.st_mode):
            raise ImproperlyConfigured("STATS_DUMP_ROOT must be a real directory.")
        root = configured_root.resolve()
        # Reject both a served directory and its ancestor, including symlinks.
        for setting in ("MEDIA_ROOT", "STATIC_ROOT", "BASE_DIR"):
            served = getattr(settings, setting, None)
            if served:
                served = Path(served).resolve()
                if root.is_relative_to(served) or served.is_relative_to(root):
                    raise ImproperlyConfigured(
                        f"STATS_DUMP_ROOT must be separate from {setting}."
                    )

        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            root_stat = root.lstat()
        except OSError as exc:
            raise ImproperlyConfigured(
                "STATS_DUMP_ROOT must be creatable as a private directory."
            ) from exc
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise ImproperlyConfigured("STATS_DUMP_ROOT must be a real directory.")
        if hasattr(os, "getuid") and root_stat.st_uid != os.getuid():
            raise ImproperlyConfigured("STATS_DUMP_ROOT must be owned by this user.")
        if os.name == "posix" and stat.S_IMODE(root_stat.st_mode) & 0o077:
            root.chmod(0o700)
            root_stat = root.lstat()
            if stat.S_IMODE(root_stat.st_mode) & 0o077:
                raise ImproperlyConfigured(
                    "STATS_DUMP_ROOT must not be accessible by other users."
                )
        kwargs.update(
            location=root,
            base_url=None,
            file_permissions_mode=0o600,
            directory_permissions_mode=0o700,
        )
        super().__init__(**kwargs)

    def path(self, name):
        # FileSystemStorage follows symlinks while creating or opening paths.
        # Refuse any pre-existing symlink component, especially the tenant
        # directory, before allowing a storage operation to follow it.
        root = Path(self.location)
        safe_path = Path(super().path(name))
        try:
            root_stat = root.lstat()
        except OSError as exc:
            raise SuspiciousFileOperation("Stats storage root is unavailable.") from exc
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise SuspiciousFileOperation("Stats storage root is not a real directory.")
        if hasattr(os, "getuid") and root_stat.st_uid != os.getuid():
            raise SuspiciousFileOperation("Stats storage root ownership changed.")
        if os.name == "posix" and stat.S_IMODE(root_stat.st_mode) & 0o077:
            raise SuspiciousFileOperation(
                "Stats storage root is accessible by other users."
            )

        current = root
        for component in safe_path.relative_to(root).parts:
            current /= component
            try:
                component_stat = current.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(component_stat.st_mode):
                raise SuspiciousFileOperation(
                    "Stats storage paths may not contain symlinks."
                )
        return str(safe_path)

    def url(self, name):
        raise NotImplementedError(
            "Stats exports require the authenticated download view."
        )


class NewsletterPDFGCS(GoogleCloudStorage):
    """Genuinely private GCS storage for newsletter PDFs (issue #1235).

    Requires ``GS_NEWSLETTER_BUCKET_NAME`` distinct from the public media
    bucket: obfuscated filenames in the public bucket are NOT sufficient
    protection, so this backend fails closed (``ImproperlyConfigured``) on
    misconfiguration and ``url()`` never produces a direct storage URL.
    Objects are tenant-prefixed (``newsletters/<CLUB_PREFIX>/``) and must
    never inherit the import-export bucket's lifecycle/expiration rules —
    use a dedicated bucket.
    """

    def __init__(self, **kwargs):
        bucket = getattr(settings, "GS_NEWSLETTER_BUCKET_NAME", None)
        if not bucket:
            raise ImproperlyConfigured(
                "Newsletter PDFs require GS_NEWSLETTER_BUCKET_NAME to be set "
                "to a dedicated private bucket (issue #1235)."
            )
        if bucket == getattr(settings, "GS_BUCKET_NAME", None):
            raise ImproperlyConfigured(
                "GS_NEWSLETTER_BUCKET_NAME must be distinct from the public "
                "media bucket GS_BUCKET_NAME; newsletter PDFs may never live "
                "in public storage."
            )
        club_prefix = getattr(settings, "CLUB_PREFIX", "ssc")
        kwargs.update(
            bucket_name=bucket,
            location=f"newsletters/{club_prefix}",
            default_acl=None,
            querystring_auth=True,
            file_overwrite=False,
            object_parameters={"cache_control": "private, no-store, max-age=0"},
        )
        super().__init__(**kwargs)

    def url(self, name, parameters=None):
        raise NotImplementedError(
            "Newsletter PDFs must be served through the authenticated "
            "download view; direct storage URLs are never exposed."
        )


class NewsletterPrivateFileSystemStorage(FileSystemStorage):
    """Local/filesystem counterpart of ``NewsletterPDFGCS`` (issue #1235).

    Mirrors ``PrivateStatsDumpFileSystemStorage``: the root comes from
    ``NEWSLETTER_STORAGE_ROOT`` (required outside DEBUG), is validated to
    live outside every served directory (MEDIA_ROOT/STATIC_ROOT/BASE_DIR),
    is created 0700 with 0600 file permissions, symlink components are
    rejected on access, and ``url()`` raises so no direct URL can escape
    Django.
    """

    def __init__(self, **kwargs):
        root = getattr(settings, "NEWSLETTER_STORAGE_ROOT", None)
        if not root:
            if not settings.DEBUG:
                raise ImproperlyConfigured(
                    "NEWSLETTER_STORAGE_ROOT is required outside development."
                )
            user_id = os.getuid() if hasattr(os, "getuid") else "dev"
            root = Path(tempfile.gettempdir()) / f"m2s-newsletters-{user_id}"

        # Validate the canonical path before creating it or tightening its
        # permissions. In particular, never chmod a served directory when a
        # misconfiguration points NEWSLETTER_STORAGE_ROOT at MEDIA_ROOT.
        configured_root = Path(root).expanduser().absolute()
        try:
            configured_root_stat = configured_root.lstat()
        except FileNotFoundError:
            configured_root_stat = None
        except OSError as exc:
            raise ImproperlyConfigured(
                "NEWSLETTER_STORAGE_ROOT must be accessible as a private directory."
            ) from exc
        if configured_root_stat and stat.S_ISLNK(configured_root_stat.st_mode):
            raise ImproperlyConfigured(
                "NEWSLETTER_STORAGE_ROOT must be a real directory."
            )
        root = configured_root.resolve()
        # Reject both a served directory and its ancestor, including symlinks.
        for setting in ("MEDIA_ROOT", "STATIC_ROOT", "BASE_DIR"):
            served = getattr(settings, setting, None)
            if served:
                served = Path(served).resolve()
                if root.is_relative_to(served) or served.is_relative_to(root):
                    raise ImproperlyConfigured(
                        f"NEWSLETTER_STORAGE_ROOT must be separate from {setting}."
                    )

        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            root_stat = root.lstat()
        except OSError as exc:
            raise ImproperlyConfigured(
                "NEWSLETTER_STORAGE_ROOT must be creatable as a private directory."
            ) from exc
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise ImproperlyConfigured(
                "NEWSLETTER_STORAGE_ROOT must be a real directory."
            )
        if hasattr(os, "getuid") and root_stat.st_uid != os.getuid():
            raise ImproperlyConfigured(
                "NEWSLETTER_STORAGE_ROOT must be owned by this user."
            )
        if os.name == "posix" and stat.S_IMODE(root_stat.st_mode) & 0o077:
            root.chmod(0o700)
            root_stat = root.lstat()
            if stat.S_IMODE(root_stat.st_mode) & 0o077:
                raise ImproperlyConfigured(
                    "NEWSLETTER_STORAGE_ROOT must not be accessible by other users."
                )
        kwargs.update(
            location=root,
            base_url=None,
            file_permissions_mode=0o600,
            directory_permissions_mode=0o700,
        )
        super().__init__(**kwargs)

    def path(self, name):
        # FileSystemStorage follows symlinks while creating or opening paths.
        # Refuse any pre-existing symlink component, especially the tenant
        # directory, before allowing a storage operation to follow it.
        root = Path(self.location)
        safe_path = Path(super().path(name))
        try:
            root_stat = root.lstat()
        except OSError as exc:
            raise SuspiciousFileOperation(
                "Newsletter storage root is unavailable."
            ) from exc
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise SuspiciousFileOperation(
                "Newsletter storage root is not a real directory."
            )
        if hasattr(os, "getuid") and root_stat.st_uid != os.getuid():
            raise SuspiciousFileOperation("Newsletter storage root ownership changed.")
        if os.name == "posix" and stat.S_IMODE(root_stat.st_mode) & 0o077:
            raise SuspiciousFileOperation(
                "Newsletter storage root is accessible by other users."
            )

        current = root
        for component in safe_path.relative_to(root).parts:
            current /= component
            try:
                component_stat = current.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(component_stat.st_mode):
                raise SuspiciousFileOperation(
                    "Newsletter storage paths may not contain symlinks."
                )
        return str(safe_path)

    def url(self, name):
        raise NotImplementedError(
            "Newsletter PDFs must be served through the authenticated "
            "download view; direct storage URLs are never exposed."
        )
