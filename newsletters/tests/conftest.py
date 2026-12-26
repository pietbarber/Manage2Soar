"""Shared fixtures for newsletter tests.

``Member.save()`` deactivates accounts whose ``membership_status`` is not in
the configured active-status list, so every fixture-created member needs a
``MembershipStatus`` row marked active or the account silently deactivates.
"""

import pytest
from django.contrib.auth import get_user_model

from members.utils.membership import clear_active_membership_statuses_cache
from siteconfig.models import MembershipStatus

User = get_user_model()

ACTIVE_MEMBERSHIP_STATUS = "Newsletter Test Member"


@pytest.fixture(autouse=True)
def active_membership(db):
    """Create the active membership status and reset the statuses cache."""
    MembershipStatus.objects.update_or_create(
        name=ACTIVE_MEMBERSHIP_STATUS, defaults={"is_active": True}
    )
    clear_active_membership_statuses_cache()
    yield ACTIVE_MEMBERSHIP_STATUS
    clear_active_membership_statuses_cache()


@pytest.fixture
def make_member(active_membership):
    """Factory creating active members; pass ``superuser``/``webmaster`` as needed."""

    def _make(username, **kwargs):
        membership_status = kwargs.pop("membership_status", active_membership)
        user = User.objects.create_user(
            username=username, membership_status=membership_status, **kwargs
        )
        user.refresh_from_db()
        return user

    return _make
