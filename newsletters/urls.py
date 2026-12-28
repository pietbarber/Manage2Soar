"""URL configuration for the newsletters app (issue #1235, PR 2/5).

Issue URLs are keyed by primary key only (``issue/<pk>/``) and are the
permanent identifiers promised in the issue: they stay valid under every
metadata change, including a rename of the publication's anchor page.

Archive routes live under explicit ``year/`` and ``decade/`` segments
rather than bare ``archive/<int>/`` paths: a bare integer is ambiguous
(2020 is both a valid year and a valid decade), and guessing by value
would silently misroute requests. Publication landing and archive URLs
use the immutable publication PK, not the (renamable) anchor slug.
"""

from django.urls import path

from newsletters import views

app_name = "newsletters"

urlpatterns = [
    path(
        "issue/<int:issue_pk>/",
        views.issue_detail,
        name="issue_detail",
    ),
    path(
        "issue/<int:issue_pk>/pdf/",
        views.issue_pdf,
        name="issue_pdf",
    ),
    path(
        "<int:publication_pk>/",
        views.publication_landing,
        name="publication_landing",
    ),
    path(
        "<int:publication_pk>/archive/",
        views.archive_index,
        name="archive_index",
    ),
    path(
        "<int:publication_pk>/archive/year/<int:year>/",
        views.archive_year,
        name="archive_year",
    ),
    path(
        "<int:publication_pk>/archive/decade/<int:decade>/",
        views.archive_decade,
        name="archive_decade",
    ),
]
