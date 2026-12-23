"""Unit tests for Phase 2 One-Click Unsubscribe (RFC 8058) and MIME headers."""
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.tracking import router, record_unsubscribe
from app.models.email_send_job import EmailSendJob
from app.models.email_suppression import EmailSuppression
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.sender_identity import SenderIdentity
from app.services.email_sender_service import EmailSenderService


class TestUnsubscribeAndHeaders(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(router)
        self.client = TestClient(self.app)

        self.client_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.draft_id = uuid.uuid4()
        self.record_id = uuid.uuid4()
        self.job_id = uuid.uuid4()
        self.tracking_id = uuid.uuid4()

        self.mock_job = EmailSendJob(
            id=self.job_id,
            tracking_id=self.tracking_id,
            client_id=self.client_id,
            project_id=self.project_id,
            email_draft_id=self.draft_id,
            record_id=self.record_id,
            recipient_email="Lead@Example.com",
            status="sent",
        )

    async def test_record_unsubscribe_creates_event_and_suppression(self):
        mock_db = AsyncMock()
        added_objs = []
        mock_db.add = MagicMock(side_effect=lambda obj: added_objs.append(obj))

        res_job = MagicMock()
        res_job.scalar_one_or_none.return_value = self.mock_job

        res_sup = MagicMock()
        res_sup.scalar_one_or_none.return_value = None

        mock_db.execute.side_effect = [res_job, res_sup]

        out = await record_unsubscribe(
            db=mock_db,
            tracking_id=str(self.tracking_id),
            user_agent="GmailImageProxy",
            ip="10.0.0.2",
        )

        self.assertTrue(out["success"])
        self.assertEqual(out["email"], "lead@example.com")
        self.assertFalse(out["already_suppressed"])
        self.assertEqual(len(added_objs), 2)
        self.assertIsInstance(added_objs[0], EmailTrackingEvent)
        self.assertEqual(added_objs[0].event_type, "unsubscribe")
        self.assertIsInstance(added_objs[1], EmailSuppression)
        self.assertEqual(added_objs[1].reason, "unsubscribe")
        self.assertEqual(added_objs[1].email, "lead@example.com")
        mock_db.commit.assert_called_once()

    async def test_record_unsubscribe_skips_duplicate_suppression(self):
        mock_db = AsyncMock()
        added_objs = []
        mock_db.add = MagicMock(side_effect=lambda obj: added_objs.append(obj))

        res_job = MagicMock()
        res_job.scalar_one_or_none.return_value = self.mock_job

        res_sup = MagicMock()
        res_sup.scalar_one_or_none.return_value = EmailSuppression(
            client_id=self.client_id, email="lead@example.com", reason="unsubscribe"
        )

        mock_db.execute.side_effect = [res_job, res_sup]

        out = await record_unsubscribe(db=mock_db, tracking_id=str(self.tracking_id))

        self.assertTrue(out["success"])
        self.assertTrue(out["already_suppressed"])
        self.assertEqual(len(added_objs), 1)
        self.assertIsInstance(added_objs[0], EmailTrackingEvent)

    @patch("app.api.tracking.record_unsubscribe")
    def test_get_and_post_unsubscribe_endpoints(self, mock_unsub):
        mock_unsub.return_value = {"success": True, "email": "lead@example.com"}

        get_resp = self.client.get(f"/t/u/{self.tracking_id}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn("You have been unsubscribed", get_resp.text)

        post_resp = self.client.post(f"/t/u/{self.tracking_id}")
        self.assertEqual(post_resp.status_code, 200)
        self.assertEqual(post_resp.json()["status"], "unsubscribed")

    def test_open_pixel_png_endpoint_records_open_event(self):
        with patch("app.api.tracking.record_tracking_event", new=AsyncMock(return_value=None)) as mock_rec:
            resp = self.client.get(f"/t/o/{self.tracking_id}.png")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("content-type"), "image/png")
            mock_rec.assert_awaited_once()
            self.assertEqual(mock_rec.await_args.kwargs["tracking_id"], str(self.tracking_id))
            self.assertEqual(mock_rec.await_args.kwargs["event_type"], "open")

    async def test_record_open_strips_png_suffix(self):
        mock_db = MagicMock()
        mock_job = MagicMock()
        mock_job.id = uuid.uuid4()
        mock_job.client_id = uuid.uuid4()
        mock_job.email_draft_id = uuid.uuid4()
        mock_job.record_id = uuid.uuid4()
        job_res = MagicMock()
        job_res.scalar_one_or_none.return_value = mock_job
        dup_res = MagicMock()
        dup_res.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(side_effect=[job_res, dup_res])
        mock_db.add = MagicMock()
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()
        mock_db.rollback = AsyncMock()

        from app.api.tracking import record_tracking_event
        ev = await record_tracking_event(mock_db, f"{self.tracking_id}.png", "open")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.event_type, "open")

    def test_inject_unsubscribe_footer_before_pixel_and_body(self):
        unsub_url = f"https://api.gtmer.ai/api/v1/email-service/t/u/{self.tracking_id}"
        html = (
            '<html><body><p>Hi Sarah,</p>'
            f'<img src="https://api.gtmer.ai/api/v1/t/o/{self.tracking_id}.png" width="1" height="1" />'
            '</body></html>'
        )
        plain = "Hi Sarah,\n\nQuick note.\n\nBest,\nAlex"

        new_html, new_plain = EmailSenderService._inject_unsubscribe_footer(html, plain, unsub_url)

        self.assertIn(f'href="{unsub_url}"', new_html)
        self.assertIn("unsubscribe", new_html.lower())
        # Pixel must remain right before </body>
        self.assertLess(new_html.index(unsub_url), new_html.index("/t/o/"))
        self.assertIn(f"Unsubscribe: {unsub_url}", new_plain)

    def test_smtp_attaches_list_unsubscribe_and_message_id_headers(self):
        sender = SenderIdentity()
        sender.email = "alex@outreach.example.com"
        sender.display_name = "Alex"
        sender.domain = "outreach.example.com"
        sender.smtp_host = "smtp.example.com"
        sender.smtp_port = 587
        sender.smtp_username = "alex@outreach.example.com"
        sender.smtp_password_encrypted = "enc"
        sender.smtp_encryption = "tls"

        unsub_url = f"https://api.gtmer.ai/api/v1/email-service/t/u/{self.tracking_id}"
        sent_msg = None

        with patch("app.services.email_sender_service.smtplib.SMTP") as mock_smtp_cls, \
             patch.object(EmailSenderService, "_decrypt_password", return_value="secret"):
            mock_smtp = MagicMock()
            mock_smtp_cls.return_value = mock_smtp

            def _capture(msg):
                nonlocal sent_msg
                sent_msg = msg

            mock_smtp.send_message.side_effect = _capture

            res = EmailSenderService._send_smtp(
                sender=sender,
                recipient_email="lead@example.com",
                subject="Quick question",
                html_body=f"<p>Hello</p><a href=\"{unsub_url}\">unsubscribe</a>",
                plain_body="Hello",
                unsubscribe_url=unsub_url,
            )

        self.assertTrue(res["success"])
        self.assertIsNotNone(sent_msg)
        self.assertEqual(sent_msg["List-Unsubscribe"], f"<{unsub_url}>")
        self.assertEqual(sent_msg["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        self.assertIn("@outreach.example.com>", sent_msg["Message-ID"])


if __name__ == "__main__":
    unittest.main()
