import importlib
import io
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import RequestFactory

from logsheet.models import Glider
from siteconfig.models import (
    MembershipBillingRule,
    MembershipGliderRentalRule,
    MembershipStatus,
    SiteConfiguration,
    default_member_profile_field_policies,
    get_member_profile_field_policy,
    validate_member_profile_field_policies,
)
from utils.favicon import PWA_CLUB_ICON_NAME

User = get_user_model()


@pytest.mark.django_db
def test_siteconfig_admin_requires_configured_permissions():
    from siteconfig.admin import SiteConfigurationAdmin

    admin_obj = SiteConfigurationAdmin(SiteConfiguration, AdminSite())
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )

    flag_user = User.objects.create_user(
        username="siteconfig-flag",
        is_staff=True,
        webmaster=True,
        membership_status="Full Member",
    )
    group_user = User.objects.create_user(
        username="siteconfig-group", is_staff=True, membership_status="Full Member"
    )
    group_user.groups.add(Group.objects.get(name="Webmasters"))
    model_user = User.objects.create_user(username="siteconfig-model", is_staff=True)
    User.objects.filter(pk=model_user.pk).update(is_active=True)
    model_user.refresh_from_db()
    content_type = ContentType.objects.get_for_model(SiteConfiguration)
    model_user.user_permissions.add(
        *Permission.objects.filter(
            content_type=content_type,
            codename__in=["view_siteconfiguration", "change_siteconfiguration"],
        )
    )
    ordinary_staff = User.objects.create_user(
        username="siteconfig-staff", is_staff=True
    )
    superuser = User.objects.create_superuser(
        username="siteconfig-superuser", password="password"
    )

    for user in (group_user, model_user, superuser):
        request = RequestFactory().get("/")
        request.user = user
        assert admin_obj.has_module_permission(request)
        assert admin_obj.has_change_permission(request, config)
    request = RequestFactory().get("/")
    for user in (ordinary_staff, flag_user):
        request.user = user
        assert not admin_obj.has_module_permission(request)
        assert not admin_obj.has_change_permission(request, config)


@pytest.mark.django_db
def test_siteconfig_legacy_role_admin_checks_use_stable_metadata_keys():
    from members.models import RoleMetadata
    from siteconfig.admin import EmailAliasAdmin, MembershipStatusAdmin
    from siteconfig.models import EmailAlias

    member_manager_group = Group.objects.get(name="Member Managers")
    webmaster_group = Group.objects.get(name="Webmasters")
    RoleMetadata.objects.filter(group=member_manager_group).update(
        key="member_managers"
    )
    RoleMetadata.objects.filter(group=webmaster_group).update(key="webmasters")
    member_manager_group.name = "Renamed Membership Team"
    member_manager_group.save(update_fields=["name"])
    webmaster_group.name = "Renamed Site Team"
    webmaster_group.save(update_fields=["name"])

    manager = User.objects.create_user(username="stable-manager", is_staff=True)
    manager.groups.add(member_manager_group)
    status_admin = MembershipStatusAdmin(MembershipStatus, AdminSite())
    request = RequestFactory().get("/")
    request.user = manager
    assert status_admin.has_add_permission(request)
    assert status_admin.has_change_permission(request)

    webmaster = User.objects.create_user(username="stable-webmaster", is_staff=True)
    webmaster.groups.add(webmaster_group)
    alias_admin = EmailAliasAdmin(EmailAlias, AdminSite())
    request.user = webmaster
    assert alias_admin.has_view_permission(request)
    assert alias_admin.has_add_permission(request)

    preview_user = User.objects.create_user(username="stable-preview", is_staff=True)
    preview_user._role_preview_role_key = "webmasters"
    request.user = preview_user
    assert alias_admin.has_add_permission(request)


@pytest.mark.parametrize(
    "policies",
    [
        [],
        "direct",
        {**default_member_profile_field_policies(), "unknown": "direct"},
        {
            **default_member_profile_field_policies(),
            "password": "request",
        },
        {
            **default_member_profile_field_policies(),
            "email": [],
        },
    ],
)
def test_member_profile_policy_validator_rejects_invalid_maps(policies):
    with pytest.raises(ValidationError):
        validate_member_profile_field_policies(policies)


def test_member_profile_policy_validator_accepts_complete_policy_map():
    validate_member_profile_field_policies(default_member_profile_field_policies())


def assert_legacy_policy_contract(policies):
    """The validator used by pods running the 0053 application revision."""
    assert set(policies) == {
        "username",
        "email",
        "phone",
        "address",
        "emergency_contacts",
        "nickname",
        "profile_photo",
        "biography",
        "password",
        "contact_visibility",
    }
    for field, value in policies.items():
        allowed = {"disabled", "direct"}
        if field not in {"password", "profile_photo"}:
            allowed.add("request")
        assert value in allowed


