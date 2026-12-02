"""Tests for the MailingList model and API integration."""

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError

from logsheet.models import Glider
from members.models import Member, MemberTag, MemberTagAssignment, RoleMetadata
from siteconfig.models import (
    EmailAlias,
    MailingList,
    MailingListCriterion,
    MembershipStatus,
    SiteConfiguration,
)


@pytest.mark.django_db
class TestEmailAlias:
    def test_external_forward(self):
        alias = EmailAlias(name="admin", destination="inbox@example.com")
        alias.full_clean()
        alias.save()
        assert str(alias) == "admin"

    def test_list_name_collision(self):
        MailingList.objects.create(
            name="board", criteria=[MailingListCriterion.DIRECTOR]
        )
        with pytest.raises(ValidationError):
            EmailAlias(name="board", destination="inbox@example.com").full_clean()

    def test_new_list_cannot_shadow_alias(self):
        EmailAlias.objects.create(name="board", destination="inbox@example.com")
        with pytest.raises(ValidationError):
            MailingList(
                name="board", criteria=[MailingListCriterion.DIRECTOR]
            ).full_clean()
        with pytest.raises(ValidationError):
            MailingList(
                name="board-bounces", criteria=[MailingListCriterion.DIRECTOR]
            ).full_clean()

    def test_bounce_address_cannot_shadow_list(self):
        MailingList.objects.create(
            name="board-bounces", criteria=[MailingListCriterion.DIRECTOR]
        )
        with pytest.raises(ValidationError):
            EmailAlias(name="board", destination="inbox@example.com").full_clean()

    @pytest.mark.parametrize(
        "name",
        ["bad name", "UPPER", "bad@domain", "test-bounces", "a..b", "board+special"],
    )
    def test_rejects_invalid_names(self, name):
        with pytest.raises(ValidationError):
            EmailAlias(name=name, destination="inbox@example.com").full_clean()

    def test_rejects_club_domain_loop(self):
        SiteConfiguration.objects.create(
            club_name="Club", club_abbreviation="CLUB", domain_name="example.org"
        )
        with pytest.raises(ValidationError):
            EmailAlias(name="contact", destination="contact@example.org").full_clean()

    @pytest.mark.parametrize(
        "name",
        ["bad name", "UPPER", "bad@domain", "test-bounces", "a..b", "board+special"],
    )
    def test_mailing_list_rejects_invalid_alias_names(self, name):
        with pytest.raises(ValidationError):
            MailingList(
                name=name, criteria=[MailingListCriterion.DIRECTOR]
            ).full_clean()

    def test_mixed_case_bounce_name_is_reserved(self):
        with pytest.raises(ValidationError):
            MailingList(
                name="ADMIN-BOUNCES",
                criteria=[MailingListCriterion.DIRECTOR],
            ).full_clean()


@pytest.fixture
def membership_status(db):
    """Create an active membership status for testing."""
    status, _ = MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True, "sort_order": 10}
    )
    return status


@pytest.fixture
def inactive_status(db):
    """Create an inactive membership status for testing."""
    status, _ = MembershipStatus.objects.get_or_create(
        name="Inactive Member", defaults={"is_active": False, "sort_order": 100}
    )
    return status


@pytest.fixture
def active_member(membership_status):
    """Create an active member for testing."""
    return Member.objects.create(
        username="active_member",
        email="active@example.com",
        first_name="Active",
        last_name="Member",
        membership_status="Full Member",
        is_active=True,
    )


@pytest.fixture
def inactive_member(inactive_status):
    """Create an inactive member for testing.

    Note: is_active is automatically set to False by Member.save()
    based on the inactive membership status.
    """
    return Member.objects.create(
        username="inactive_member",
        email="inactive@example.com",
        first_name="Inactive",
        last_name="Member",
        membership_status="Inactive Member",
    )


@pytest.fixture
def instructor_member(membership_status):
    """Create an instructor member for testing."""
    return Member.objects.create(
        username="instructor",
        email="instructor@example.com",
        first_name="Instructor",
        last_name="Member",
        membership_status="Full Member",
        is_active=True,
        instructor=True,
    )


@pytest.fixture
def towpilot_member(membership_status):
    """Create a tow pilot member for testing."""
    return Member.objects.create(
        username="towpilot",
        email="towpilot@example.com",
        first_name="Tow",
        last_name="Pilot",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )


@pytest.fixture
def duty_officer_member(membership_status):
    """Create a duty officer member for testing."""
    return Member.objects.create(
        username="do",
        email="do@example.com",
        first_name="Duty",
        last_name="Officer",
        membership_status="Full Member",
        is_active=True,
        duty_officer=True,
    )


