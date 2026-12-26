"""Template helpers for the newsletter navigation entry (issue #1235, PR 5).

The navbar shows a single "Newsletter" shortcut to the first enabled
publication's landing page. Reader views re-check page access on every
request, so the link is safe to render for any audience the anchor page
allows -- visibility of the *link* is not an access decision.
"""

from django import template
from django.urls import reverse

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
