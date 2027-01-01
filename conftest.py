"""Pytest fixtures for every test in the project."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def _newsletter_storage_root_for_rebuilds(tmp_path_factory):
    """Let the "newsletters" storage be built again during the test run.

    ``NewsletterPrivateFileSystemStorage`` refuses to be built without
    ``NEWSLETTER_STORAGE_ROOT`` unless ``DEBUG`` is on, and Django turns
    ``DEBUG`` off for tests. The storage is usually built once, while the
    models are imported and ``DEBUG`` still has its value from the
    environment, and cached. A test that overrides ``STORAGES`` drops that
    cache, and the next thing to render ``NewsletterIssue`` (a test that
    runs migrations, for one) builds the storage again and fails, leaving
    the test database part-way through its migrations for every test after
    it (issue #1418).

    The fixture below puts the storage back before each test, which is what
    keeps that later test from building it. This root is for a storage built
    in the same test that dropped the cache, and is used by no other;
    ``NewsletterIssue.pdf`` keeps the storage it was given at import. A root
    set in the environment is left alone. Set once for the session and not
    through the ``settings`` fixture, which is per test.
    """
    from django.conf import settings

    if settings.NEWSLETTER_STORAGE_ROOT:
        yield
        return
    settings.NEWSLETTER_STORAGE_ROOT = str(
        tmp_path_factory.mktemp("newsletters-private")
    )
    yield
    settings.NEWSLETTER_STORAGE_ROOT = None


@pytest.fixture(autouse=True)
def _newsletter_alias_is_the_field_storage(_newsletter_storage_root_for_rebuilds):
    """Start each test with ``storages["newsletters"]`` as the field's storage.

    PDFs are saved through ``NewsletterIssue.pdf``, with the storage it was
    given at import; the purge and import commands, and the tests, look them
    up or delete them through the alias. Outside tests those are one object.
    After an earlier test overrode ``STORAGES`` the alias would be built
    anew, at another root, and a PDF saved through the field would not be
    found through the alias (issue #1418).

    This writes Django's private cache of storages, as the ``legacy_buckets``
    fixture in ``newsletters/tests/test_import_legacy_command.py`` does;
    Django offers no public way to put an instance back.
    """
    from django.core.files.storage import storages

    from newsletters.models import NewsletterIssue

    storages._storages["newsletters"] = NewsletterIssue._meta.get_field("pdf").storage
