"""
Tests for logsheet.utils.finalization_email
"""

from datetime import date, time, timedelta
from unittest.mock import patch

import pytest
from django.test import SimpleTestCase, override_settings

from logsheet.models import (
    Airfield,
    Glider,
    Logsheet,
    LogsheetCloseout,
    MaintenanceIssue,
)
from logsheet.utils.finalization_email import (
    _get_from_email,
    _normalize_members_alias_domain,
    get_finalization_email_context,
    html_to_text_preserve_links,
    sanitize_closeout_html_for_email,
    send_finalization_summary_email,
)
from members.models import Member
from siteconfig.models import (
    MailingList,
    MailingListCriterion,
    MembershipStatus,
    SiteConfiguration,
)
from utils.url_helpers import get_canonical_url

# ---------------------------------------------------------------------------
# sanitize_closeout_html_for_email
# ---------------------------------------------------------------------------


class TestSanitizeCloseoutHtml(SimpleTestCase):
    def test_empty_string_returns_empty(self):
        assert sanitize_closeout_html_for_email("") == ""

    def test_none_returns_none(self):
        assert sanitize_closeout_html_for_email(None) is None

    def test_plain_html_unchanged(self):
        html = "<p>All good today. No issues.</p>"
        assert sanitize_closeout_html_for_email(html) == html

    def test_youtube_iframe_replaced_with_thumbnail_link(self):
        html = (
            "<p>Watch the video:</p>"
            '<iframe width="560" height="315" '
            'src="https://www.youtube.com/embed/dQw4w9WgXcQ" '
            'frameborder="0"></iframe>'
        )
        result = sanitize_closeout_html_for_email(html)
        assert "<iframe" not in result
        assert "dQw4w9WgXcQ" in result
        assert "youtube.com/watch" in result
        assert "img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg" in result
        assert "Watch on YouTube" in result

    def test_youtube_nocookie_iframe_replaced(self):
        html = (
            '<iframe src="https://www.youtube-nocookie.com/embed/abc123">' "</iframe>"
        )
        result = sanitize_closeout_html_for_email(html)
        assert "<iframe" not in result
        assert "abc123" in result

    def test_google_docs_pdf_viewer_replaced(self):
        pdf_url = "https://example.com/document.pdf"
        html = (
            f'<iframe src="https://docs.google.com/viewer?url={pdf_url}&embedded=true">'
            "</iframe>"
        )
        result = sanitize_closeout_html_for_email(html)
        assert "<iframe" not in result
        assert pdf_url in result
        assert "View PDF" in result

    def test_bare_pdf_embed_replaced(self):
        html = '<embed src="/media/uploads/manual.pdf" type="application/pdf">'
        result = sanitize_closeout_html_for_email(html)
        assert "<embed" not in result
        assert "/media/uploads/manual.pdf" in result
        assert "View PDF" in result

    def test_pdf_embed_with_query_string_is_replaced(self):
        html = (
            '<embed src="/media/uploads/manual.pdf?version=1" type="application/pdf">'
        )
        result = sanitize_closeout_html_for_email(html)
        assert "<embed" not in result
        assert "/media/uploads/manual.pdf?version=1" in result
        assert "View PDF" in result

    def test_pdf_embed_with_fragment_is_replaced(self):
        html = '<object data="/media/uploads/manual.pdf#page=2"></object>'
        result = sanitize_closeout_html_for_email(html)
        assert "<object" not in result
        assert "/media/uploads/manual.pdf#page=2" in result
        assert "View PDF" in result

    def test_mixed_youtube_and_pdf_in_same_content(self):
        html = (
            "<p>Video below</p>"
            '<iframe src="https://www.youtube.com/embed/testVideoId"></iframe>'
            "<p>And a doc</p>"
            '<embed src="/media/report.pdf">'
        )
        result = sanitize_closeout_html_for_email(html)
        assert "<iframe" not in result
        assert "<embed" not in result
        assert "testVideoId" in result
        assert "/media/report.pdf" in result

    def test_untrusted_img_source_is_removed(self):
        html = '<p>Test<img src="https://evil.example.com/tracker.png" alt="x"></p>'
        result = sanitize_closeout_html_for_email(html)
        assert "evil.example.com" not in result
        assert "tracker.png" not in result

    def test_trusted_same_origin_img_source_is_preserved(self):
        html = '<p><img src="https://club.example.com/media/tinymce/photo.jpg" alt="x"></p>'
        result = sanitize_closeout_html_for_email(
            html, site_url="https://club.example.com"
        )
        assert 'src="https://club.example.com/media/tinymce/photo.jpg"' in result

    @override_settings(
        MEDIA_URL="https://storage.googleapis.com/demo-bucket/ssc/media/"
    )
    def test_media_storage_host_img_source_is_preserved(self):
        html = '<p><img src="https://storage.googleapis.com/demo-bucket/ssc/media/tinymce/photo.jpg" alt="x"></p>'
        result = sanitize_closeout_html_for_email(
            html, site_url="https://club.example.com"
        )
        assert (
            'src="https://storage.googleapis.com/demo-bucket/ssc/media/tinymce/photo.jpg"'
            in result
        )

    @override_settings(
        MEDIA_URL="https://storage.googleapis.com/demo-bucket/ssc/media/"
    )
    def test_other_storage_bucket_img_source_is_removed(self):
        html = '<p><img src="https://storage.googleapis.com/other-bucket/ssc/media/tinymce/tracker.png" alt="x"></p>'
        result = sanitize_closeout_html_for_email(
            html, site_url="https://club.example.com"
        )
        assert "other-bucket" not in result
        assert "tracker.png" not in result

    def test_relative_media_img_source_is_absolutized(self):
        html = '<p><img src="/media/tinymce/photo.jpg" alt="x"></p>'
        result = sanitize_closeout_html_for_email(
            html, site_url="https://club.example.com"
        )
        assert 'src="https://club.example.com/media/tinymce/photo.jpg"' in result

    def test_protocol_relative_untrusted_img_source_is_removed(self):
        html = '<p><img src="//evil.example.com/tracker.png" alt="x"></p>'
        result = sanitize_closeout_html_for_email(
            html, site_url="https://club.example.com"
        )
        assert "evil.example.com" not in result
        assert "tracker.png" not in result

    def test_background_url_is_stripped_from_inline_style(self):
        html = (
            '<p style="background:url(https://evil.example.com/bg.png);'
            'color:#111;">Safe text</p>'
        )
        result = sanitize_closeout_html_for_email(html)
        assert "background:url" not in result
        assert "evil.example.com/bg.png" not in result
        assert "Safe text" in result