@pytest.mark.django_db
def test_policy_migration_preserves_old_pod_configuration_saves():
    from django.apps import apps

    migration = importlib.import_module(
        "siteconfig.migrations.0054_rebuild_member_profile_policies"
    )
    policies = {
        **default_member_profile_field_policies(),
        "email": "request",
        "phone": "disabled",
        "nickname": "direct",
    }
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        member_profile_field_policies=policies,
    )
    migration.normalize_profile_policies(apps, None)
    config.refresh_from_db()
    assert config.member_profile_field_policies == {**policies, "email": "disabled"}
    assert_legacy_policy_contract(config.member_profile_field_policies)
    # Old pods validate the whole model even for unrelated partial saves.
    field = SiteConfiguration._meta.get_field("member_profile_field_policies")
    with patch.object(field, "validators", [assert_legacy_policy_contract]):
        config.club_name = "Updated Club"
        config.save(update_fields=["club_name"])
    migration.restore_legacy_member_profile_field_policies(apps, None)
    config.refresh_from_db()
    assert config.member_profile_field_policies == {**policies, "email": "disabled"}


@pytest.mark.django_db
def test_old_pod_request_policy_writes_remain_readable_and_disabled():
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        member_profile_field_policies={
            **default_member_profile_field_policies(),
            "email": "request",
        },
    )
    assert get_member_profile_field_policy("email", config) == "disabled"


def test_member_profile_policy_defaults_and_migration_normalization_are_safe():
    migration = importlib.import_module(
        "siteconfig.migrations.0054_rebuild_member_profile_policies"
    )

    assert default_member_profile_field_policies() == {
        "username": "disabled",
        "phone": "request",
        "address": "request",
        "nickname": "request",
        "email": "disabled",
        "emergency_contacts": "direct",
        "profile_photo": "direct",
        "biography": "direct",
        "password": "direct",
        "contact_visibility": "direct",
    }
    assert migration.normalize_member_profile_field_policies(
        {"email": "request", "username": "direct", "biography": "disabled"}
    ) == {
        **{field: "disabled" for field in default_member_profile_field_policies()},
        "username": "direct",
        "phone": "request",
        "address": "request",
        "nickname": "request",
        "biography": "disabled",
    }
    assert migration.legacy_member_profile_field_policies(
        {"email": "direct", "biography": "direct"}
    ) == {
        "username": "disabled",
        "email": "direct",
        "phone": "request",
        "address": "request",
        "emergency_contacts": "disabled",
        "nickname": "request",
        "profile_photo": "disabled",
        "biography": "direct",
        "password": "disabled",
        "contact_visibility": "disabled",
    }


@pytest.mark.django_db
def test_member_profile_policy_master_toggle_and_username_are_disabled():
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        member_profile_field_policies={
            **default_member_profile_field_policies(),
            "email": "direct",
        },
    )

    assert get_member_profile_field_policy("email", config) == "direct"
    assert get_member_profile_field_policy("username", config) == "disabled"
    config.member_profile_self_service_enabled = False
    assert get_member_profile_field_policy("email", config) == "disabled"


@pytest.mark.django_db
def test_siteconfiguration_admin_form_uses_compact_direct_policy_checkboxes():
    from siteconfig.admin import SiteConfigurationAdminForm

    form = SiteConfigurationAdminForm()

    assert "member_profile_field_policies" not in form.fields
    assert {
        "profile_policy_email",
        "profile_policy_emergency_contacts",
        "profile_policy_profile_photo",
        "profile_policy_biography",
        "profile_policy_password",
        "profile_policy_contact_visibility",
    } <= form.fields.keys()
    assert [
        form.fields[field].label
        for field in (
            "profile_policy_email",
            "profile_policy_emergency_contacts",
            "profile_policy_profile_photo",
            "profile_policy_biography",
            "profile_policy_password",
            "profile_policy_contact_visibility",
        )
    ] == [
        "Email",
        "Emergency Contacts",
        "Profile Photo",
        "Biography",
        "Password",
        "Contact Visibility",
    ]


@pytest.mark.django_db
def test_siteconfiguration_admin_page_loads(client, django_user_model):
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
    )
    admin_user = django_user_model.objects.create_superuser(
        username="siteconfig_admin_page",
        email="admin@example.org",
        password="test-password",
    )
    client.force_login(admin_user)

    response = client.get(f"/admin/siteconfig/siteconfiguration/{config.pk}/change/")

    assert response.status_code == 200


@pytest.mark.django_db
def test_siteconfiguration_admin_form_saves_direct_edit_policies_and_master_switch():
    from siteconfig.admin import SiteConfigurationAdminForm

    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        member_profile_field_policies={
            **default_member_profile_field_policies(),
            "emergency_contacts": "direct",
            "phone": "disabled",
            "nickname": "direct",
        },
    )
    unbound_form = SiteConfigurationAdminForm(instance=config)
    data = dict(unbound_form.initial)
    data.update(
        {
            "member_profile_self_service_enabled": "on",
            "profile_policy_email": "on",
            "profile_policy_emergency_contacts": "on",
            "profile_policy_password": "on",
        }
    )

    form = SiteConfigurationAdminForm(data=data, instance=config)

    assert form.is_valid(), form.errors
    form.save()
    config.refresh_from_db()
    assert config.member_profile_self_service_enabled is True
    assert_legacy_policy_contract(config.member_profile_field_policies)
    assert config.member_profile_field_policies == {
        "username": "disabled",
        "phone": "disabled",
        "address": "request",
        "nickname": "direct",
        "email": "direct",
        "emergency_contacts": "direct",
        "profile_photo": "disabled",
        "biography": "disabled",
        "password": "direct",
        "contact_visibility": "disabled",
    }


