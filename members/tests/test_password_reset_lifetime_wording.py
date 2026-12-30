"""The reset pages and e-mails state the link lifetime the site enforces
(issue #1336)."""

import pytest
from django.conf import settings
from django.core import mail
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse

from members.models import Member
from members.templatetags.member_extras import password_reset_lifetime

ONE_DAY = 60 * 60 * 24


@pytest.fixture
def member(db):
    return Member.objects.create_user(
        username="lifetime",
        email="lifetime@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )


def _request_form(client):
    return client.get(reverse("password_reset")).content.decode()


def _done_page(client):
    return client.get(reverse("password_reset_done")).content.decode()


def _invalid_link_page(client):
    url = reverse("password_reset_confirm", kwargs={"uidb64": "MQ", "token": "x-y"})
    return client.get(url).content.decode()


def _html_email(client):
    client.post(reverse("password_reset"), {"email": "lifetime@example.com"})
    message = mail.outbox[-1]
    return message.alternatives[0][0]


def _text_email(client):
    return render_to_string(
        "registration/password_reset_email.txt",
        {
            "user": Member.objects.get(username="lifetime"),
            "protocol": "https",
            "domain": "example.com",
            "uid": "MQ",
            "token": "x-y",
        },
    )


PAGES = [_request_form, _done_page, _invalid_link_page, _html_email, _text_email]


def test_the_site_uses_the_three_day_default():
    """The wording below is derived from this setting; nothing overrides it."""
    assert settings.PASSWORD_RESET_TIMEOUT == 3 * ONE_DAY


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.__name__.strip("_"))
def test_each_page_states_the_enforced_lifetime(client, member, page):
    text = page(client)

    assert "3 days" in text
    assert "24 hours" not in text


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.__name__.strip("_"))
def test_each_page_follows_a_changed_setting(client, member, page):
    with override_settings(PASSWORD_RESET_TIMEOUT=ONE_DAY):
        text = page(client)

    assert "24 hours" in text
    assert "3 days" not in text


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (3 * ONE_DAY, "3 days"),
        (2 * ONE_DAY, "2 days"),
        (ONE_DAY, "24 hours"),
        (36 * 3600, "36 hours"),
        (3600, "1 hour"),
        (1800, "1 hour"),
        (90 * 60, "2 hours"),
    ],
)
def test_lifetime_wording(seconds, expected):
    with override_settings(PASSWORD_RESET_TIMEOUT=seconds):
        assert password_reset_lifetime() == expected
