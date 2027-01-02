import pytest
from django.core import mail
from django.test import override_settings
from django.urls import reverse

from members.models import Member
from utils.email_testing import email_text


@pytest.mark.django_db
def test_password_reset_sends_email(client):
    Member.objects.create_user(
        username="piet",
        email="piet@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )

    response = client.post(reverse("password_reset"), {"email": "piet@example.com"})

    assert response.status_code == 302  # Redirect to "password_reset_done"
    assert len(mail.outbox) == 1
    assert "Password reset" in mail.outbox[0].subject
    assert "/reset/" in mail.outbox[0].body


@pytest.mark.django_db
def test_password_reset_with_unknown_email_does_not_send(client):
    response = client.post(reverse("password_reset"), {"email": "ghost@example.com"})
    assert response.status_code == 302
    assert len(mail.outbox) == 0  # Silent fail, don't reveal user existence


@pytest.mark.django_db
def test_password_reset_sends_email_for_user_with_unusable_password(client):
    member = Member.objects.create_user(
        username="oauthonly",
        email="oauthonly@example.com",
        password="initialpassword",
        membership_status="Full Member",
    )
    member.set_unusable_password()
    member.save(update_fields=["password"])

    response = client.post(
        reverse("password_reset"),
        {"email": "oauthonly@example.com"},
    )

    assert response.status_code == 302
    assert len(mail.outbox) == 1
    assert "Password reset" in mail.outbox[0].subject


@pytest.mark.django_db
def test_password_reset_uses_canonical_url(client):
    """Test that password reset emails use canonical URL from SiteConfiguration.

    Issue #612: Ensures password reset emails use canonical domain (skylinesoaring.org)
    instead of alternate domains (manage2soar.com), preventing password manager
    domain mismatch issues.
    """
    from siteconfig.models import SiteConfiguration

    # Create or update SiteConfiguration with canonical URL
    config = SiteConfiguration.objects.first()
    if not config:
        config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            club_abbreviation="TSC",
            domain_name="test.example.com",
        )
    config.canonical_url = "https://www.skylinesoaring.org"
    config.save()

    # Create test user
    Member.objects.create_user(
        username="testuser",
        email="testuser@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )

    # Request password reset
    response = client.post(reverse("password_reset"), {"email": "testuser@example.com"})

    assert response.status_code == 302
    assert len(mail.outbox) == 1

    # Verify that canonical URL is used in the password reset link
    # Check for the complete URL pattern (protocol + domain + path) to avoid
    # "incomplete URL substring sanitization" security warning (CodeQL)
    email_body = mail.outbox[0].body
    assert (
        "https://www.skylinesoaring.org/reset/" in email_body
    ), "Password reset email should use canonical URL from SiteConfiguration"

    # Verify HTML part also uses canonical URL (if present)
    if hasattr(mail.outbox[0], "alternatives") and mail.outbox[0].alternatives:
        html_body = email_text(mail.outbox[0].alternatives[0][0])
        assert "https://www.skylinesoaring.org/reset/" in html_body


@pytest.mark.django_db
@override_settings(SITE_URL="https://deployment.example.com")
def test_password_reset_uses_deployment_site_url_when_canonical_url_is_blank(client):
    """Reset links use deployment SITE_URL when no DB override is configured."""
    from siteconfig.models import SiteConfiguration

    config = SiteConfiguration.objects.first()
    if not config:
        config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            club_abbreviation="TSC",
            domain_name="test.example.com",
        )
    config.canonical_url = ""
    config.save(update_fields=["canonical_url"])

    Member.objects.create_user(
        username="deploymentuser",
        email="deploymentuser@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )

    response = client.post(
        reverse("password_reset"),
        {"email": "deploymentuser@example.com"},
    )

    assert response.status_code == 302
    assert len(mail.outbox) == 1

    # Verify that deployment SITE_URL is used in the password reset link
    email_body = mail.outbox[0].body
    assert (
        "https://deployment.example.com/reset/" in email_body
    ), "Password reset email should use deployment SITE_URL when canonical_url is blank"

    # Verify HTML part also uses deployment SITE_URL (if present)
    if hasattr(mail.outbox[0], "alternatives") and mail.outbox[0].alternatives:
        html_body = email_text(mail.outbox[0].alternatives[0][0])
        assert "https://deployment.example.com/reset/" in html_body


@pytest.mark.django_db
@override_settings(
    EMAIL_DEV_MODE=True,
    EMAIL_DEV_MODE_REDIRECT_TO="dev1@example.com,dev2@example.com",
)
def test_password_reset_bypasses_dev_mode_recipients(client):
    Member.objects.create_user(
        username="devmodeuser",
        email="realmember@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )

    response = client.post(
        reverse("password_reset"),
        {"email": "realmember@example.com"},
    )

    assert response.status_code == 302
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["realmember@example.com"]
    assert "[DEV MODE]" not in mail.outbox[0].subject