@pytest.mark.django_db
def test_siteconfiguration_admin_form_timezone_is_dropdown_with_iana_help():
    from siteconfig.admin import SiteConfigurationAdminForm

    form = SiteConfigurationAdminForm()
    timezone_field = form.fields["club_timezone"]
    timezone_values = {value for value, _ in timezone_field.choices}

    assert "UTC" in timezone_values
    assert "America/New_York" in timezone_values
    assert "iana.org/time-zones" in timezone_field.help_text


@pytest.mark.django_db
def test_siteconfiguration_admin_form_visiting_pilot_status_is_dropdown():
    """visiting_pilot_status should render as a dropdown of MembershipStatus names (Issue #1017)."""
    from siteconfig.admin import SiteConfigurationAdminForm

    MembershipStatus.objects.get_or_create(
        name="Affiliate Member", defaults={"is_active": True, "sort_order": 90}
    )
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True, "sort_order": 10}
    )

    form = SiteConfigurationAdminForm()
    status_field = form.fields["visiting_pilot_status"]
    status_values = {value for value, _ in status_field.choices}

    assert "Affiliate Member" in status_values
    assert "Full Member" in status_values


def test_siteconfiguration_admin_exposes_member_contact_visibility_defaults():
    from siteconfig.admin import SiteConfigurationAdmin

    fieldsets = SiteConfigurationAdmin.fieldsets
    assert fieldsets is not None

    field_names: set[str] = set()
    for _title, options in fieldsets:
        fields = options["fields"]
        if isinstance(fields, str):
            field_names.add(fields)
            continue
        for field in fields:
            if isinstance(field, str):
                field_names.add(field)

    assert {
        "share_member_email_by_default",
        "share_member_phone_by_default",
        "share_member_address_by_default",
    } <= field_names


def test_siteconfiguration_admin_self_service_fieldset_matches_original_shape():
    from siteconfig.admin import SiteConfigurationAdmin

    fieldsets = SiteConfigurationAdmin.fieldsets
    assert fieldsets is not None
    titles = [title for title, _options in fieldsets]
    self_service = next(
        options
        for title, options in fieldsets
        if title == "Member Profile Self-Service"
    )

    assert (
        titles.index("Member Profile Self-Service")
        == titles.index("Contact Information") + 1
    )
    classes = self_service.get("classes")
    assert classes is not None
    assert "collapse" in classes
    assert self_service["fields"] == (
        "member_profile_self_service_enabled",
        "profile_policy_email",
        "profile_policy_emergency_contacts",
        "profile_policy_profile_photo",
        "profile_policy_biography",
        "profile_policy_password",
        "profile_policy_contact_visibility",
    )
    assert self_service.get("description") == (
        "Configure which profile fields members may edit directly. "
        "Collapsed by default to keep the site settings page compact."
    )


@pytest.mark.django_db
def test_create_siteconfiguration():
    SiteConfiguration.objects.create(
        club_name="Skyline Soaring", domain_name="example.org", club_abbreviation="SSS"
    )
    assert SiteConfiguration.objects.filter(club_name="Skyline Soaring").exists()


@pytest.mark.django_db
def test_update_siteconfiguration():
    c = SiteConfiguration.objects.create(
        club_name="Old Name", domain_name="example.org", club_abbreviation="SSS"
    )
    c.club_name = "New Name"
    c.save()
    c.refresh_from_db()
    assert c.club_name == "New Name"


@pytest.mark.django_db
def test_siteconfiguration_club_timezone_defaults_to_utc():
    config = SiteConfiguration.objects.create(
        club_name="Timezone Club",
        domain_name="example.org",
        club_abbreviation="TZC",
    )

    assert config.club_timezone == "UTC"


@pytest.mark.django_db
def test_siteconfiguration_billing_app_defaults_to_disabled():
    config = SiteConfiguration.objects.create(
        club_name="No Billing Club",
        domain_name="no-billing.example.org",
        club_abbreviation="NBC",
    )

    assert config.billing_app_enabled is False


@pytest.mark.django_db
def test_siteconfiguration_club_timezone_rejects_invalid_iana_key():
    config = SiteConfiguration(
        club_name="Timezone Club",
        domain_name="example.org",
        club_abbreviation="TZC",
        club_timezone="Not/ARealTimezone",
    )

    with pytest.raises(ValidationError) as exc_info:
        config.full_clean()

    assert "club_timezone" in exc_info.value.message_dict


