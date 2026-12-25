import pytest
from django.core.cache import cache

from members.templatetags import member_extras
from members.utils.roles import get_member_role_metadata
from siteconfig.cache_contract import SITECONFIG_DEFERRED_CACHE_KEY
from siteconfig.models import SiteConfiguration


class DummyMember:
    instructor = True


@pytest.mark.django_db
def test_get_member_role_metadata_uses_cached_site_configuration(
    django_assert_num_queries,
):
    cache.delete(SITECONFIG_DEFERRED_CACHE_KEY)
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        instructor_title="Chief Instructor",
    )

    with django_assert_num_queries(1):
        first = get_member_role_metadata()
    with django_assert_num_queries(0):
        second = get_member_role_metadata()

    assert first[1]["label"] == "Chief Instructor"
    assert second[1]["label"] == "Chief Instructor"


@pytest.mark.django_db
def test_get_member_role_metadata_uses_deferred_siteconfig_cache_key():
    cache.delete(SITECONFIG_DEFERRED_CACHE_KEY)
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        instructor_title="Chief Instructor",
        webcam_snapshot_url="https://user:pass@example.com/webcam.jpg",
    )

    get_member_role_metadata()

    assert cache.get(SITECONFIG_DEFERRED_CACHE_KEY) is not None


@pytest.mark.django_db
def test_get_member_role_metadata_caches_missing_configuration(
    django_assert_num_queries,
):
    SiteConfiguration.objects.all().delete()
    cache.delete(SITECONFIG_DEFERRED_CACHE_KEY)

    with django_assert_num_queries(1):
        first = get_member_role_metadata()
    with django_assert_num_queries(0):
        second = get_member_role_metadata()

    assert first[0]["label"] == "Tow Pilot"
    assert second[0]["label"] == "Tow Pilot"


@pytest.mark.django_db
def test_render_duties_escapes_configured_role_labels(monkeypatch):
    monkeypatch.setattr(
        member_extras,
        "get_member_role_metadata",
        lambda: [
            {
                "value": "instructor",
                "field": "instructor",
                "label": '<script>alert("x")</script>',
                "icon": "bi-mortarboard",
                "badge_class": "bg-primary",
                "show_in_duties": True,
            }
        ],
    )

    rendered = str(member_extras.render_duties(DummyMember()))

    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in rendered


@pytest.mark.django_db
def test_get_member_role_metadata_uses_configured_secretary_and_treasurer_titles():
    cache.delete(SITECONFIG_DEFERRED_CACHE_KEY)
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        secretary_title="Records Officer",
        treasurer_title="Cash",
    )

    roles = get_member_role_metadata()
    secretary = next(role for role in roles if role["field"] == "secretary")
    treasurer = next(role for role in roles if role["field"] == "treasurer")

    assert secretary["label"] == "Records Officer"
    assert treasurer["label"] == "Cash"


class PhoneHolder:
    """Duck-typed stand-in for Member/MembershipApplication phone attrs."""

    def __init__(self, phone=None, mobile_phone=None):
        self.phone = phone
        self.mobile_phone = mobile_phone


class TestFormatUsPhone:
    def test_formats_ten_digits(self):
        assert member_extras.format_us_phone("5551234567") == "+1 555-123-4567"

    def test_formats_punctuated_ten_digits(self):
        # Non-digits are stripped before the 10-digit check.
        assert member_extras.format_us_phone("555-123-4567") == "+1 555-123-4567"
        assert member_extras.format_us_phone("(555) 123 4567") == "+1 555-123-4567"

    def test_eleven_digit_leading_one_passes_through(self):
        assert member_extras.format_us_phone("15551234567") == "15551234567"

    def test_short_number_passes_through(self):
        assert member_extras.format_us_phone("555-1234") == "555-1234"

    def test_non_numeric_passes_through(self):
        assert member_extras.format_us_phone("call me") == "call me"

    def test_empty_and_none(self):
        assert member_extras.format_us_phone("") == ""
        assert member_extras.format_us_phone(None) is None


