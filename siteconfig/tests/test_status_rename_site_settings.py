"""Renaming a membership status keeps the site settings that name it (#1309).

``SiteConfiguration.visiting_pilot_status`` and ``new_member_status`` store a
status's display name. A rename has to move both, and has to clear the cached
copies of the configuration, because the settings are rewritten with a
queryset update that bypasses ``SiteConfiguration.save``.
"""

import pytest
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse

from members.models import Member
from siteconfig.cache_contract import SITECONFIG_DEFERRED_CACHE_KEY
from siteconfig.models import MembershipStatus, SiteConfiguration

# Written out, not imported from cache_contract, so that dropping a key from
# the shared list fails a test.
CONFIG_CACHE_KEYS = (
    "siteconfig_instance",
    SITECONFIG_DEFERRED_CACHE_KEY,
    "siteconfig_webcam_enabled",
    "duty_default_max_assignments_per_month",
)


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def visiting_status(db):
    return MembershipStatus.objects.create(name="Visiting 1309", is_active=True)


@pytest.fixture
def config(visiting_status):
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        visiting_pilot_status=visiting_status.name,
        new_member_status=visiting_status.name,
    )


def warm_config_caches(config):
    for key in CONFIG_CACHE_KEYS:
        cache.set(key, config, timeout=60)


def test_rename_moves_the_visiting_pilot_setting(config, visiting_status):
    visiting_status.name = "Guest Pilot 1309"
    visiting_status.save()

    config.refresh_from_db()
    assert config.visiting_pilot_status == "Guest Pilot 1309"
    assert config.new_member_status == "Guest Pilot 1309"
    assert visiting_status.key == "visiting-1309"


def test_renaming_another_status_leaves_the_settings_alone(config):
    other = MembershipStatus.objects.create(name="Other 1309", is_active=True)

    other.name = "Other Renamed 1309"
    other.save()

    config.refresh_from_db()
    assert config.visiting_pilot_status == "Visiting 1309"
    assert config.new_member_status == "Visiting 1309"


def test_saving_without_the_name_field_leaves_the_setting_alone(
    config, visiting_status
):
    visiting_status.name = "Not Saved 1309"
    visiting_status.save(update_fields=["is_active"])

    config.refresh_from_db()
    assert config.visiting_pilot_status == "Visiting 1309"


def test_rename_clears_the_cached_configuration(
    config, visiting_status, django_capture_on_commit_callbacks
):
    warm_config_caches(config)

    with django_capture_on_commit_callbacks(execute=True):
        visiting_status.name = "Guest Pilot 1309"
        visiting_status.save()

    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_rename_clears_a_copy_cached_before_the_commit(
    config, visiting_status, django_capture_on_commit_callbacks
):
    # A request that reads the configuration between the rename and its
    # commit caches the old name again; the commit has to clear that too.
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        visiting_status.name = "Guest Pilot 1309"
        visiting_status.save()
    warm_config_caches(config)

    for callback in callbacks:
        callback()

    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_renaming_an_unreferenced_status_keeps_the_cached_configuration(config):
    other = MembershipStatus.objects.create(name="Other 1309", is_active=True)
    warm_config_caches(config)

    other.name = "Other Renamed 1309"
    other.save()

    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is not None, key


def test_a_rolled_back_rename_leaves_the_setting_unchanged(config, visiting_status):
    class Abort(Exception):
        pass

    with pytest.raises(Abort):
        with transaction.atomic():
            visiting_status.name = "Guest Pilot 1309"
            visiting_status.save()
            raise Abort

    config.refresh_from_db()
    assert config.visiting_pilot_status == "Visiting 1309"
    assert config.new_member_status == "Visiting 1309"
    assert MembershipStatus.objects.filter(name="Visiting 1309").exists()


def test_saving_the_configuration_clears_the_shared_deferred_cache_entry(config):
    warm_config_caches(config)

    config.club_name = "Renamed Club"
    config.save()

    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_deleting_the_configuration_clears_the_shared_deferred_cache_entry(config):
    warm_config_caches(config)

    config.delete()

    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_deleting_the_new_member_status_clears_the_cached_configuration(
    config, django_capture_on_commit_callbacks
):
    # The post_delete receiver blanks the setting with a queryset update.
    other = MembershipStatus.objects.create(name="Other 1309", is_active=True)
    SiteConfiguration.objects.filter(pk=config.pk).update(new_member_status=other.name)
    warm_config_caches(config)

    with django_capture_on_commit_callbacks(execute=True):
        other.delete()

    config.refresh_from_db()
    assert config.new_member_status == ""
    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_rename_clears_the_cache_when_only_the_visiting_pilot_setting_moves(
    config, visiting_status, django_capture_on_commit_callbacks
):
    SiteConfiguration.objects.filter(pk=config.pk).update(new_member_status="")
    warm_config_caches(config)

    with django_capture_on_commit_callbacks(execute=True):
        visiting_status.name = "Guest Pilot 1309"
        visiting_status.save()

    config.refresh_from_db()
    assert config.visiting_pilot_status == "Guest Pilot 1309"
    assert config.new_member_status == ""
    for key in CONFIG_CACHE_KEYS:
        assert cache.get(key) is None, key


def test_a_visiting_pilot_who_signs_up_after_a_rename_gets_the_renamed_status(
    client, config, visiting_status
):
    SiteConfiguration.objects.filter(pk=config.pk).update(
        visiting_pilot_enabled=True,
        visiting_pilot_auto_approve=True,
        visiting_pilot_token="token-1309",
        visiting_pilot_require_ssa=False,
        visiting_pilot_require_rating=False,
    )
    visiting_status.name = "Guest Pilot 1309"
    visiting_status.save()

    client.post(
        reverse("members:visiting_pilot_signup", args=["token-1309"]),
        {
            "first_name": "Jane",
            "last_name": "Doe",
            "email": "jane.doe@example.com",
            "phone": "",
            "ssa_member_number": "",
            "glider_rating": "",
        },
    )

    member = Member.objects.get(email="jane.doe@example.com")
    assert member.membership_status == "Guest Pilot 1309"
    assert MembershipStatus.objects.filter(name=member.membership_status).exists()