@pytest.mark.django_db
def test_manual_whitelist_field():
    """Test that manual_whitelist field can be created and updated (Issue #492)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        manual_whitelist="user1@example.com\nuser2@example.com",
    )
    assert config.manual_whitelist == "user1@example.com\nuser2@example.com"


@pytest.mark.django_db
def test_manual_whitelist_default_empty():
    """Test that manual_whitelist defaults to empty string (Issue #492)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )
    assert config.manual_whitelist == ""


@pytest.mark.django_db
def test_manual_whitelist_persists():
    """Test that manual_whitelist value persists across save/load (Issue #492)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        manual_whitelist="admin@example.com\nwebmaster@example.org",
    )
    config.refresh_from_db()
    assert config.manual_whitelist == "admin@example.com\nwebmaster@example.org"

    # Test updating
    config.manual_whitelist = "new@example.com"
    config.save()
    config.refresh_from_db()
    assert config.manual_whitelist == "new@example.com"


@pytest.mark.django_db
def test_contact_spam_keywords_default_present():
    """Contact spam keywords should have a safe default list."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )
    keywords = config.get_contact_spam_keywords_list()
    assert "viagra" in keywords
    assert "click here" in keywords


@pytest.mark.django_db
def test_contact_spam_keywords_parsed_from_newlines():
    """Contact spam keywords are newline-delimited and normalized."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        contact_spam_keywords="  Book Now  \n\nLimited Time\n",
    )
    assert config.get_contact_spam_keywords_list() == ["book now", "limited time"]


@pytest.mark.django_db
def test_duty_default_max_assignments_per_month_default():
    """Duty fallback assignment cap should default to 8."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )
    assert config.duty_default_max_assignments_per_month == 8


@pytest.mark.django_db
def test_duty_default_max_assignments_per_month_can_be_customized():
    """Duty fallback assignment cap should be configurable."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        duty_default_max_assignments_per_month=5,
    )
    config.refresh_from_db()
    assert config.duty_default_max_assignments_per_month == 5


@pytest.mark.django_db
def test_commercial_configuration_defaults():
    """Commercial scheduling/ride feature flags default to disabled."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )
    assert config.schedule_commercial_pilots is False
    assert config.commercial_rides_enabled is False
    assert config.commercial_pilot_title == "Commercial Pilot"


@pytest.mark.django_db
def test_commercial_configuration_custom_values():
    """Commercial scheduling/ride feature flags can be customized."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        schedule_commercial_pilots=True,
        commercial_rides_enabled=True,
        commercial_pilot_title="Ride Pilot",
    )
    config.refresh_from_db()
    assert config.schedule_commercial_pilots is True
    assert config.commercial_rides_enabled is True
    assert config.commercial_pilot_title == "Ride Pilot"


@pytest.mark.django_db
def test_dynamic_duty_roles_flag_defaults_disabled():
    """Dynamic duty roles should default to disabled for backward compatibility."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )
    assert config.enable_dynamic_duty_roles is False


@pytest.mark.django_db
def test_dynamic_duty_roles_flag_can_be_enabled():
    """Dynamic duty roles flag should be configurable per club."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        enable_dynamic_duty_roles=True,
    )
    config.refresh_from_db()
    assert config.enable_dynamic_duty_roles is True


@pytest.mark.django_db
def test_billing_rules_configuration_defaults():
    """Billing rule toggles should default to safe neutral values."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="example.org", club_abbreviation="TC"
    )

    assert config.billing_rules_enabled is False
    assert config.instructor_time_charges_enabled is False
    assert config.billing_pricing_mode == "discount"
    assert config.minimum_billable_rental_minutes == 0
    assert config.default_tow_discount_percent == 0
    assert config.default_instructor_rate_multiplier == 1


@pytest.mark.django_db
def test_membership_billing_rule_lookup_and_discount_application():
    """Membership billing rules should resolve by status name and apply discounts."""
    status = MembershipStatus.objects.create(
        name="Billing Test Student", is_active=True
    )
    rule = MembershipBillingRule.objects.create(
        membership_status=status,
        tow_discount_percent=Decimal("15.00"),
        instructor_rate_multiplier=Decimal("0.80"),
    )

    resolved = MembershipBillingRule.get_for_membership_status("Billing Test Student")
    assert resolved is not None
    assert resolved == rule

    adjusted = MembershipBillingRule.apply_tow_discount(
        Decimal("40.00"),
        resolved.tow_discount_percent,
    )
    assert adjusted == Decimal("34.00")


@pytest.mark.django_db
def test_inactive_membership_billing_rule_is_not_used():
    """Inactive rules should be ignored by lookup helper."""
    status = MembershipStatus.objects.create(
        name="Inactive Rule Status", is_active=True
    )
    MembershipBillingRule.objects.create(
        membership_status=status,
        tow_discount_percent=Decimal("25.00"),
        is_active=False,
    )

    resolved = MembershipBillingRule.get_for_membership_status("Inactive Rule Status")
    assert resolved is None


@pytest.mark.django_db
def test_membership_billing_rule_matrix_fields_can_be_configured():
    """Matrix billing fields should persist expected absolute pricing values."""
    status = MembershipStatus.objects.create(name="Matrix Status", is_active=True)
    rule = MembershipBillingRule.objects.create(
        membership_status=status,
        tow_hookup_fee_override=Decimal("5.00"),
        tow_rate_per_1000ft_override=Decimal("7.50"),
        glider_rental_rate_per_hour_override=Decimal("9.00"),
        instruction_flat_fee_per_flight=Decimal("18.00"),
        charge_instruction_per_instructed_flight=True,
    )

    rule.refresh_from_db()
    assert rule.tow_hookup_fee_override == Decimal("5.00")
    assert rule.tow_rate_per_1000ft_override == Decimal("7.50")
    assert rule.glider_rental_rate_per_hour_override == Decimal("9.00")
    assert rule.instruction_flat_fee_per_flight == Decimal("18.00")
    assert rule.charge_instruction_per_instructed_flight is True