class TestHtmlToTextPreserveLinks(SimpleTestCase):
    def test_converts_links_to_label_and_url(self):
        html = '<p>See <a href="https://example.com/doc.pdf">View PDF Document</a></p>'
        result = html_to_text_preserve_links(html)
        assert "View PDF Document (https://example.com/doc.pdf)" in result

    def test_preserves_separators_inside_link_labels(self):
        html = (
            'Before <a href="https://example.com/doc"><p>Alpha<br>Beta</p>'
            "<p>Gamma</p><ul><li>Delta</li></ul></a> After"
        )

        result = html_to_text_preserve_links(html)

        assert result == (
            "Before Alpha Beta Gamma Delta (https://example.com/doc) After"
        )


class TestEmailSiteUrlResolution(SimpleTestCase):
    @override_settings(SITE_URL="http://127.0.0.1:8001")
    def test_resolves_domain_name_to_https_origin(self):
        class DummyConfig:
            domain_name = "tenant-demo.skylinesoaring.org"
            canonical_url = ""

        resolved = get_canonical_url(config=DummyConfig())
        assert resolved == "https://tenant-demo.skylinesoaring.org"

    @override_settings(SITE_URL="https://prod.example.org")
    def test_prefers_non_local_site_url_over_domain_name(self):
        class DummyConfig:
            domain_name = "tenant-demo.skylinesoaring.org"
            canonical_url = ""

        resolved = get_canonical_url(config=DummyConfig())
        assert resolved == "https://prod.example.org"


