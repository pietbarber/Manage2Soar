"""The plain-text part of a password-reset e-mail is plain text (issue #1393).

Both senders are covered: the "Forgot your password?" page and the
``send_password_reset`` command.
"""

import re
from io import StringIO

import pytest
from django.core import mail
from django.core.mail.backends import locmem
from django.core.management import call_command
from django.urls import resolve, reverse

from members.management.commands import send_password_reset
from members.models import Member
from siteconfig.models import SiteConfiguration

LINK = re.compile(r"https://club\.example\.org/reset/[^\s\"<]+")


class OutboxBackend(locmem.EmailBackend):
    """Collects messages in ``mail.outbox`` under a path the command does not
    recognise as Django's in-memory backend, which it refuses to send with."""


@pytest.fixture
def member(db):
    return Member.objects.create_user(
        username="plain.text",
        email="plain@example.com",
        password="oldpassword",
        membership_status="Full Member",
    )


@pytest.fixture(autouse=True)
def canonical_site(db):
    config = SiteConfiguration.objects.first()
    if not config:
        config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            club_abbreviation="TSC",
            domain_name="test.example.com",
        )
    config.canonical_url = "https://club.example.org"
    config.save()


def _from_the_web_page(client, settings):
    client.post(reverse("password_reset"), {"email": "plain@example.com"})
    return mail.outbox[-1]


def _from_the_command(client, settings):
    settings.EMAIL_BACKEND = f"{__name__}.OutboxBackend"
    settings.EMAIL_DEV_MODE = False
    call_command(
        "send_password_reset", "plain@example.com", stdout=StringIO(), stderr=StringIO()
    )
    return mail.outbox[-1]


SENDERS = [_from_the_web_page, _from_the_command]
sender_ids = pytest.mark.parametrize(
    "send", SENDERS, ids=lambda send: send.__name__.strip("_")
)


@sender_ids
def test_the_plain_text_part_has_no_markup(client, settings, member, send):
    message = send(client, settings)

    assert "<" not in message.body
    assert "{%" not in message.body
    assert message.body.startswith("Password Reset Request")
    assert "Your Username: plain.text" in message.body


@sender_ids
def test_both_parts_carry_the_same_working_link(client, settings, member, send):
    message = send(client, settings)

    assert len(message.alternatives) == 1
    html, mimetype = message.alternatives[0]
    assert mimetype == "text/html"
    assert "<html" in html
    text_links = LINK.findall(message.body)
    assert len(text_links) == 1
    assert text_links[0] in LINK.findall(html)

    page = client.get(text_links[0].removeprefix("https://club.example.org"))
    assert page.status_code == 302
    assert page.url.endswith("/set-password/")


@sender_ids
def test_the_plain_text_part_is_not_html_escaped(client, settings, member, send):
    """A username with an apostrophe reads as written, not as ``&#x27;``."""
    Member.objects.filter(pk=member.pk).update(username="o'brien")

    message = send(client, settings)

    assert "Your Username: o'brien\n" in message.body
    assert "o&#x27;brien" in message.alternatives[0][0]


def test_the_command_names_the_templates_the_web_page_uses():
    """``send_password_reset`` promises the same message as the web page."""
    named = getattr(resolve(reverse("password_reset")).func, "view_initkwargs")

    assert named == {
        "email_template_name": send_password_reset.TEXT_TEMPLATE,
        "html_email_template_name": send_password_reset.HTML_TEMPLATE,
        "subject_template_name": send_password_reset.SUBJECT_TEMPLATE,
    }
    assert send_password_reset.TEXT_TEMPLATE != send_password_reset.HTML_TEMPLATE