@pytest.mark.django_db
def test_membership_glider_rental_rule_lookup():
    """Status+glider rental override lookup should return active matching rule."""
    status = MembershipStatus.objects.create(name="Junior Member", is_active=True)
    glider = Glider.objects.create(
        n_number="N123JM",
        model="Club Glider",
        club_owned=True,
        rental_rate=Decimal("9.00"),
    )
    rule = MembershipGliderRentalRule.objects.create(
        membership_status=status,
        glider=glider,
        hourly_rate_override=Decimal("0.00"),
        is_active=True,
    )

    resolved = MembershipGliderRentalRule.get_for_membership_status_and_glider(
        "Junior Member",
        glider.id,
    )
    assert resolved == rule


# MembershipStatus Tests
@pytest.mark.django_db
def test_create_membership_status():
    """Test creating a basic membership status."""
    status = MembershipStatus.objects.create(
        name="Test Member",
        is_active=True,
        sort_order=100,
        description="A test membership status",
    )
    assert status.name == "Test Member"
    assert status.is_active is True
    assert status.sort_order == 100
    assert status.description == "A test membership status"


@pytest.mark.django_db
def test_membership_status_unique_name():
    """Test that membership status names must be unique."""
    MembershipStatus.objects.create(name="Unique Test Member", is_active=True)

    with pytest.raises(
        Exception
    ):  # Should raise IntegrityError due to unique constraint
        MembershipStatus.objects.create(name="Unique Test Member", is_active=False)


@pytest.mark.django_db
def test_membership_status_str():
    """Test the string representation of MembershipStatus."""
    status = MembershipStatus.objects.create(name="Test String Member", is_active=True)
    assert str(status) == "Test String Member"


@pytest.mark.django_db(transaction=True)
def test_membership_status_ordering():
    """Test that membership statuses are ordered by sort_order then name."""
    # Clear existing data for this test
    MembershipStatus.objects.all().delete()

    # Create statuses in reverse order
    status_c = MembershipStatus.objects.create(name="C Member", sort_order=30)
    status_a = MembershipStatus.objects.create(name="A Member", sort_order=10)
    status_b = MembershipStatus.objects.create(name="B Member", sort_order=20)

    # Should be ordered by sort_order
    statuses = list(MembershipStatus.objects.all())
    assert statuses[0] == status_a
    assert statuses[1] == status_b
    assert statuses[2] == status_c


@pytest.mark.django_db(transaction=True)
def test_membership_status_ordering_by_name():
    """Test that membership statuses with same sort_order are ordered by name."""
    # Clear existing data for this test
    MembershipStatus.objects.all().delete()

    status_z = MembershipStatus.objects.create(name="Z Member", sort_order=10)
    status_a = MembershipStatus.objects.create(name="A Member", sort_order=10)
    status_m = MembershipStatus.objects.create(name="M Member", sort_order=10)

    # Should be ordered by name when sort_order is the same
    statuses = list(MembershipStatus.objects.all())
    assert statuses[0] == status_a
    assert statuses[1] == status_m
    assert statuses[2] == status_z


@pytest.mark.django_db(transaction=True)
def test_get_active_statuses():
    """Test the get_active_statuses class method."""
    # Clear existing data for this test
    MembershipStatus.objects.all().delete()

    # Create a mix of active and inactive statuses
    MembershipStatus.objects.create(name="Active 1", is_active=True)
    MembershipStatus.objects.create(name="Active 2", is_active=True)
    MembershipStatus.objects.create(name="Inactive 1", is_active=False)
    MembershipStatus.objects.create(name="Inactive 2", is_active=False)

    active_statuses = list(MembershipStatus.get_active_statuses())
    assert len(active_statuses) == 2
    assert "Active 1" in active_statuses
    assert "Active 2" in active_statuses
    assert "Inactive 1" not in active_statuses
    assert "Inactive 2" not in active_statuses


@pytest.mark.django_db(transaction=True)
def test_get_all_status_choices():
    """Test the get_all_status_choices class method."""
    # Clear existing data for this test
    MembershipStatus.objects.all().delete()

    # Create statuses with different sort orders
    MembershipStatus.objects.create(name="C Member", sort_order=30)
    MembershipStatus.objects.create(name="A Member", sort_order=10)
    MembershipStatus.objects.create(name="B Member", sort_order=20)

    choices = MembershipStatus.get_all_status_choices()

    # Should return tuples in correct order
    assert len(choices) == 3
    assert choices[0] == ("A Member", "A Member")
    assert choices[1] == ("B Member", "B Member")
    assert choices[2] == ("C Member", "C Member")


