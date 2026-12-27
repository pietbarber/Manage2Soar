"""Pytest fixtures for every test under ``duty_roster/``.

This file sits in the app directory, not in ``tests/``, so that it also
covers ``duty_roster/tests.py`` and ``duty_roster/test_operational_calendar.py``,
which live beside the ``tests/`` directory and not inside it.
"""

import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def _fresh_default_cap_cache():
    """Start and end each test without a cached tenant default cap.

    ``get_default_max_assignments_per_month`` keeps the value in the Django
    cache, which is not rolled back with the test transaction, so a value
    read under one test's ``SiteConfiguration`` would otherwise be used by
    the next test.

    Only that key is deleted. ``clear_operational_season_cache`` would also
    empty the operational season bounds, and tests that need those fresh
    call it themselves.
    """
    # Imported in the fixture so that importing this conftest does not load
    # the generator module; a module-level import would work as well.
    from duty_roster.roster_generator import DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY

    cache.delete(DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY)
    yield
    cache.delete(DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY)
