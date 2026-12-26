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
