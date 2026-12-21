from datetime import date
from unittest.mock import patch

import pytest
from django.core.management import call_command

from logsheet.models import (
    Airfield,
    FinalizationEmailOutbox,
    Logsheet,
    LogsheetCloseout,
)
from logsheet.utils.finalization_email import enqueue_finalization_summary_email_job
from members.models import Member
from siteconfig.models import (
    MailingList,
    MailingListCriterion,
    MembershipStatus,
    SiteConfiguration,
)


@pytest.mark.django_db
class TestFinalizationEmailOutboxCommand:
    @pytest.fixture(autouse=True)
    def setup(self):
        MembershipStatus.objects.update_or_create(
            name="Full Member",
            defaults={"is_active": True},
        )
        self.airfield = Airfield.objects.create(identifier="KOUT", name="Outbox Field")
        self.member = Member.objects.create_user(
            username="duty",
            password="testpass",
            first_name="Duty",
            last_name="Officer",
            membership_status="Full Member",
            is_active=True,
            email="duty@example.com",
        )
        self.logsheet = Logsheet.objects.create(
            log_date=date(2025, 9, 1),
            airfield=self.airfield,
            created_by=self.member,
            duty_officer=self.member,
            finalized=True,
        )
        LogsheetCloseout.objects.create(
            logsheet=self.logsheet,
            operations_summary="<p>Done.</p>",
        )

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_command_processes_pending_outbox_to_sent(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        self.assert_pending(outbox)

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_SENT
        assert outbox.processed_at is not None
        assert outbox.attempt_count == 1
        assert mock_send_mail.called

    @patch(
        "logsheet.utils.finalization_email.send_mail",
        side_effect=Exception("SMTP down"),
    )
    def test_command_marks_failed_when_delivery_fails(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_FAILED
        assert outbox.attempt_count == 1
        assert "Failed to deliver" in outbox.last_error
        assert mock_send_mail.called

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_command_marks_outbox_skipped_when_audience_has_no_recipients(
        self, mock_send_mail
    ):
        config = SiteConfiguration.objects.first() or SiteConfiguration(
            club_name="Demo Club", club_abbreviation="DC"
        )
        config.domain_name = "demo.manage2soar.com"
        config.save()
        # A criterion the fixture's Full Member does not match, so the
        # members list is empty and delivery resolves to a skip.
        MailingList.objects.update_or_create(
            name="members",
            defaults={
                "is_active": True,
                "criteria": [MailingListCriterion.SAFETY_OFFICER],
            },
        )
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_SKIPPED
        assert outbox.processed_at is not None
        assert outbox.attempt_count == 1
        assert outbox.last_error == ""
        mock_send_mail.assert_not_called()

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_command_does_not_reprocess_skipped_outbox(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        FinalizationEmailOutbox.objects.filter(pk=outbox.pk).update(
            status=FinalizationEmailOutbox.STATUS_SKIPPED,
            attempt_count=1,
        )

        call_command("process_finalization_email_outbox", limit=10, verbosity=0)

        outbox.refresh_from_db()
        # Still skipped with the attempt count untouched: the cron command
        # selects only PENDING and FAILED rows.
        assert outbox.status == FinalizationEmailOutbox.STATUS_SKIPPED
        assert outbox.attempt_count == 1
        mock_send_mail.assert_not_called()

    @patch("logsheet.utils.finalization_email.send_mail")
    def test_refinalization_resets_skipped_outbox_to_pending(self, mock_send_mail):
        outbox = enqueue_finalization_summary_email_job(self.logsheet.pk)
        FinalizationEmailOutbox.objects.filter(pk=outbox.pk).update(
            status=FinalizationEmailOutbox.STATUS_SKIPPED,
        )

        reset = enqueue_finalization_summary_email_job(self.logsheet.pk)

        reset.refresh_from_db()
        assert reset.status == FinalizationEmailOutbox.STATUS_PENDING
        assert reset.processed_at is None
        assert reset.last_error == ""
        mock_send_mail.assert_not_called()

    @staticmethod
    def assert_pending(outbox):
        outbox.refresh_from_db()
        assert outbox.status == FinalizationEmailOutbox.STATUS_PENDING
        assert outbox.processed_at is None