class TestMembersAliasDomainNormalization(SimpleTestCase):
    def test_normalizes_url_to_bare_hostname(self):
        assert (
            _normalize_members_alias_domain("https://demo.manage2soar.com:8443/path")
            == "demo.manage2soar.com"
        )

    def test_rejects_invalid_host(self):
        assert _normalize_members_alias_domain("https://[::1]:8001") == ""

    def test_rejects_localhost_host(self):
        assert _normalize_members_alias_domain("localhost") == ""

    def test_rejects_literal_ip_host(self):
        assert _normalize_members_alias_domain("127.0.0.1") == ""


class TestFromEmailNormalization(SimpleTestCase):
    @override_settings(DEFAULT_FROM_EMAIL="")
    def test_normalizes_domain_name_for_from_email(self):
        class DummyConfig:
            domain_name = "https://demo.manage2soar.com:8443/path"

        assert _get_from_email(DummyConfig()) == "noreply@demo.manage2soar.com"

    @override_settings(DEFAULT_FROM_EMAIL="")
    def test_falls_back_when_domain_name_invalid(self):
        class DummyConfig:
            domain_name = "http://[::1]:8001"

        assert _get_from_email(DummyConfig()) == "noreply@manage2soar.com"

    @override_settings(DEFAULT_FROM_EMAIL="")
    def test_falls_back_when_domain_name_localhost(self):
        class DummyConfig:
            domain_name = "localhost"

        assert _get_from_email(DummyConfig()) == "noreply@manage2soar.com"

    @override_settings(DEFAULT_FROM_EMAIL="")
    def test_falls_back_when_domain_name_is_ip(self):
        class DummyConfig:
            domain_name = "127.0.0.1"

        assert _get_from_email(DummyConfig()) == "noreply@manage2soar.com"


