"""Unit tests for Phase 5: Plain-Text Cold Mode, Tracking Alignment & Async IMAP DSN Bounces."""
import unittest
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.email_suppression import EmailSuppression
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.sender_identity import SenderIdentity
from app.services.email_sender_service import EmailSenderService
from app.services.warmup_service import WarmupService


class TestPhase5Deliverability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client_id = uuid.uuid4()
        self.sender = SenderIdentity()
        self.sender.id = uuid.uuid4()
        self.sender.client_id = self.client_id
        self.sender.email = "alex@acme-outreach.com"
        self.sender.display_name = "Alex"
        self.sender.domain = "acme-outreach.com"
        self.sender.smtp_host = "smtp.acme-outreach.com"
        self.sender.smtp_port = 587
        self.sender.smtp_username = "alex@acme-outreach.com"
        self.sender.smtp_password_encrypted = "enc"
        self.sender.smtp_encryption = "tls"

    def test_plain_text_only_builds_pure_text_mime(self):
        sent_msg = None
        with patch("app.services.email_sender_service.smtplib.SMTP") as mock_smtp_cls, \
             patch.object(EmailSenderService, "_decrypt_password", return_value="secret"):
            mock_smtp = MagicMock()
            mock_smtp_cls.return_value = mock_smtp
            mock_smtp.send_message.side_effect = lambda m: setattr(self, "_captured", m)

            res = EmailSenderService._send_smtp(
                sender=self.sender,
                recipient_email="sarah@prospect.com",
                subject="Quick question",
                html_body="<p>Ignored HTML</p>",
                plain_body="Hi Sarah,\n\nQuick 1:1 note.\n\nBest,\nAlex",
                plain_text_only=True,
            )
            sent_msg = self._captured

        self.assertTrue(res["success"])
        self.assertEqual(sent_msg.get_content_type(), "text/plain")
        body_text = sent_msg.get_payload(decode=True).decode()
        self.assertIn("Quick 1:1 note.", body_text)
        self.assertNotIn("<p>", body_text)

    def test_tracking_domain_alignment(self):
        self.assertTrue(
            EmailSenderService._is_tracking_domain_aligned(
                "acme-outreach.com", "https://track.acme-outreach.com"
            )
        )
        self.assertTrue(
            EmailSenderService._is_tracking_domain_aligned(
                "mail.acme-outreach.com", "https://acme-outreach.com/api/v1"
            )
        )
        self.assertFalse(
            EmailSenderService._is_tracking_domain_aligned(
                "acme-outreach.com", "https://dev.gtmer.ai/api/v1"
            )
        )

    def test_parse_dsn_bounce_extracts_recipient_and_diagnostic(self):
        dsn = MIMEMultipart("report", report_type="delivery-status")
        dsn["From"] = "Mail Delivery Subsystem <MAILER-DAEMON@googlemail.com>"
        dsn["Subject"] = "Delivery Status Notification (Failure)"
        dsn["In-Reply-To"] = "<orig-123@acme-outreach.com>"

        dsn.attach(MIMEText("Address not found", "plain"))
        status_part = MIMEText(
            "Final-Recipient: rfc822; badlead@dead-corp.com\r\n"
            "Action: failed\r\n"
            "Status: 5.1.1\r\n"
            "Diagnostic-Code: smtp; 550-5.1.1 The email account does not exist\r\n",
            "delivery-status",
        )
        dsn.attach(status_part)

        parsed = WarmupService._parse_dsn_bounce(dsn.as_bytes())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["bounced_email"], "badlead@dead-corp.com")
        self.assertIn("550-5.1.1", parsed["diagnostic_code"])
        self.assertEqual(parsed["original_message_id"], "<orig-123@acme-outreach.com>")

    def test_parse_dsn_bounce_handles_gmail_nested_delivery_status_bytes(self):
        raw_dsn = (
            b'From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n'
            b'Subject: Delivery Status Notification (Failure)\r\n'
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="b1"\r\n'
            b'\r\n'
            b'--b1\r\n'
            b'Content-Type: text/plain; charset="UTF-8"\r\n\r\n'
            b'Your message wasn\'t delivered to rkgokul19365@gmail.cm because the domain gmail.cm couldn\'t be found.\r\n'
            b'--b1\r\n'
            b'Content-Type: message/delivery-status\r\n\r\n'
            b'Reporting-MTA: dns; googlemail.com\r\n\r\n'
            b'Final-Recipient: rfc822; rkgokul19365@gmail.cm\r\n'
            b'Action: failed\r\n'
            b'Status: 5.1.10\r\n'
            b'Diagnostic-Code: smtp; DNS Error: returned Null MX.\r\n'
            b'--b1--\r\n'
        )
        parsed = WarmupService._parse_dsn_bounce(raw_dsn)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["bounced_email"], "rkgokul19365@gmail.cm")
        self.assertIn("Null MX", parsed["diagnostic_code"])

    async def test_process_bounce_dsn_updates_job_draft_and_suppression(self):
        draft_id = uuid.uuid4()
        job = EmailSendJob(
            id=uuid.uuid4(),
            client_id=self.client_id,
            sender_id=self.sender.id,
            email_draft_id=draft_id,
            record_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            recipient_email="badlead@dead-corp.com",
            status="sent",
        )
        draft = EmailDraft(
            id=draft_id,
            client_id=self.client_id,
            project_id=job.project_id,
            record_id=job.record_id,
            subject="Hello",
            body="Body",
            status="sent",
        )

        mock_db = AsyncMock()
        added = []
        mock_db.add = MagicMock(side_effect=lambda o: added.append(o))

        r_job = MagicMock(); r_job.scalar_one_or_none.return_value = job
        r_draft = MagicMock(); r_draft.scalar_one_or_none.return_value = draft
        r_sup = MagicMock(); r_sup.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [r_job, r_draft, r_sup]

        ok = await WarmupService.process_bounce_dsn(
            mock_db,
            self.sender,
            {"bounced_email": "badlead@dead-corp.com", "diagnostic_code": "550 5.1.1 User unknown"},
        )

        self.assertTrue(ok)
        self.assertEqual(job.status, "bounced")
        self.assertEqual(draft.status, "bounced")
        self.assertEqual(len(added), 2)
        self.assertIsInstance(added[0], EmailTrackingEvent)
        self.assertEqual(added[0].event_type, "bounce")
        self.assertIsInstance(added[1], EmailSuppression)
        self.assertEqual(added[1].source, "imap_dsn")

    async def test_process_bounce_dsn_idempotent_when_already_bounced_and_suppressed(self):
        mock_db = AsyncMock()
        added = []
        mock_db.add = MagicMock(side_effect=lambda o: added.append(o))

        r_job = MagicMock(); r_job.scalar_one_or_none.return_value = None
        r_sup = MagicMock(); r_sup.scalar_one_or_none.return_value = EmailSuppression(
            client_id=self.client_id, email="badlead@dead-corp.com", reason="bounce"
        )
        mock_db.execute.side_effect = [r_job, r_sup]

        ok = await WarmupService.process_bounce_dsn(
            mock_db,
            self.sender,
            {"bounced_email": "badlead@dead-corp.com", "diagnostic_code": "550 5.1.1 User unknown"},
        )

        self.assertFalse(ok)
        self.assertEqual(len(added), 0)
        mock_db.flush.assert_not_awaited()

    async def test_process_bounce_dsn_does_not_readd_deleted_suppression_for_old_bounce(self):
        mock_db = AsyncMock()
        added = []
        mock_db.add = MagicMock(side_effect=lambda o: added.append(o))

        r_job = MagicMock(); r_job.scalar_one_or_none.return_value = None
        r_sup = MagicMock(); r_sup.scalar_one_or_none.return_value = None
        r_bounced = MagicMock(); r_bounced.scalar_one_or_none.return_value = uuid.uuid4()
        mock_db.execute.side_effect = [r_job, r_sup, r_bounced]

        ok = await WarmupService.process_bounce_dsn(
            mock_db,
            self.sender,
            {"bounced_email": "badlead@dead-corp.com", "diagnostic_code": "550 5.1.1 User unknown"},
        )

        self.assertFalse(ok)
        self.assertEqual(len(added), 0)
        mock_db.flush.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
