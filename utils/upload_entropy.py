"""``upload_to`` callables that add a random token to uploaded file names.

Each function appends a short random token to the base name and keeps the
extension; all but ``upload_biography`` file the upload in a fixed
directory. Migrations reference these functions by dotted path, so a
function that a migration references cannot be renamed or removed without
also changing that migration.

``upload_biography`` differs from the rest: it files uploads under the
member's ID and strips any directory part from the incoming name.
"""

import os
import secrets


def upload_biography(instance, filename):
    name, ext = os.path.splitext(os.path.basename(filename))
    token = secrets.token_urlsafe(6)
    return f"biography/{instance.member_id}/{name}-{token}{ext}"


def upload_profile_photo(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"profile_photos/{name}-{token}{ext}"


def upload_profile_photo_medium(instance, filename):
    """Upload path for 200x200 square medium thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"profile_photos/medium/{name}-{token}{ext}"


def upload_profile_photo_small(instance, filename):
    """Upload path for 64x64 square small thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"profile_photos/small/{name}-{token}{ext}"


def upload_badge_image(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"badge_images/{name}-{token}{ext}"


def upload_written_test_media(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"written_test_media/{name}-{token}{ext}"


def upload_quals_icon(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"quals/icons/{name}-{token}{ext}"


def upload_homepage_gallery(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"homepage/gallery/{name}-{token}{ext}"


def upload_towplane_photo(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"towplane_photos/{name}-{token}{ext}"


def upload_towplane_photo_medium(instance, filename):
    """Upload path for 150x150 square medium thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"towplane_photos/medium/{name}-{token}{ext}"


def upload_towplane_photo_small(instance, filename):
    """Upload path for 100x100 square small thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"towplane_photos/small/{name}-{token}{ext}"


def upload_glider_photo(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"glider_photos/{name}-{token}{ext}"


def upload_glider_photo_medium(instance, filename):
    """Upload path for 150x150 square medium thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"glider_photos/medium/{name}-{token}{ext}"


def upload_glider_photo_small(instance, filename):
    """Upload path for 100x100 square small thumbnail."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"glider_photos/small/{name}-{token}{ext}"


def upload_airfield_photo(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"airfield_photos/{name}-{token}{ext}"


def upload_site_logo(instance, filename):
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"site_logo/{name}-{token}{ext}"


def upload_cms_banner(instance, filename):
    """Upload path for CMS page banner images with parallax effect."""
    name, ext = os.path.splitext(filename)
    token = secrets.token_urlsafe(6)
    return f"cms/banners/{name}-{token}{ext}"


def upload_newsletter_pdf(instance, filename):
    """Upload path for newsletter issue PDFs (issue #1235).

    Newsletter PDFs are stored in a dedicated private storage alias; this
    path only determines the object name within it. Keying by publication pk
    (not the mutable anchor-page slug or issue metadata) keeps permanent
    per-issue URLs independent of the storage layout. The random token keeps
    object names unique under ``file_overwrite=False``.
    """
    name, ext = os.path.splitext(os.path.basename(filename))
    token = secrets.token_urlsafe(6)
    year = getattr(instance, "year", 0) or 0
    month = getattr(instance, "month", 0) or 0
    return (
        f"newsletters/issues/{instance.publication_id}/"
        f"{year:04d}-{month:02d}/{name}-{token}{ext}"
    )


def upload_newsletter_logo(instance, filename):
    """Upload path for newsletter publication logo images (issue #1374).

    Logos live in the public media storage (like the club logo and CMS
    banners): a masthead image is publication branding, not restricted
    content. The path is flat (no pk directory) because a *new* publication
    has no pk yet when Django evaluates upload_to; the random token keeps
    object names unique even where the storage would otherwise overwrite
    an existing file, and nothing in the path depends on mutable
    publication data (display name, slug).
    """
    name, ext = os.path.splitext(os.path.basename(filename))
    token = secrets.token_urlsafe(6)
    return f"newsletters/logos/{name}-{token}{ext}"
