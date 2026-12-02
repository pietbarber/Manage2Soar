"""
Data migration: seed the four canonical "CMS Page Content" rows on first go-live.

Issue #1172 asks that a site (i.e. a tenant, one deployment with a fresh
database) come online with a handful of ``HomePageContent`` records already in
place, so an administrator does not have to read the documentation to make the
front page and footers render:

  - ``home``          (public)  - the anonymous front page
  - ``member-home``   (member)  - the logged-in member front page
  - ``footer``        (member)  - the member footer
  - ``public-footer`` (public)  - the public footer (linked into the public
                                  front page, mirroring the member footer)

Why a data migration and not a signal/command
---------------------------------------------
On a fresh tenant, ``manage.py migrate`` runs *before* anyone creates the
``SiteConfiguration`` (which is only creatable through the Django admin).  A
``post_save`` signal would therefore never fire in time, and a management
command would be the exact manual step this issue wants to remove.  Seeding in
a migration is the same pattern the codebase already uses for bootstrapping
data (members/0021, duty_roster/0016, members/0034, billing/0012).

``HomePageContent`` has no foreign key to ``SiteConfiguration``, so no
site-existence guard is needed here.

Idempotency
-----------
Rows are created with ``get_or_create`` keyed on the globally-unique ``slug``.
Running the migration again (or against a site that already has its own
``home`` / ``footer`` content, e.g. Skyline's real data) is a no-op: existing
rows are returned untouched and never overwritten.

Reverse
-------
``migrations.RunPython.noop``.  We cannot safely tell which rows were seeded by
this migration versus which were written by an administrator, so rolling back
would be potentially destructive; the forward migration is idempotent anyway.

Notes
-----
* ``updated_at`` is ``auto_now`` and is populated by the DB on insert; it is
  intentionally not set here.
* Seeded content has no ``<iframe>`` elements, so the model's YouTube-embed
  ``save()`` hook (which does not run on historical models inside a data
  migration) is irrelevant here.
* The seeded footers deliberately contain no ``<a>`` links: any link in the
  member footer is promoted into the Resources drawer by
  ``cms.context_processors._extract_footer_links``.
"""

from django.db import migrations

# (slug, title, audience, content)
DEFAULT_HOME_PAGE_CONTENT = [
    (
        "home",
        "Home",
        "public",
        "<p>Welcome to our soaring club! We fly gliders and sailplanes. Visit us at "
        "the airfield on a fly day, or get in touch to book a ride-along. Replace this "
        "placeholder with your club's welcome.</p>",
    ),
    (
        "member-home",
        "Member Home",
        "member",
        "<p>Welcome back, member! This is your club homepage. Replace this placeholder "
        "with club news, upcoming fly days, and announcements.</p>",
    ),
    (
        "footer",
        "Member Footer",
        "member",
        "<p>Placeholder member footer. Replace with club contact details or useful "
        "links — links added here also appear in the Resources menu.</p>",
    ),
    (
        "public-footer",
        "Public Footer",
        "public",
        "<p>Placeholder footer for visitors. Replace with your club's contact details "
        "and visiting information.</p>",
    ),
]


def seed_home_page_content(apps, schema_editor):
    """Create the four default HomePageContent rows if they do not already exist."""
    db_alias = schema_editor.connection.alias
    HomePageContent = apps.get_model("cms", "HomePageContent")
    for slug, title, audience, content in DEFAULT_HOME_PAGE_CONTENT:
        HomePageContent.objects.using(db_alias).get_or_create(
            slug=slug,
            defaults={"title": title, "audience": audience, "content": content},
        )


class Migration(migrations.Migration):

    dependencies = [
        ("cms", "0021_externalpdfcache"),
    ]

    operations = [
        # noop reverse: we cannot safely identify which rows pre-existed, so
        # rolling back would be potentially destructive.
        migrations.RunPython(seed_home_page_content, migrations.RunPython.noop),
    ]