# ---------------------------------------------------------------------------
# get_finalization_email_context
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestGetFinalizationEmailContext:
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.airfield = Airfield.objects.create(identifier="KFOO", name="Foo Field")
        self.member = Member.objects.create_user(
            username="do_user",
            password="test",
            first_name="Duty",
            last_name="Officer",
            membership_status="Full Member",
            is_active=True,
        )
        self.logsheet = Logsheet.objects.create(
            log_date=date(2025, 7, 4),
            airfield=self.airfield,
            created_by=self.member,
            duty_officer=self.member,
        )
        self.glider = Glider.objects.create(
            n_number="N111AA", club_owned=True, is_active=True
        )
        # Minimal closeout
        LogsheetCloseout.objects.create(
            logsheet=self.logsheet,
            safety_issues="<p>All clear.</p>",
            equipment_issues="",
            operations_summary="<p>Good day.</p>",
        )

    def test_context_has_required_keys(self):
        ctx = get_finalization_email_context(self.logsheet)
        expected = [
            "logsheet",
            "ops_report_url",
            "flights",
            "maintenance_issues",
            "safety_issues_html",
            "equipment_issues_html",
            "operations_summary_html",
            "safety_issues_text",
            "equipment_issues_text",
            "operations_summary_text",
            "towplane_notes",
            "club_name",
            "club_nickname",
            "club_logo_url",
            "site_url",
        ]
        for key in expected:
            assert key in ctx, f"Missing context key: {key}"

    def test_ops_report_url_contains_logsheet_pk(self):
        ctx = get_finalization_email_context(self.logsheet)
        assert str(self.logsheet.pk) in ctx["ops_report_url"]

    def test_closeout_html_passed_through(self):
        ctx = get_finalization_email_context(self.logsheet)
        assert "All clear." in ctx["safety_issues_html"]
        assert "Good day." in ctx["operations_summary_html"]
        assert ctx["equipment_issues_html"] == ""

    def test_towplane_closeout_notes_included(self):
        """Issue #1155: towplane closeout notes appear in the email context."""
        from logsheet.models import Towplane, TowplaneCloseout

        TowplaneCloseout.objects.create(
            logsheet=self.logsheet,
            towplane=Towplane.objects.create(name="Club C-172", n_number="N1AA"),
            notes="<p>Oil top-off done. Brake wear noted.</p>",
        )

        ctx = get_finalization_email_context(self.logsheet)

        assert len(ctx["towplane_notes"]) == 1
        note = ctx["towplane_notes"][0]
        assert note["towplane_name"] == "Club C-172"
        assert "Oil top-off done." in note["notes_html"]
        assert "Oil top-off done." in note["notes_text"]

    def test_blank_towplane_closeout_notes_skipped(self):
        """Issue #1155: closeouts with empty notes produce no section entry."""
        from logsheet.models import Towplane, TowplaneCloseout

        TowplaneCloseout.objects.create(
            logsheet=self.logsheet,
            towplane=Towplane.objects.create(name="Club C-150", n_number="N2BB"),
            notes="",
        )

        ctx = get_finalization_email_context(self.logsheet)
        assert ctx["towplane_notes"] == []

    def test_towplane_closeout_notes_sanitized_for_email(self):
        """Issue #1155: unrenderable embeds are stripped from towplane notes."""
        from logsheet.models import Towplane, TowplaneCloseout

        TowplaneCloseout.objects.create(
            logsheet=self.logsheet,
            towplane=Towplane.objects.create(name="Club PA-22", n_number="N3CC"),
            notes='<p>Notes here.</p><iframe src="https://example.com/embed"></iframe>',
        )

        ctx = get_finalization_email_context(self.logsheet)

        assert len(ctx["towplane_notes"]) == 1
        assert "<iframe" not in ctx["towplane_notes"][0]["notes_html"]

    def test_closeout_context_preserves_embedded_images(self):
        closeout = self.logsheet.closeout
        closeout.equipment_issues = (
            '<p><img src="/media/tinymce/photo.jpg" width="480" height="640"></p>'
        )
        closeout.save()

        ctx = get_finalization_email_context(
            self.logsheet, site_url="https://club.example.com"
        )

        assert (
            'src="https://club.example.com/media/tinymce/photo.jpg"'
            in ctx["equipment_issues_html"]
        )

    def test_flights_list_is_empty_when_no_flights(self):
        ctx = get_finalization_email_context(self.logsheet)
        assert ctx["flights"] == []

    def test_flights_list_sorted_and_enriched(self):
        from logsheet.models import Flight

        pilot = Member.objects.create_user(
            username="pilot1",
            password="test",
            first_name="Pilot",
            last_name="One",
            membership_status="Full Member",
            is_active=True,
        )
        Flight.objects.create(
            logsheet=self.logsheet,
            pilot=pilot,
            glider=self.glider,
            airfield=self.airfield,
            flight_type="solo",
            launch_time=time(10, 0),
            landing_time=time(11, 30),
            duration=timedelta(hours=1, minutes=30),
            release_altitude=2000,
        )
        ctx = get_finalization_email_context(self.logsheet)
        assert len(ctx["flights"]) == 1
        row = ctx["flights"][0]
        assert row["pilot_name"] == "Pilot One"
        assert row["duration_str"] == "1:30"
        assert row["is_longest"] is True
        assert row["launch_time"] == "10:00"
        assert row["landing_time"] == "11:30"
        assert row["release_altitude"] == 2000

    def test_longest_flight_highlighted(self):
        from logsheet.models import Flight

        pilot = Member.objects.create_user(
            username="p2",
            password="test",
            first_name="P",
            last_name="Two",
            membership_status="Full Member",
            is_active=True,
        )
        pilot2 = Member.objects.create_user(
            username="p3",
            password="test",
            first_name="P",
            last_name="Three",
            membership_status="Full Member",
            is_active=True,
        )
        glider2 = Glider.objects.create(
            n_number="N222BB", club_owned=True, is_active=True
        )
        Flight.objects.create(
            logsheet=self.logsheet,
            pilot=pilot,
            glider=self.glider,
            airfield=self.airfield,
            flight_type="solo",
            launch_time=time(9, 0),
            landing_time=time(9, 45),
            duration=timedelta(minutes=45),
            release_altitude=1500,
        )
        Flight.objects.create(
            logsheet=self.logsheet,
            pilot=pilot2,
            glider=glider2,
            airfield=self.airfield,
            flight_type="dual",
            launch_time=time(10, 0),
            landing_time=time(11, 30),
            duration=timedelta(hours=1, minutes=30),
            release_altitude=2000,
        )
        ctx = get_finalization_email_context(self.logsheet)
        rows = ctx["flights"]
        assert len(rows) == 2
        shortest = next(r for r in rows if r["duration_str"] == "0:45")
        longest = next(r for r in rows if r["duration_str"] == "1:30")
        assert shortest["is_longest"] is False
        assert longest["is_longest"] is True

    def test_maintenance_issues_included(self):
        MaintenanceIssue.objects.create(
            logsheet=self.logsheet,
            description="Brake squeaking",
            glider=self.glider,
            grounded=False,
            resolved=False,
        )
        ctx = get_finalization_email_context(self.logsheet)
        assert len(ctx["maintenance_issues"]) == 1