class TestPreferredPhone:
    def test_returns_mobile_when_both_present(self):
        holder = PhoneHolder(phone="5551234567", mobile_phone="5559876543")
        assert member_extras.preferred_phone(holder) == "5559876543"

    def test_mobile_only(self):
        holder = PhoneHolder(mobile_phone="5559876543")
        assert member_extras.preferred_phone(holder) == "5559876543"

    def test_phone_only_when_mobile_absent(self):
        holder = PhoneHolder(phone="5551234567")
        assert member_extras.preferred_phone(holder) == "5551234567"

    def test_blank_mobile_falls_back_to_phone(self):
        holder = PhoneHolder(phone="5551234567", mobile_phone="")
        assert member_extras.preferred_phone(holder) == "5551234567"

    def test_returns_empty_when_neither(self):
        assert member_extras.preferred_phone(PhoneHolder()) == ""

    def test_works_on_membership_application(self):
        from members.models_applications import MembershipApplication

        application = MembershipApplication(
            phone="5551234567", mobile_phone="5559876543"
        )
        assert member_extras.preferred_phone(application) == "5559876543"

        application_no_mobile = MembershipApplication(phone="5551234567")
        assert member_extras.preferred_phone(application_no_mobile) == "5551234567"


class TestPhoneDigits:
    def test_strips_non_digits(self):
        assert member_extras.phone_digits("555-123-4567") == "5551234567"

    def test_none_becomes_empty_string(self):
        assert member_extras.phone_digits(None) == ""


class TestPhonesEquivalent:
    def test_same_digits_different_punctuation_are_equivalent(self):
        assert member_extras.phones_equivalent("5551234567", "555-123-4567")

    def test_distinct_digits_are_not_equivalent(self):
        assert not member_extras.phones_equivalent("5551234567", "5559876543")

    def test_vanity_numbers_are_never_equivalent(self):
        """Issue #1174 review: 800-FLOWERS and 800-GOFEDEX share digits "800"."""
        assert not member_extras.phones_equivalent("800-FLOWERS", "800-GOFEDEX")

    def test_vanity_number_not_equivalent_even_when_digits_match(self):
        """A lettered value must never dedup, even if its digits are equal."""
        assert not member_extras.phones_equivalent("5551234567", "555CALLME")

    def test_missing_values_are_not_equivalent(self):
        assert not member_extras.phones_equivalent("", "5551234567")
        assert not member_extras.phones_equivalent(None, None)

    def test_values_without_digits_are_not_equivalent(self):
        assert not member_extras.phones_equivalent("---", "-+-")


@pytest.mark.django_db
def test_duty_badge_legend_uses_configured_secretary_and_treasurer_titles():
    cache.delete(member_extras._DUTY_BADGE_CACHE_KEY)
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        secretary_title="Records Officer",
        treasurer_title="Cash",
    )

    rendered = str(member_extras.duty_badge_legend())

    assert "Records Officer" in rendered
    assert "Cash" in rendered


@pytest.mark.django_db
def test_duty_badge_legend_cache_excludes_turnstile_credential():
    # Review finding on c632cd03: caching the whole SiteConfiguration model
    # copied the encrypted Turnstile credential into the cache backend
    # (serialize=False does not stop model pickling). The tag must cache
    # only its role-title values.
    cache.delete(member_extras._DUTY_BADGE_CACHE_KEY)
    cache.delete("site_configuration")
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        secretary_title="Records Officer",
    )
    SiteConfiguration.objects.filter(pk=config.pk).update(
        turnstile_secret_encrypted="DUMMY-CIPHERTEXT-MUST-NOT-BE-CACHED"
    )

    rendered = str(member_extras.duty_badge_legend())

    cached = cache.get(member_extras._DUTY_BADGE_CACHE_KEY)
    assert cached is not None
    # The old whole-model cache key must not be written either.
    assert cache.get("site_configuration") is None
    # The cached value carries only the plain-text title fields (literal
    # set, so adding a credential field to the production constant would
    # fail this test instead of silently widening the contract).
    assert set(cached) == {
        "instructor_title",
        "towpilot_title",
        "duty_officer_title",
        "assistant_duty_officer_title",
        "secretary_title",
        "treasurer_title",
    }
    assert "DUMMY-CIPHERTEXT-MUST-NOT-BE-CACHED" not in repr(cached)
    assert "Records Officer" in rendered
    assert "DUMMY-CIPHERTEXT-MUST-NOT-BE-CACHED" not in rendered