@pytest.mark.django_db
def test_membership_status_defaults():
    """Test default values for MembershipStatus fields."""
    status = MembershipStatus.objects.create(name="Test Status")

    assert status.is_active is True  # Default should be True
    assert status.sort_order == 100  # Default should be 100
    assert status.description == ""  # Default should be empty string
    assert status.created_at is not None
    assert status.updated_at is not None


@pytest.mark.django_db
def test_membership_status_deletion_protection():
    """Test that membership statuses cannot be deleted if members are using them."""
    from members.models import Member

    # Create a status and a member using it
    status = MembershipStatus.objects.create(
        name="Test Protected Status", is_active=True
    )
    Member.objects.create(
        username="test_member", membership_status="Test Protected Status"
    )

    # Try to delete the status - should fail
    with pytest.raises(ValidationError) as exc_info:
        status.delete()

    assert "Cannot delete membership status" in str(exc_info.value)
    assert "1 members currently have this status" in str(exc_info.value)

    # Status should still exist
    assert MembershipStatus.objects.filter(name="Test Protected Status").exists()


@pytest.mark.django_db
def test_membership_status_deletion_success():
    """Test that unused membership statuses can be deleted successfully."""
    # Create a status that no member uses
    status = MembershipStatus.objects.create(name="Unused Status", is_active=True)

    # Should be able to delete without error
    status.delete()

    # Status should be gone
    assert not MembershipStatus.objects.filter(name="Unused Status").exists()


@pytest.mark.django_db
def test_membership_status_delete_blanks_new_member_status_setting():
    """Deleting the status named by new_member_status must not leave a
    dangling reference — approvals after the delete would fail validation
    against the stale name (#1061 review)."""
    status = MembershipStatus.objects.create(name="Doomed Status", is_active=True)
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Doomed Status",
    )

    status.delete()

    config.refresh_from_db()
    assert config.new_member_status == ""


@pytest.mark.django_db
def test_membership_status_blocked_delete_keeps_new_member_status_setting():
    """When the member-count guard blocks the delete, the setting must be
    left untouched (#1061 review)."""
    from members.models import Member

    status = MembershipStatus.objects.create(name="Busy Status", is_active=True)
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Busy Status",
    )
    Member.objects.create(username="busy_member", membership_status="Busy Status")

    with pytest.raises(ValidationError):
        status.delete()

    config.refresh_from_db()
    assert config.new_member_status == "Busy Status"


@pytest.mark.django_db
def test_membership_status_queryset_delete_blanks_new_member_status_setting():
    """Queryset deletes bypass per-instance hooks; the post_delete signal
    must still clear the dangling reference (#1061 review)."""
    status = MembershipStatus.objects.create(name="Bulk Doomed Status", is_active=True)
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Bulk Doomed Status",
    )

    MembershipStatus.objects.filter(pk=status.pk).delete()

    config.refresh_from_db()
    assert config.new_member_status == ""


@pytest.mark.django_db
def test_backfill_sets_default_when_new_member_status_blank():
    """The 0062 data migration backfills a blank new_member_status setting
    with the safe default (#1061 review)."""
    from django.apps import apps as global_apps

    migration = importlib.import_module(
        "siteconfig.migrations.0062_siteconfiguration_new_member_status"
    )
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="",
    )

    migration.backfill_new_member_status(global_apps, MagicMock())

    config.refresh_from_db()
    assert config.new_member_status == "Probationary Member"


@pytest.mark.django_db
def test_backfill_leaves_preconfigured_new_member_status_untouched():
    from django.apps import apps as global_apps

    migration = importlib.import_module(
        "siteconfig.migrations.0062_siteconfiguration_new_member_status"
    )
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Full Member",
    )

    migration.backfill_new_member_status(global_apps, MagicMock())

    config.refresh_from_db()
    assert config.new_member_status == "Full Member"


@pytest.mark.django_db
def test_backfill_skips_when_default_status_unavailable():
    """Clubs that deleted the default status keep a blank setting: the
    backfill must not point approvals at a status that no longer exists
    (#1061 review)."""
    from django.apps import apps as global_apps

    migration = importlib.import_module(
        "siteconfig.migrations.0062_siteconfiguration_new_member_status"
    )
    MembershipStatus.objects.filter(name="Probationary Member").delete()
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="",
    )

    migration.backfill_new_member_status(global_apps, MagicMock())

    config.refresh_from_db()
    assert config.new_member_status == ""


@pytest.mark.django_db
def test_saving_other_fields_tolerates_new_member_status_deactivated_afterwards():
    """A status deactivated after the configuration was saved must not
    wedge unrelated saves of the configuration: validation only applies
    when the new-member status itself changes (#1061 review round 2)."""
    MembershipStatus.objects.create(name="Later Status", is_active=True)
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Later Status",
    )
    MembershipStatus.objects.filter(name="Later Status").update(is_active=False)

    config.refresh_from_db()
    config.club_name = "Test Club II"
    config.save()

    config.refresh_from_db()
    assert config.new_member_status == "Later Status"
    assert config.club_name == "Test Club II"