# ---------------------------------------------------------------------------
# send_finalization_summary_email
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSendFinalizationSummaryEmail:
    @pytest.fixture(autouse=True)
    def setup(self, db):
        MembershipStatus.objects.update_or_create(
            name="Full Member",
            defaults={"is_active": True},
        )
        MembershipStatus.objects.update_or_create(
            name="Inactive Member",
            defaults={"is_active": False},
        )
        self.airfield = Airfield.objects.create(identifier="KBAR", name="Bar Field")
        self.member = Member.objects.create_user(
            username="do2",
            password="test",
            first_name="D",
            last_name="O",
            membership_status="Full Member",
            is_active=True,
            email="do@example.com",
        )
        self.logsheet = Logsheet.objects.create(
            log_date=date(2025, 8, 1),
            airfield=self.airfield,
            created_by=self.member,
        )
        LogsheetCloseout.objects.create(
            logsheet=self.logsheet,
            safety_issues="",
            equipment_issues="",
            operations_summary="<p>Great flying day.</p>",
        )

    @override_settings(EMAIL_DEV_MODE=False)
    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_sent_to_active_members(self, mock_send):
        Member.objects.create_user(
            username="active2",
            password="test",
            membership_status="Full Member",
            is_active=True,
            email="member2@example.com",
        )
        send_finalization_summary_email(self.logsheet)
        # send_mail is called once per recipient (individual sends to avoid
        # disclosing member addresses to each other via the To: header).
        assert mock_send.call_count == 2
        all_recipients = [
            call.kwargs.get(
                "recipient_list",
                call.args[3] if len(call.args) > 3 else [],
            )
            for call in mock_send.call_args_list
        ]
        # Each call should target exactly one address
        assert all(len(r) == 1 for r in all_recipients)
        called_addresses = {r[0] for r in all_recipients}
        assert "do@example.com" in called_addresses
        assert "member2@example.com" in called_addresses

    @override_settings(EMAIL_DEV_MODE=False)
    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_includes_towplane_closeout_notes(self, mock_send):
        """Issue #1155: towplane closeout notes appear in both email parts."""
        from logsheet.models import Towplane, TowplaneCloseout

        TowplaneCloseout.objects.create(
            logsheet=self.logsheet,
            towplane=Towplane.objects.create(name="Club C-172", n_number="N1AA"),
            notes="<p>Oil pressure low at 20 psi.</p>",
        )

        send_finalization_summary_email(self.logsheet)

        assert mock_send.call_count >= 1
        first_call = mock_send.call_args_list[0].kwargs
        assert "Oil pressure low at 20 psi." in first_call["message"]
        assert "Oil pressure low at 20 psi." in first_call["html_message"]

    @override_settings(
        EMAIL_DEV_MODE=True,
        EMAIL_DEV_MODE_REDIRECT_TO=(
            "dev1@example.com,dev2@example.com,dev3@example.com,dev4@example.com"
        ),
    )
    @patch("utils.email.django_send_mail")
    def test_dev_mode_batches_individual_member_recipients(self, mock_send):
        Member.objects.create_user(
            username="active2",
            password="testpassword",
            membership_status="Full Member",
            is_active=True,
            email="member2@example.com",
        )

        send_finalization_summary_email(self.logsheet)

        mock_send.assert_called_once()
        send_kwargs = mock_send.call_args.kwargs
        assert send_kwargs["recipient_list"] == [
            "dev1@example.com",
            "dev2@example.com",
            "dev3@example.com",
            "dev4@example.com",
        ]
        assert "do@example.com" in send_kwargs["subject"]
        assert "member2@example.com" in send_kwargs["subject"]

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_uses_members_mailing_list_when_configured(self, mock_send):
        Member.objects.create_user(
            username="active4",
            password="test",
            membership_status="Full Member",
            is_active=True,
            email="member4@example.com",
        )
        config = SiteConfiguration.objects.first()
        if not config:
            SiteConfiguration.objects.create(
                club_name="Demo Club",
                domain_name="demo.manage2soar.com",
                club_abbreviation="DC",
            )
        else:
            config.club_name = "Demo Club"
            config.domain_name = "demo.manage2soar.com"
            config.club_abbreviation = "DC"
            config.save()
        MailingList.objects.update_or_create(
            name="members",
            defaults={
                "description": "All active members",
                "is_active": True,
                "criteria": [MailingListCriterion.ACTIVE_MEMBER],
            },
        )

        send_finalization_summary_email(self.logsheet)

        assert mock_send.call_count == 1
        recipient_list = mock_send.call_args.kwargs.get("recipient_list", [])
        assert recipient_list == ["members@demo.manage2soar.com"]

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_skips_an_empty_configured_members_audience(self, mock_send):
        config = SiteConfiguration.objects.first() or SiteConfiguration(
            club_name="Demo Club", club_abbreviation="DC"
        )
        config.domain_name = "demo.manage2soar.com"
        config.save()
        MailingList.objects.update_or_create(
            name="members",
            defaults={
                "is_active": True,
                "criteria": [MailingListCriterion.SAFETY_OFFICER],
            },
        )

        assert send_finalization_summary_email(self.logsheet) == (0, 0)
        mock_send.assert_not_called()

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_uses_normalized_members_mailing_list_domain(self, mock_send):
        Member.objects.create_user(
            username="active5",
            password="test",
            membership_status="Full Member",
            is_active=True,
            email="member5@example.com",
        )
        config = SiteConfiguration.objects.first()
        if not config:
            SiteConfiguration.objects.create(
                club_name="Demo Club",
                domain_name="https://demo.manage2soar.com:8443/path",
                club_abbreviation="DC",
            )
        else:
            config.club_name = "Demo Club"
            config.domain_name = "https://demo.manage2soar.com:8443/path"
            config.club_abbreviation = "DC"
            config.save()
        MailingList.objects.update_or_create(
            name="members",
            defaults={
                "description": "All active members",
                "is_active": True,
                "criteria": [MailingListCriterion.ACTIVE_MEMBER],
            },
        )

        send_finalization_summary_email(self.logsheet)

        assert mock_send.call_count == 1
        recipient_list = mock_send.call_args.kwargs.get("recipient_list", [])
        assert recipient_list == ["members@demo.manage2soar.com"]

    @override_settings(EMAIL_DEV_MODE=False)
    @patch("logsheet.utils.finalization_email.send_mail")
    def test_falls_back_to_individual_delivery_when_domain_invalid(self, mock_send):
        Member.objects.create_user(
            username="active6",
            password="test",
            membership_status="Full Member",
            is_active=True,
            email="member6@example.com",
        )
        config = SiteConfiguration.objects.first()
        if not config:
            SiteConfiguration.objects.create(
                club_name="Demo Club",
                domain_name="http://[::1]:8001",
                club_abbreviation="DC",
            )
        else:
            config.club_name = "Demo Club"
            config.domain_name = "http://[::1]:8001"
            config.club_abbreviation = "DC"
            config.save()
        MailingList.objects.update_or_create(
            name="members",
            defaults={
                "description": "All active members",
                "is_active": True,
                "criteria": [MailingListCriterion.ACTIVE_MEMBER],
            },
        )

        send_finalization_summary_email(self.logsheet)

        assert mock_send.call_count == 2
        recipients = {
            call.kwargs.get("recipient_list", [""])[0]
            for call in mock_send.call_args_list
        }
        assert "members@demo.manage2soar.com" not in recipients
        assert "do@example.com" in recipients
        assert "member6@example.com" in recipients

    @override_settings(EMAIL_DEV_MODE=False)
    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_excludes_inactive_membership_status(self, mock_send):
        Member.objects.create_user(
            username="inactive_status_user",
            password="test",
            membership_status="Inactive Member",
            is_active=True,
            email="inactive-status@example.com",
        )
        Member.objects.create_user(
            username="active3",
            password="test",
            membership_status="Full Member",
            is_active=True,
            email="member3@example.com",
        )

        send_finalization_summary_email(self.logsheet)

        called_addresses = {
            call.kwargs.get(
                "recipient_list",
                call.args[3] if len(call.args) > 3 else [],
            )[0]
            for call in mock_send.call_args_list
        }
        assert "do@example.com" in called_addresses
        assert "member3@example.com" in called_addresses
        assert "inactive-status@example.com" not in called_addresses

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_email_not_sent_when_no_active_members_with_email(self, mock_send):
        # Remove email from all members
        Member.objects.all().update(email="")
        send_finalization_summary_email(self.logsheet)
        mock_send.assert_not_called()

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_subject_contains_club_name_and_date(self, mock_send):
        send_finalization_summary_email(self.logsheet)
        assert mock_send.called
        subject = mock_send.call_args.kwargs.get(
            "subject", mock_send.call_args.args[0] if mock_send.call_args.args else ""
        )
        # The date portion should appear in the subject
        assert "2025" in subject or "August" in subject

    @patch(
        "logsheet.utils.finalization_email.send_mail",
        side_effect=Exception("SMTP error"),
    )
    def test_exception_does_not_propagate(self, mock_send):
        # Errors must be caught and logged, never raised
        send_finalization_summary_email(self.logsheet)  # should not raise

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_renders_html_and_text_templates(self, mock_send):
        send_finalization_summary_email(self.logsheet)
        assert mock_send.called
        kwargs = mock_send.call_args.kwargs
        assert kwargs.get("html_message") is not None
        assert "Operations Summary" in kwargs.get("html_message", "")
        assert kwargs.get("message") is not None
        assert "Great flying day" in kwargs.get("message", "")

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_text_template_preserves_link_urls(self, mock_send):
        self.logsheet.closeout.operations_summary = (
            '<p>Read <a href="https://example.com/manual.pdf">Manual</a></p>'
        )
        self.logsheet.closeout.save()

        send_finalization_summary_email(self.logsheet)

        kwargs = mock_send.call_args.kwargs
        assert "Manual (https://example.com/manual.pdf)" in kwargs.get("message", "")

    @patch(
        "logsheet.utils.finalization_email.render_to_string",
        side_effect=Exception("Template rendering error"),
    )
    def test_template_render_exception_does_not_propagate(self, mock_render):
        send_finalization_summary_email(self.logsheet)
        assert mock_render.called