@pytest.fixture
def director_member(membership_status):
    """Create a director member for testing."""
    return Member.objects.create(
        username="director",
        email="director@example.com",
        first_name="Board",
        last_name="Director",
        membership_status="Full Member",
        is_active=True,
        director=True,
    )


@pytest.fixture
def private_glider_owner(membership_status):
    """Create a private glider owner for testing."""
    member = Member.objects.create(
        username="glider_owner",
        email="owner@example.com",
        first_name="Glider",
        last_name="Owner",
        membership_status="Full Member",
        is_active=True,
    )
    # Create a private glider and assign this member as owner
    glider = Glider.objects.create(
        n_number="N12345",
        competition_number="AB",
        model="ASW-20",
        club_owned=False,  # Private glider
        is_active=True,
    )
    glider.owners.add(member)
    return member


@pytest.mark.django_db
class TestMailingListModel:
    """Tests for the MailingList model."""

    def test_create_mailing_list(self):
        """Test creating a basic mailing list."""
        ml = MailingList.objects.create(
            name="members",
            description="All active members",
            is_active=True,
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        assert ml.name == "members"
        assert ml.is_active is True
        assert MailingListCriterion.ACTIVE_MEMBER in ml.criteria

    def test_unique_name_constraint(self):
        """Test that mailing list names must be unique."""
        MailingList.objects.create(
            name="test-list",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        with pytest.raises(IntegrityError):
            MailingList.objects.create(
                name="test-list",
                criteria=[MailingListCriterion.INSTRUCTOR],
            )

    def test_criteria_validation_valid(self):
        """Test that valid criteria pass validation."""
        ml = MailingList(
            name="valid-list",
            criteria=[MailingListCriterion.INSTRUCTOR, MailingListCriterion.TOWPILOT],
        )
        ml.full_clean()  # Should not raise

    def test_criteria_validation_invalid(self):
        """Test that invalid criteria codes fail validation."""
        ml = MailingList(
            name="invalid-list",
            criteria=["invalid_criterion", "another_invalid"],
        )
        with pytest.raises(ValidationError) as exc_info:
            ml.full_clean()
        assert "Invalid criteria codes" in str(exc_info.value)

    def test_criteria_display(self):
        """Test the get_criteria_display method."""
        ml = MailingList.objects.create(
            name="display-test",
            criteria=[MailingListCriterion.INSTRUCTOR, MailingListCriterion.DIRECTOR],
        )
        display = ml.get_criteria_display()
        assert "Instructor" in display
        assert "Director" in display

    def test_single_criteria_display(self):
        """Test get_criteria_display with single criterion."""
        ml = MailingList.objects.create(
            name="single-list",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        assert ml.get_criteria_display() == ["Active Member"]

    def test_str_representation(self):
        """Test string representation of MailingList."""
        ml = MailingList.objects.create(
            name="str-test",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        assert str(ml) == "str-test"

    def test_bypass_whitelist_default_false(self):
        """Test that bypass_whitelist defaults to False (Issue #492)."""
        ml = MailingList.objects.create(
            name="default-bypass",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        assert ml.bypass_whitelist is False

    def test_bypass_whitelist_can_be_enabled(self):
        """Test that bypass_whitelist can be set to True (Issue #492)."""
        ml = MailingList.objects.create(
            name="bypass-enabled",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
            bypass_whitelist=True,
        )
        assert ml.bypass_whitelist is True

    def test_bypass_whitelist_persists(self):
        """Test that bypass_whitelist value persists across save/load (Issue #492)."""
        ml = MailingList.objects.create(
            name="bypass-persist",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
            bypass_whitelist=True,
        )
        ml.refresh_from_db()
        assert ml.bypass_whitelist is True

        # Test updating to False
        ml.bypass_whitelist = False
        ml.save()
        ml.refresh_from_db()
        assert ml.bypass_whitelist is False


@pytest.mark.django_db
class TestMailingListSubscribers:
    """Tests for subscriber queries."""

    def test_active_member_criterion(self, active_member, inactive_member):
        """Test ACTIVE_MEMBER criterion includes only active members."""
        ml = MailingList.objects.create(
            name="members",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        subscribers = ml.get_subscribers()
        assert active_member in subscribers
        assert inactive_member not in subscribers

    def test_instructor_criterion(self, active_member, instructor_member):
        """Test INSTRUCTOR criterion includes only instructors."""
        ml = MailingList.objects.create(
            name="instructors",
            criteria=[MailingListCriterion.INSTRUCTOR],
        )
        subscribers = ml.get_subscribers()
        assert instructor_member in subscribers
        assert active_member not in subscribers

    def test_towpilot_criterion(self, active_member, towpilot_member):
        """Test TOWPILOT criterion includes only tow pilots."""
        ml = MailingList.objects.create(
            name="towpilots",
            criteria=[MailingListCriterion.TOWPILOT],
        )
        subscribers = ml.get_subscribers()
        assert towpilot_member in subscribers
        assert active_member not in subscribers

    def test_duty_officer_criterion(self, active_member, duty_officer_member):
        """Test DUTY_OFFICER criterion includes only duty officers."""
        ml = MailingList.objects.create(
            name="duty-officers",
            criteria=[MailingListCriterion.DUTY_OFFICER],
        )
        subscribers = ml.get_subscribers()
        assert duty_officer_member in subscribers
        assert active_member not in subscribers

    def test_director_criterion(self, active_member, director_member):
        """Test DIRECTOR criterion includes only directors."""
        ml = MailingList.objects.create(
            name="directors",
            criteria=[MailingListCriterion.DIRECTOR],
        )
        subscribers = ml.get_subscribers()
        assert director_member in subscribers
        assert active_member not in subscribers

    def test_private_glider_owner_criterion(self, active_member, private_glider_owner):
        """Test PRIVATE_GLIDER_OWNER criterion includes only private glider owners."""
        ml = MailingList.objects.create(
            name="private-owners",
            criteria=[MailingListCriterion.PRIVATE_GLIDER_OWNER],
        )
        subscribers = ml.get_subscribers()
        assert private_glider_owner in subscribers
        assert active_member not in subscribers

    def test_multiple_criteria_or_logic(
        self, active_member, instructor_member, towpilot_member
    ):
        """Test that multiple criteria use OR logic."""
        ml = MailingList.objects.create(
            name="operations",
            criteria=[MailingListCriterion.INSTRUCTOR, MailingListCriterion.TOWPILOT],
        )
        subscribers = ml.get_subscribers()
        # Both instructor and towpilot should be included (OR logic)
        assert instructor_member in subscribers
        assert towpilot_member in subscribers
        # Regular member should not be included
        assert active_member not in subscribers

    def test_get_subscriber_emails(self, instructor_member):
        """Test get_subscriber_emails returns email list."""
        ml = MailingList.objects.create(
            name="email-test",
            criteria=[MailingListCriterion.INSTRUCTOR],
        )
        emails = ml.get_subscriber_emails()
        assert "instructor@example.com" in emails

    def test_get_subscriber_count(self, instructor_member, towpilot_member):
        """Test get_subscriber_count returns correct count."""
        ml = MailingList.objects.create(
            name="count-test",
            criteria=[MailingListCriterion.INSTRUCTOR, MailingListCriterion.TOWPILOT],
        )
        assert ml.get_subscriber_count() == 2

    def test_empty_criteria_validation(self, active_member):
        """Test that empty criteria fails validation."""
        ml = MailingList(name="empty-list", criteria=[])
        with pytest.raises(ValidationError) as exc_info:
            ml.full_clean()
        assert "criterion" in str(exc_info.value).lower()

    def test_member_without_email_excluded(self, membership_status):
        """Test that members without email are excluded from subscriber lists and counts."""
        Member.objects.create(
            username="no_email",
            email="",  # No email
            first_name="No",
            last_name="Email",
            membership_status="Full Member",
            is_active=True,
            instructor=True,
        )
        ml = MailingList.objects.create(
            name="instructors",
            criteria=[MailingListCriterion.INSTRUCTOR],
        )
        emails = ml.get_subscriber_emails()
        assert "" not in emails
        # Verify count also excludes members without valid emails
        assert ml.get_subscriber_count() == 0

    def test_eligible_role_uses_group_membership(self, membership_status):
        group = Group.objects.create(name="Safety Coordinators")
        RoleMetadata.objects.create(
            group=group,
            key="safety_coordinators",
            display_name="Safety Coordinators",
            mailing_list_eligible=True,
        )
        member = Member.objects.create(
            username="role_member",
            email="role@example.com",
            membership_status="Full Member",
            is_active=True,
        )
        member.groups.add(group)
        unrelated = Member.objects.create(
            username="role_unrelated",
            email="unrelated@example.com",
            membership_status="Full Member",
            is_active=True,
        )

        mailing_list = MailingList.objects.create(
            name="role-list", criteria=["role:safety_coordinators"]
        )
        assert list(mailing_list.get_subscribers()) == [member]
        assert unrelated not in mailing_list.get_subscribers()

    def test_existing_role_selector_still_resolves_when_role_becomes_ineligible(
        self, membership_status
    ):
        group = Group.objects.create(name="Retired Mail Role")
        role = RoleMetadata.objects.create(
            group=group,
            key="retired_mail_role",
            display_name="Retired Mail Role",
            mailing_list_eligible=True,
        )
        member = Member.objects.create(
            username="retired_role_member",
            email="retired-role@example.com",
            membership_status="Full Member",
            is_active=True,
        )
        member.groups.add(group)
        mailing_list = MailingList.objects.create(
            name="retired-role-list", criteria=[f"role:{role.key}"]
        )

        role.mailing_list_eligible = False
        role.save(update_fields=["mailing_list_eligible"])
        mailing_list.refresh_from_db()

        assert list(mailing_list.get_subscribers()) == [member]
        mailing_list.full_clean()

    def test_new_list_cannot_select_ineligible_role(self, db):
        group = Group.objects.create(name="Not Mail Role")
        RoleMetadata.objects.create(
            group=group,
            key="not_mail_role",
            display_name="Not Mail Role",
            mailing_list_eligible=False,
        )
        mailing_list = MailingList(
            name="invalid-new-role-list", criteria=["role:not_mail_role"]
        )
        with pytest.raises(ValidationError):
            mailing_list.full_clean()

    def test_role_criteria_preserves_filters_and_or_deduplication(
        self, membership_status, inactive_status
    ):
        group = Group.objects.create(name="Eligible Role")
        RoleMetadata.objects.create(
            group=group,
            key="eligible_role",
            display_name="Eligible Role",
            mailing_list_eligible=True,
        )
        role_member = Member.objects.create(
            username="role_or_member",
            email="role-or@example.com",
            membership_status="Full Member",
            is_active=True,
        )
        role_member.groups.add(group)
        no_email = Member.objects.create(
            username="role_no_email",
            email="",
            membership_status="Full Member",
            is_active=True,
        )
        no_email.groups.add(group)
        inactive = Member.objects.create(
            username="role_inactive",
            email="inactive-role@example.com",
            membership_status="Inactive Member",
        )
        inactive.groups.add(group)

        mailing_list = MailingList.objects.create(
            name="role-or-list",
            criteria=["role:eligible_role", MailingListCriterion.ACTIVE_MEMBER],
        )
        assert list(mailing_list.get_subscribers()).count(role_member) == 1
        assert no_email not in mailing_list.get_subscribers()
        assert inactive not in mailing_list.get_subscribers()

    def test_role_and_tag_criteria_use_or_logic_without_duplicates(
        self, membership_status, inactive_status
    ):
        group = Group.objects.create(name="Tag Role")
        RoleMetadata.objects.create(
            group=group,
            key="tag_role",
            display_name="Tag Role",
            mailing_list_eligible=True,
        )
        tag = MemberTag.objects.create(key="event", display_label="Event")
        role_member = Member.objects.create(
            username="role_and_tag",
            email="role-and-tag@example.com",
            membership_status="Full Member",
            is_active=True,
        )
        role_member.groups.add(group)
        MemberTagAssignment.objects.create(tag=tag, member=role_member)
        tag_member = Member.objects.create(
            username="tag_only",
            email="tag-only@example.com",
            membership_status="Full Member",
            is_active=True,
        )
        MemberTagAssignment.objects.create(tag=tag, member=tag_member)
        no_email = Member.objects.create(
            username="tag_no_email",
            email="",
            membership_status="Full Member",
            is_active=True,
        )
        MemberTagAssignment.objects.create(tag=tag, member=no_email)
        inactive = Member.objects.create(
            username="tag_inactive",
            email="tag-inactive@example.com",
            membership_status="Inactive Member",
        )
        MemberTagAssignment.objects.create(tag=tag, member=inactive)

        mailing_list = MailingList.objects.create(
            name="role-and-tag-list",
            criteria=["role:tag_role", "tag:event"],
        )
        assert list(mailing_list.get_subscribers()) == [role_member, tag_member]

    def test_inactive_tag_selector_remains_effective_and_labeled(self, active_member):
        from siteconfig.admin import MailingListAdminForm

        tag = MemberTag.objects.create(
            key="retired", display_label="Retired Event", is_active=True
        )
        MemberTagAssignment.objects.create(tag=tag, member=active_member)
        mailing_list = MailingList.objects.create(
            name="retired-tag-list", criteria=["tag:retired"]
        )
        tag.is_active = False
        tag.save(update_fields=["is_active"])
        mailing_list.refresh_from_db()
        assert list(mailing_list.get_subscribers()) == [active_member]
        assert "inactive tag" in str(mailing_list.get_criteria_display()[0])
        form = MailingListAdminForm(instance=mailing_list)
        assert any(
            value == "tag:retired" and "inactive tag" in label
            for value, label in form.fields["criteria_select"].choices
        )
        form_data = {
            "name": mailing_list.name,
            "description": mailing_list.description,
            "is_active": True,
            "sort_order": mailing_list.sort_order,
            "criteria_select": ["tag:retired"],
        }
        assert MailingListAdminForm(data=form_data, instance=mailing_list).is_valid()

    @pytest.mark.django_db(transaction=True)
    def test_tag_deletion_is_guarded_until_selector_removed(self):
        tag = MemberTag.objects.create(key="protected", display_label="Protected")
        mailing_list = MailingList.objects.create(
            name="protected-tag-list", criteria=["tag:protected"]
        )
        with pytest.raises(ValidationError, match="mailing list uses it"):
            MemberTag.objects.filter(pk=tag.pk).delete()
        mailing_list.criteria = [MailingListCriterion.ACTIVE_MEMBER]
        mailing_list.save(update_fields=["criteria"])
        tag.delete()

    @pytest.mark.django_db(transaction=True)
    def test_role_metadata_deletion_is_guarded_until_selector_removed(self):
        group = Group.objects.create(name="Protected Mail Role")
        role = RoleMetadata.objects.create(
            group=group,
            key="protected_mail_role",
            display_name="Protected Mail Role",
            mailing_list_eligible=True,
        )
        mailing_list = MailingList.objects.create(
            name="protected-role-list", criteria=[f"role:{role.key}"]
        )

        with pytest.raises(ValidationError, match="mailing list uses it"):
            role.delete()

        mailing_list.criteria = [MailingListCriterion.ACTIVE_MEMBER]
        mailing_list.save(update_fields=["criteria"])
        role.delete()

    @pytest.mark.django_db(transaction=True)
    def test_role_metadata_queryset_deletion_is_guarded(self):
        group = Group.objects.create(name="Queryset Protected Mail Role")
        role = RoleMetadata.objects.create(
            group=group,
            key="queryset_protected_mail_role",
            display_name="Queryset Protected Mail Role",
            mailing_list_eligible=True,
        )
        MailingList.objects.create(
            name="queryset-protected-role-list", criteria=[f"role:{role.key}"]
        )

        with pytest.raises(ValidationError, match="mailing list uses it"):
            RoleMetadata.objects.filter(pk=role.pk).delete()

    @pytest.mark.django_db(transaction=True)
    def test_role_group_deletion_is_guarded_until_selector_removed(self):
        group = Group.objects.create(name="Cascading Protected Mail Role")
        role = RoleMetadata.objects.create(
            group=group,
            key="cascading_protected_mail_role",
            display_name="Cascading Protected Mail Role",
            mailing_list_eligible=True,
        )
        mailing_list = MailingList.objects.create(
            name="cascading-protected-role-list", criteria=[f"role:{role.key}"]
        )

        with pytest.raises(ValidationError, match="mailing list uses it"):
            group.delete()

        mailing_list.criteria = [MailingListCriterion.ACTIVE_MEMBER]
        mailing_list.save(update_fields=["criteria"])
        group.delete()

    def test_tag_assignment_does_not_grant_group_permissions(self, active_member):
        group = Group.objects.create(name="Permission Group")
        tag = MemberTag.objects.create(key="labels-only", display_label="Labels only")
        MemberTagAssignment.objects.create(tag=tag, member=active_member)
        assert not active_member.groups.filter(pk=group.pk).exists()


@pytest.mark.django_db
class TestMailingListOrdering:
    """Tests for mailing list ordering."""

    def test_ordering_by_sort_order_then_name(self):
        """Test that mailing lists are ordered by sort_order then name."""
        ml_c = MailingList.objects.create(
            name="charlie",
            sort_order=30,
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        ml_a = MailingList.objects.create(
            name="alpha",
            sort_order=10,
            criteria=[MailingListCriterion.INSTRUCTOR],
        )
        ml_b = MailingList.objects.create(
            name="bravo",
            sort_order=20,
            criteria=[MailingListCriterion.TOWPILOT],
        )

        lists = list(MailingList.objects.all())
        assert lists[0] == ml_a
        assert lists[1] == ml_b
        assert lists[2] == ml_c

    def test_same_sort_order_ordered_by_name(self):
        """Test that lists with same sort_order are ordered by name."""
        ml_z = MailingList.objects.create(
            name="zulu",
            sort_order=10,
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        ml_a = MailingList.objects.create(
            name="alpha",
            sort_order=10,
            criteria=[MailingListCriterion.INSTRUCTOR],
        )

        lists = list(MailingList.objects.all())
        assert lists[0] == ml_a
        assert lists[1] == ml_z


# Additional fixtures for remaining criteria
@pytest.fixture
def secretary_member(membership_status):
    """Create a secretary member for testing."""
    return Member.objects.create(
        username="secretary",
        email="secretary@example.com",
        first_name="Club",
        last_name="Secretary",
        membership_status="Full Member",
        is_active=True,
        secretary=True,
    )


@pytest.fixture
def treasurer_member(membership_status):
    """Create a treasurer member for testing."""
    return Member.objects.create(
        username="treasurer",
        email="treasurer@example.com",
        first_name="Club",
        last_name="Treasurer",
        membership_status="Full Member",
        is_active=True,
        treasurer=True,
    )


@pytest.fixture
def webmaster_member(membership_status):
    """Create a webmaster member for testing."""
    return Member.objects.create(
        username="webmaster",
        email="webmaster@example.com",
        first_name="Club",
        last_name="Webmaster",
        membership_status="Full Member",
        is_active=True,
        webmaster=True,
    )


@pytest.fixture
def member_manager_member(membership_status):
    """Create a member manager member for testing."""
    return Member.objects.create(
        username="membermanager",
        email="membermanager@example.com",
        first_name="Member",
        last_name="Manager",
        membership_status="Full Member",
        is_active=True,
        member_manager=True,
    )


@pytest.fixture
def rostermeister_member(membership_status):
    """Create a rostermeister member for testing."""
    return Member.objects.create(
        username="rostermeister",
        email="rostermeister@example.com",
        first_name="Roster",
        last_name="Meister",
        membership_status="Full Member",
        is_active=True,
        rostermeister=True,
    )


@pytest.fixture
def ado_member(membership_status):
    """Create an assistant duty officer member for testing."""
    return Member.objects.create(
        username="ado",
        email="ado@example.com",
        first_name="Assistant",
        last_name="DutyOfficer",
        membership_status="Full Member",
        is_active=True,
        assistant_duty_officer=True,
    )


@pytest.mark.django_db
class TestAdditionalCriteria:
    """Tests for additional criteria types."""

    def test_secretary_criterion(self, active_member, secretary_member):
        """Test SECRETARY criterion includes only secretaries."""
        ml = MailingList.objects.create(
            name="secretary-list",
            criteria=[MailingListCriterion.SECRETARY],
        )
        subscribers = ml.get_subscribers()
        assert secretary_member in subscribers
        assert active_member not in subscribers

    def test_treasurer_criterion(self, active_member, treasurer_member):
        """Test TREASURER criterion includes only treasurers."""
        ml = MailingList.objects.create(
            name="treasurer-list",
            criteria=[MailingListCriterion.TREASURER],
        )
        subscribers = ml.get_subscribers()
        assert treasurer_member in subscribers
        assert active_member not in subscribers

    def test_webmaster_criterion(self, active_member, webmaster_member):
        """Test WEBMASTER criterion includes only webmasters."""
        ml = MailingList.objects.create(
            name="webmaster-list",
            criteria=[MailingListCriterion.WEBMASTER],
        )
        subscribers = ml.get_subscribers()
        assert webmaster_member in subscribers
        assert active_member not in subscribers

    def test_member_manager_criterion(self, active_member, member_manager_member):
        """Test MEMBER_MANAGER criterion includes only member managers."""
        ml = MailingList.objects.create(
            name="member-manager-list",
            criteria=[MailingListCriterion.MEMBER_MANAGER],
        )
        subscribers = ml.get_subscribers()
        assert member_manager_member in subscribers
        assert active_member not in subscribers

    def test_rostermeister_criterion(self, active_member, rostermeister_member):
        """Test ROSTERMEISTER criterion includes only rostermeisters."""
        ml = MailingList.objects.create(
            name="rostermeister-list",
            criteria=[MailingListCriterion.ROSTERMEISTER],
        )
        subscribers = ml.get_subscribers()
        assert rostermeister_member in subscribers
        assert active_member not in subscribers

    def test_assistant_duty_officer_criterion(self, active_member, ado_member):
        """Test ASSISTANT_DUTY_OFFICER criterion includes only ADOs."""
        ml = MailingList.objects.create(
            name="ado-list",
            criteria=[MailingListCriterion.ASSISTANT_DUTY_OFFICER],
        )
        subscribers = ml.get_subscribers()
        assert ado_member in subscribers
        assert active_member not in subscribers

    def test_inactive_private_glider_not_included(
        self, active_member, membership_status
    ):
        """Test that owners of inactive private gliders are not included."""
        # Create a member who owns an inactive glider
        owner = Member.objects.create(
            username="inactive_glider_owner",
            email="inactive_owner@example.com",
            first_name="Inactive",
            last_name="GliderOwner",
            membership_status="Full Member",
            is_active=True,
        )
        glider = Glider.objects.create(
            n_number="N99999",
            competition_number="ZZ",
            model="Blanik",
            club_owned=False,
            is_active=False,  # Inactive glider
        )
        glider.owners.add(owner)

        ml = MailingList.objects.create(
            name="private-owners-test",
            criteria=[MailingListCriterion.PRIVATE_GLIDER_OWNER],
        )
        subscribers = ml.get_subscribers()
        # Owner of inactive glider should NOT be in list
        assert owner not in subscribers


@pytest.mark.django_db
class TestMailingListAdminForm:
    """Tests for the MailingListAdminForm."""

    def test_form_save_copies_criteria_to_json_field(self):
        """Test that form save copies criteria_select to criteria JSONField."""
        from siteconfig.admin import MailingListAdminForm

        form_data = {
            "name": "test-form",
            "description": "Test list",
            "is_active": True,
            "sort_order": 10,
            # TOWPILOT and ACTIVE_MEMBER are plain criteria (not hidden legacy
            # role flags), so they are always available as form choices.
            "criteria_select": [
                MailingListCriterion.TOWPILOT,
                MailingListCriterion.ACTIVE_MEMBER,
            ],
        }
        form = MailingListAdminForm(data=form_data)
        assert form.is_valid(), form.errors
        instance = form.save()
        assert MailingListCriterion.TOWPILOT in instance.criteria
        assert MailingListCriterion.ACTIVE_MEMBER in instance.criteria

    def test_form_loads_existing_criteria(self, membership_status):
        """Test that form pre-populates criteria_select from existing instance."""
        from siteconfig.admin import MailingListAdminForm

        ml = MailingList.objects.create(
            name="existing-list",
            criteria=[MailingListCriterion.DIRECTOR, MailingListCriterion.SECRETARY],
        )
        form = MailingListAdminForm(instance=ml)
        initial = form.fields["criteria_select"].initial
        assert MailingListCriterion.DIRECTOR in initial
        assert MailingListCriterion.SECRETARY in initial

    def test_form_validates_criteria_via_full_clean(self):
        """Test that form save calls full_clean to validate criteria."""
        from siteconfig.admin import MailingListAdminForm

        # Create form with valid data first
        form_data = {
            "name": "validation-test",
            "description": "Test list",
            "is_active": True,
            "sort_order": 10,
            "criteria_select": [MailingListCriterion.ACTIVE_MEMBER],
        }
        form = MailingListAdminForm(data=form_data)
        assert form.is_valid()
        # Save should succeed with valid criteria
        instance = form.save()
        assert instance.pk is not None

    def test_form_empty_criteria_requires_validation_override(self):
        """Test that empty criteria fails validation during is_valid().

        Empty criteria is rejected by the model's clean() method, which runs
        during form validation. This prevents creating mailing lists with
        no subscribers.
        """
        from siteconfig.admin import MailingListAdminForm

        form_data = {
            "name": "empty-criteria",
            "description": "No criteria",
            "is_active": True,
            "sort_order": 10,
            "criteria_select": [],
        }
        form = MailingListAdminForm(data=form_data)
        # Form validation should fail due to empty criteria
        assert not form.is_valid()
        assert "__all__" in form.errors
        assert "criterion" in form.errors["__all__"][0].lower()

    def test_role_choices_use_display_name_and_preserve_stale_selection(self, db):
        from siteconfig.admin import MailingListAdminForm

        group = Group.objects.create(name="Mail Role")
        RoleMetadata.objects.create(
            group=group,
            key="mail_role",
            display_name="Mail Role Display",
            mailing_list_eligible=True,
        )
        mailing_list = MailingList.objects.create(
            name="role-admin-list", criteria=[MailingListCriterion.ACTIVE_MEMBER]
        )
        MailingList.objects.filter(pk=mailing_list.pk).update(
            criteria=["role:old_role"]
        )
        mailing_list.refresh_from_db()
        form = MailingListAdminForm(instance=mailing_list)
        choices = dict(form.fields["criteria_select"].choices)
        assert choices["role:mail_role"] == "Mail Role Display"
        stale_label = choices["role:old_role"].lower()
        assert "stale" in stale_label and "role metadata" in stale_label

    def test_canonical_role_choices_use_singular_audience_labels(self, db):
        from siteconfig.admin import MailingListAdminForm

        group, _ = Group.objects.get_or_create(name="Webmasters")
        role, _ = RoleMetadata.objects.get_or_create(
            group=group,
            defaults={
                "key": "webmasters",
                "display_name": "Webmasters",
                "mailing_list_eligible": True,
            },
        )
        mailing_list = MailingList.objects.create(
            name="singular-role-labels", criteria=[MailingListCriterion.ACTIVE_MEMBER]
        )

        form = MailingListAdminForm(instance=mailing_list)

        assert (
            dict(form.fields["criteria_select"].choices)[f"role:{role.key}"]
            == "Webmaster"
        )

    def test_canonical_role_hides_duplicate_legacy_criterion_and_preserves_saved_one(
        self, db
    ):
        from siteconfig.admin import MailingListAdminForm

        group, _ = Group.objects.get_or_create(name="Webmasters")
        RoleMetadata.objects.get_or_create(
            group=group,
            defaults={
                "key": "webmasters",
                "display_name": "Webmasters",
                "mailing_list_eligible": True,
            },
        )
        new_form = MailingListAdminForm()
        new_choices = dict(new_form.fields["criteria_select"].choices)
        assert "role:webmasters" in new_choices
        assert MailingListCriterion.WEBMASTER not in new_choices

        mailing_list = MailingList.objects.create(
            name="legacy-webmaster-list", criteria=[MailingListCriterion.WEBMASTER]
        )

        form = MailingListAdminForm(instance=mailing_list)
        choices = dict(form.fields["criteria_select"].choices)

        assert "role:webmasters" in choices
        assert MailingListCriterion.WEBMASTER in choices
        assert choices[MailingListCriterion.WEBMASTER] == "Webmaster"
        assert form.fields["criteria_select"].initial == [
            MailingListCriterion.WEBMASTER
        ]

        form = MailingListAdminForm(
            instance=mailing_list,
            data={
                "name": mailing_list.name,
                "description": mailing_list.description,
                "is_active": mailing_list.is_active,
                "sort_order": mailing_list.sort_order,
                "criteria_select": [MailingListCriterion.WEBMASTER],
            },
        )
        assert form.is_valid(), form.errors
        assert form.save().criteria == [MailingListCriterion.WEBMASTER]

    def test_ineligible_existing_role_is_labeled_and_saveable(self, db):
        from siteconfig.admin import MailingListAdminForm

        group = Group.objects.create(name="Former Mail Role")
        role = RoleMetadata.objects.create(
            group=group,
            key="former_mail_role",
            display_name="Former Mail Role",
            mailing_list_eligible=True,
        )
        mailing_list = MailingList.objects.create(
            name="former-role-admin-list", criteria=[f"role:{role.key}"]
        )
        role.mailing_list_eligible = False
        role.save(update_fields=["mailing_list_eligible"])

        form = MailingListAdminForm(
            instance=mailing_list,
            data={
                "name": mailing_list.name,
                "description": mailing_list.description,
                "is_active": mailing_list.is_active,
                "sort_order": mailing_list.sort_order,
                "criteria_select": [f"role:{role.key}"],
            },
        )
        assert form.is_valid(), form.errors
        label = dict(form.fields["criteria_select"].choices)[f"role:{role.key}"]
        assert "Former Mail Role" in label
        assert "stale/ineligible" in label
        form.save()

    def test_missing_role_metadata_is_labeled_and_removable(self, db):
        from siteconfig.admin import MailingListAdminForm

        mailing_list = MailingList.objects.create(
            name="missing-role-admin-list",
            criteria=[MailingListCriterion.ACTIVE_MEMBER],
        )
        MailingList.objects.filter(pk=mailing_list.pk).update(
            criteria=["role:missing_mail_role"]
        )
        mailing_list.refresh_from_db()

        form = MailingListAdminForm(instance=mailing_list)
        choices = dict(form.fields["criteria_select"].choices)
        assert "stale/missing" in choices["role:missing_mail_role"].lower()

        # The stale value remains a valid submitted choice, so an admin can
        # leave it unchanged or remove it without losing the saved selector.
        form = MailingListAdminForm(
            instance=mailing_list,
            data={
                "name": mailing_list.name,
                "description": mailing_list.description,
                "is_active": mailing_list.is_active,
                "sort_order": mailing_list.sort_order,
                "criteria_select": ["role:missing_mail_role"],
            },
        )
        assert form.is_valid(), form.errors

    def test_ineligible_role_selector_is_rejected_for_new_list(self, db):
        group = Group.objects.create(name="Not Mail Role")
        RoleMetadata.objects.create(
            group=group,
            key="not_mail_role",
            display_name="Not Mail Role",
            mailing_list_eligible=False,
        )
        mailing_list = MailingList(
            name="invalid-role-list", criteria=["role:not_mail_role"]
        )
        with pytest.raises(ValidationError):
            mailing_list.full_clean()