@pytest.mark.django_db
def test_changing_new_member_status_to_unknown_name_is_rejected():
    """Changing the setting to a status the club has not defined is
    rejected on save even though unrelated saves tolerate staleness
    (#1061 review round 2)."""
    MembershipStatus.objects.create(name="Real Status", is_active=True)
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        new_member_status="Real Status",
    )

    config.new_member_status = "Nonexistent Status"
    with pytest.raises(ValidationError) as exc_info:
        config.save()

    assert "new_member_status" in exc_info.value.error_dict


@pytest.mark.django_db
def test_surge_threshold_defaults():
    """Test that surge thresholds have correct default values (Issue #403)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="test.org", club_abbreviation="TC"
    )
    assert config.tow_surge_threshold == 6
    assert config.instruction_surge_threshold == 4
    assert config.instruction_max_students_per_instructor == 4


@pytest.mark.django_db
def test_surge_threshold_custom_values():
    """Test setting custom surge threshold values (Issue #403)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.org",
        club_abbreviation="TC",
        tow_surge_threshold=10,
        instruction_surge_threshold=5,
        instruction_max_students_per_instructor=8,
    )
    assert config.tow_surge_threshold == 10
    assert config.instruction_surge_threshold == 5
    assert config.instruction_max_students_per_instructor == 8


@pytest.mark.django_db
def test_surge_threshold_positive_integers():
    """Test that surge thresholds and instruction max must be positive integers."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club", domain_name="test.org", club_abbreviation="TC"
    )

    # Should accept positive values
    config.tow_surge_threshold = 1
    config.instruction_surge_threshold = 1
    config.instruction_max_students_per_instructor = 1
    config.save()
    config.refresh_from_db()
    assert config.tow_surge_threshold == 1
    assert config.instruction_surge_threshold == 1
    assert config.instruction_max_students_per_instructor == 1

    # Zero should NOT work (business logic: minimum is 1)
    config.tow_surge_threshold = 0
    config.instruction_surge_threshold = 0
    config.instruction_max_students_per_instructor = 0
    with pytest.raises(ValidationError):
        config.full_clean()

    # After failed validation, values should remain unchanged in DB
    config.refresh_from_db()
    assert config.tow_surge_threshold == 1
    assert config.instruction_surge_threshold == 1
    assert config.instruction_max_students_per_instructor == 1


# Quick Altitude Buttons Tests (Issue #467)
@pytest.mark.django_db
def test_quick_altitude_list_default():
    """Test default altitude button configuration (2000,3000)."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.com",
        club_abbreviation="TC",
        quick_altitude_buttons="2000,3000",
    )
    result = config.get_quick_altitude_list()
    assert result == [(2000, "2K"), (3000, "3K")]


@pytest.mark.django_db
def test_quick_altitude_list_custom_formatting():
    """Test altitude label formatting for various values."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.com",
        club_abbreviation="TC",
        quick_altitude_buttons="300,1000,1500,2000,3000",
    )
    result = config.get_quick_altitude_list()
    assert result == [
        (300, "300"),  # Below 1000 -> plain number
        (1000, "1K"),  # Exactly 1000 -> "1K"
        (1500, "1.5K"),  # 1500 -> "1.5K"
        (2000, "2K"),  # 2000 -> "2K"
        (3000, "3K"),  # 3000 -> "3K"
    ]


@pytest.mark.django_db
def test_quick_altitude_list_edge_cases():
    """Test edge cases: empty string, whitespace, invalid values."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.com",
        club_abbreviation="TC",
    )

    # Empty string
    config.quick_altitude_buttons = ""
    assert config.get_quick_altitude_list() == []

    # Only whitespace
    config.quick_altitude_buttons = "  ,  ,  "
    assert config.get_quick_altitude_list() == []

    # Invalid values mixed with valid
    config.quick_altitude_buttons = "invalid,2000,abc,3000"
    result = config.get_quick_altitude_list()
    assert result == [(2000, "2K"), (3000, "3K")]

    # All invalid values
    config.quick_altitude_buttons = "abc,def,xyz"
    assert config.get_quick_altitude_list() == []


@pytest.mark.django_db
def test_quick_altitude_list_with_spaces():
    """Test that spaces around values are handled correctly."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.com",
        club_abbreviation="TC",
        quick_altitude_buttons="500, 1200,  2500  ",
    )
    result = config.get_quick_altitude_list()
    assert result == [
        (500, "500"),
        (1200, "1.2K"),
        (2500, "2.5K"),
    ]


@pytest.mark.django_db
def test_quick_altitude_validation_positive_integers():
    """Test that clean() validates altitude values are positive."""
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.com",
        club_abbreviation="TC",
    )

    # Negative values should fail validation
    config.quick_altitude_buttons = "2000,-100,3000"
    with pytest.raises(ValidationError) as exc_info:
        config.full_clean()
    assert "quick_altitude_buttons" in (exc_info.value.error_dict or {})
    assert "positive integers" in str(exc_info.value)

    # Non-integer values should fail validation
    config.quick_altitude_buttons = "2000,abc,3000"
    with pytest.raises(ValidationError) as exc_info:
        config.full_clean()
    assert "quick_altitude_buttons" in (exc_info.value.error_dict or {})
    assert "must be integers" in str(exc_info.value)

    # Values over 7000 should fail validation
    config.quick_altitude_buttons = "2000,8000,3000"
    with pytest.raises(ValidationError) as exc_info:
        config.full_clean()
    assert "quick_altitude_buttons" in (exc_info.value.error_dict or {})
    assert "7000 feet or less" in str(exc_info.value)

    # Valid values should pass
    config.quick_altitude_buttons = "300,1000,2000,3000"
    config.full_clean()  # Should not raise
    config.save()
    config.refresh_from_db()
    assert config.quick_altitude_buttons == "300,1000,2000,3000"


# ---------------------------------------------------------------------------
# PWA icon backfill and logo-removal tests
# ---------------------------------------------------------------------------


def _make_tiny_png_bytes():
    """Return bytes for a minimal 10×10 RGBA PNG."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", (10, 10), color=(30, 100, 200, 255)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.django_db
