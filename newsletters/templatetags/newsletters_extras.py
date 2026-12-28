"""Template helpers for the newsletter navigation entries (issue #1235).

The navbar shows a single "Newsletter" shortcut to the first enabled
publication's landing page, plus manage/configure entries in the user
bubble for people with editorial rights. Reader views re-check page
access on every request, so the links are safe to render for any
audience regardless of the anchor page's access rules -- visibility of
the *link* is not an access decision.
"""

from django import template
from django.urls import reverse

from members.authorization import has_webmaster_compatibility_access
from members.utils import is_active_member
from newsletters.authorization import can_configure_newsletters, can_manage_newsletters
from newsletters.models import NewsletterPublication

register = template.Library()


@register.simple_tag
def newsletter_landing_url():
    """Return the landing URL of the first enabled publication, or "".

    With multiple publications the lowest-pk enabled one wins; this is a
    navbar shortcut only, and every target route enforces its own access
    rules per request. An empty string (no enabled publication) makes the
    caller hide the entry entirely.
    """
    publication = (
        NewsletterPublication.objects.filter(enabled=True).order_by("pk").first()
    )
    if publication is None:
        return ""
    return reverse("newsletters:publication_landing", args=[publication.pk])


@register.simple_tag
def newsletter_manage_nav(user):
    """Return the user-bubble management links visible to ``user``.

    A dict with two keys: ``manage_url`` (the management hub, shown when
    the user can manage at least one publication) and ``configure_url``
    (the webmaster-only configuration list). Empty strings mean "hide
    this entry", so the template never shows a link the user cannot use.

    The user-level gates are evaluated once (this tag renders on every
    authenticated page); only members who are neither superuser nor
    webmaster pay the per-publication editor queries. Like the landing
    shortcut, this is a hint only: ``can_manage_newsletters`` remains the
    authoritative gate for every view, which re-checks access per request.
    """
    manage_url = ""
    configure_url = ""
    if user is not None and getattr(user, "is_authenticated", False):
        publications = NewsletterPublication.objects.select_related("page")
        # Mirrors the first two gates of can_manage_newsletters (whose
        # docstring notes superusers are exempt from the membership check)
        # so superusers/webmasters never reach the per-page queries; the
        # authoritative check still runs for everyone else.
        user_level = user.is_superuser or (
            is_active_member(user) and has_webmaster_compatibility_access(user)
        )
        if publications and (
            user_level
            or any(
                can_manage_newsletters(user, publication)
                for publication in publications
            )
        ):
            manage_url = reverse("newsletters:manage_hub")
        if can_configure_newsletters(user):
            configure_url = reverse("newsletters:configure_list")
    return {"manage_url": manage_url, "configure_url": configure_url}
