"""
Tests for cms/migrations/0022_seed_homepage_content.py.

pytest-django applies the full migration suite to the test database, so a plain
``@pytest.mark.django_db`` test sees exactly the end state a fresh tenant gets
after ``manage.py migrate`` (issue #1172).  The idempotency and non-overwrite
tests call the migration's seed function directly, mirroring the pattern in
members/tests/test_role_metadata.py.
"""

from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps as django_apps

from cms.models import HomePageContent

seed_migration = import_module("cms.migrations.0022_seed_homepage_content")

SEED_SLUGS = ["home", "member-home", "footer", "public-footer"]
SEED_AUDIENCES = {
    "home": "public",
    "member-home": "member",
    "footer": "member",
    "public-footer": "public",
}


def _fake_schema_editor():
    return SimpleNamespace(connection=SimpleNamespace(alias="default"))


@pytest.mark.django_db
def test_fresh_tenant_gets_all_four_default_pages():
    """After migrate, the four canonical pages exist with presentable content."""
    rows = {
        row.slug: row for row in HomePageContent.objects.filter(slug__in=SEED_SLUGS)
    }
    assert sorted(rows) == sorted(SEED_SLUGS)

    for slug, row in rows.items():
        assert row.audience == SEED_AUDIENCES[slug]
        assert row.title.strip()
        assert row.content.strip()


@pytest.mark.django_db
def test_seed_is_idempotent():
    """Running the seed twice never creates a second row for the same slug."""
    HomePageContent.objects.filter(slug__in=SEED_SLUGS).delete()

    seed_migration.seed_home_page_content(django_apps, _fake_schema_editor())
    seed_migration.seed_home_page_content(django_apps, _fake_schema_editor())

    for slug in SEED_SLUGS:
        assert HomePageContent.objects.filter(slug=slug).count() == 1


@pytest.mark.django_db
def test_seed_does_not_overwrite_existing_pages():
    """Rows an administrator already created are left untouched by the seed."""
    HomePageContent.objects.filter(slug__in=SEED_SLUGS).delete()
    for slug in SEED_SLUGS:
        HomePageContent.objects.create(
            title=f"Custom {slug}",
            slug=slug,
            audience="public",
            content="<p>Custom content</p>",
        )

    seed_migration.seed_home_page_content(django_apps, _fake_schema_editor())

    for slug in SEED_SLUGS:
        row = HomePageContent.objects.get(slug=slug)
        assert row.title == f"Custom {slug}"
        assert row.content == "<p>Custom content</p>"