class TestPwaIconBackfill:
    """Tests for the backfill logic that generates pwa-icon-club.png for
    pre-existing installations where a club logo exists but the PWA icon
    was never generated."""

    def setup_method(self):
        cache.delete("pwa_club_icon_url")

    def test_backfill_generates_pwa_icon_when_logo_exists_and_icon_missing(self):
        """When saving a SiteConfiguration without a logo change, if the PWA
        icon does not yet exist in storage, it should be generated and saved."""
        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.com",
            club_abbreviation="TC",
        )
        # Simulate a pre-existing logo (set directly in the DB so that
        # the next save sees the same logo name → is_new_logo=False → backfill branch).
        SiteConfiguration.objects.filter(pk=config.pk).update(
            club_logo="logos/fake_logo.png"
        )
        config.refresh_from_db()

        saved_files = {}

        def fake_save(name, content, **kwargs):
            saved_files[name] = content.read()
            return name

        logo_bytes = _make_tiny_png_bytes()
        # Patch club_logo.open() at the instance level so we can feed test bytes
        # without touching the real storage backend.
        ctx_manager = MagicMock()
        ctx_manager.__enter__ = lambda s: io.BytesIO(logo_bytes)
        ctx_manager.__exit__ = MagicMock(return_value=False)

        with (
            patch.object(config.club_logo, "open", return_value=ctx_manager),
            patch(
                "django.core.files.storage.default_storage.exists", return_value=False
            ),
            patch(
                "django.core.files.storage.default_storage.save", side_effect=fake_save
            ),
        ):
            config.save()

        assert (
            PWA_CLUB_ICON_NAME in saved_files
        ), "Backfill should save pwa-icon-club.png when logo exists but icon is missing"
        # Verify it's a valid 192×192 PNG
        from PIL import Image

        img = Image.open(io.BytesIO(saved_files[PWA_CLUB_ICON_NAME]))
        assert img.size == (192, 192)

    def test_backfill_does_not_overwrite_existing_pwa_icon(self):
        """When the PWA icon already exists in storage, the backfill should
        NOT overwrite it (no unnecessary network write)."""
        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.com",
            club_abbreviation="TC",
        )
        # Same pre-existing-logo setup so is_new_logo=False
        SiteConfiguration.objects.filter(pk=config.pk).update(
            club_logo="logos/fake_logo.png"
        )
        config.refresh_from_db()

        saved_files = {}

        def fake_save(name, content, **kwargs):
            saved_files[name] = content
            return name

        logo_bytes = _make_tiny_png_bytes()
        ctx_manager = MagicMock()
        ctx_manager.__enter__ = lambda s: io.BytesIO(logo_bytes)
        ctx_manager.__exit__ = MagicMock(return_value=False)

        with (
            patch.object(config.club_logo, "open", return_value=ctx_manager),
            patch(
                "django.core.files.storage.default_storage.exists", return_value=True
            ),
            patch(
                "django.core.files.storage.default_storage.save", side_effect=fake_save
            ),
        ):
            config.save()

        # PWA icon already existed → no save should be triggered for it
        assert (
            PWA_CLUB_ICON_NAME not in saved_files
        ), "Backfill should not overwrite an already-present pwa-icon-club.png"

    def test_logo_removal_deletes_pwa_icon_and_favicon(self):
        """When the club logo is cleared, pwa-icon-club.png and favicon.ico
        should be deleted from storage and the cache key invalidated."""
        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.com",
            club_abbreviation="TC",
        )
        # Simulate that a logo was previously set so is_new_logo=True on clear
        SiteConfiguration.objects.filter(pk=config.pk).update(club_logo="old_logo.png")
        config.refresh_from_db()

        deleted_files = []
        cache.set("pwa_club_icon_url", "http://example.com/old-icon.png", 300)

        def fake_delete(name):
            deleted_files.append(name)

        with (
            patch(
                "django.core.files.storage.default_storage.exists", return_value=True
            ),
            patch(
                "django.core.files.storage.default_storage.delete",
                side_effect=fake_delete,
            ),
        ):
            # Clear the logo
            config.club_logo = None
            config.save()

        assert "favicon.ico" in deleted_files
        assert PWA_CLUB_ICON_NAME in deleted_files
        # Cache key should have been cleared
        assert cache.get("pwa_club_icon_url") is None
