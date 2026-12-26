"""URL configuration for the newsletters app (issue #1235, PRs 2-3).

Issue URLs are keyed by primary key only (``issue/<pk>/``) and are the
permanent identifiers promised in the issue: they stay valid under every
metadata change, including a rename of the publication's anchor page.

Archive routes live under explicit ``year/`` and ``decade/`` segments
rather than bare ``archive/<int>/`` paths: a bare integer is ambiguous
(2020 is both a valid year and a valid decade), and guessing by value
would silently misroute requests. Publication landing and archive URLs
use the immutable publication PK, not the (renamable) anchor slug.

Management routes live under ``manage/``. The literal segments
(``manage/``, ``configure/``, ``issue/``) cannot collide with the int-keyed
reader routes above: Django's ``<int:...>`` converters only match digits.
"""

from django.urls import path

from newsletters import manage_views, views

app_name = "newsletters"

urlpatterns = [
    # Management (editorial workflow + webmaster configuration).
    path(
        "manage/",
        manage_views.manage_hub,
        name="manage_hub",
    ),
    path(
        "manage/configure/",
        manage_views.configure_list,
        name="configure_list",
    ),
    path(
        "manage/configure/new/",
        manage_views.configure_create,
        name="configure_create",
    ),
    path(
        "manage/configure/<int:publication_pk>/",
        manage_views.configure_edit,
        name="configure_edit",
    ),
    path(
        "manage/<int:publication_pk>/",
        manage_views.manage_issue_list,
        name="manage_issue_list",
    ),
    path(
        "manage/<int:publication_pk>/issue/add/",
        manage_views.issue_add,
        name="issue_add",
    ),
    path(
        "manage/issue/<int:issue_pk>/edit/",
        manage_views.issue_edit,
        name="issue_edit",
    ),
    path(
        "manage/issue/<int:issue_pk>/publish/",
        manage_views.issue_publish,
        name="issue_publish",
    ),
    path(
        "manage/issue/<int:issue_pk>/unpublish/",
        manage_views.issue_unpublish,
        name="issue_unpublish",
    ),
    path(
        "manage/issue/<int:issue_pk>/move/",
        manage_views.issue_move,
        name="issue_move",
    ),
    # Reader views.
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
