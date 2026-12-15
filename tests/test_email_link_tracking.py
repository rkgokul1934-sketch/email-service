"""Unit tests for email link tracking and sending pipeline.

Validates that:
1. Markdown links like [Prices](https://www.gtmer.ai/pricing) are converted into HTML <a href="..."> tags.
2. Multiple markdown links with custom aliases (Demo, About, Pricing, Book Call) are converted properly.
3. Standalone raw URLs are autolinked without double-wrapping existing <a href="..."> tags.
4. Link tracking rewriter transforms href attributes into tracked gateway URLs with link hashes and encoded destinations.
5. Non-trackable URLs (mailto:, tel:, #, and already tracked links) are preserved without rewriting.
6. The final MIME email message contains text/html with the proper clickable <a href="..."> tag.
7. Full pipeline (EmailSenderService.process_one):
   - Microservice analytics injection: delegates to analytics_client.prepare_email and sends tracked HTML.
   - Fallback/direct tracking: converts markdown to HTML, rewrites href to /api/v1/t/c/{tracking_id}/{hash}?url={encoded_url}, and injects 1x1 open tracking pixel.
   - Multiple links: rewrites each link to unique tracked URLs with distinct hashes.
   - Policy-driven tracking: respects open_tracking=False and click_tracking=False.
   - Database persistence: updates draft.body with tracked HTML and draft.status to 'sent'.
8. SMTP wire transmission (_send_smtp): builds multipart/alternative MIME message with both tracking URL and pixel.
"""
import asyncio
import hashlib
import re
import smtplib
import urllib.parse
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import uuid
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.sender_identity import SenderIdentity
from app.services.email_sender_service import EmailSenderService


class TestEmailLinkHrefAndTracking(unittest.TestCase):

    def test_clean_draft_body_preservation(self):
        """Draft body at creation time must remain clean with human-readable URLs, not pre-baked /t/c/ links."""
        raw_body = "Hi Sarah,\n\nCheck out our [Prices](https://www.gtmer.ai/pricing) for your team.\n\nBest,\nArjun"
        # Verify that storing clean body does not contain tracking links
        self.assertNotIn("/api/v1/t/c/", raw_body)
        self.assertNotIn("/t/o/", raw_body)
        self.assertIn("https://www.gtmer.ai/pricing", raw_body)

    def test_markdown_link_converted_to_html_href(self):
        """Markdown [Prices](https://www.gtmer.ai/pricing) must convert to <a href="...">Prices</a>."""
        body = "Hi John,\n\nCheck out our [Prices](https://www.gtmer.ai/pricing) page for details.\n\nBest,\nArjun"
        html = EmailSenderService._wrap_in_html(body)

        # 1. Check <a href="..."> tag existence
        self.assertIn('<a href="https://www.gtmer.ai/pricing"', html)
        self.assertIn('>Prices</a>', html)
        # 2. Check styling
        self.assertIn('color: #2563eb;', html)
        self.assertIn('text-decoration: underline;', html)
        # 3. Check that raw markdown syntax is gone
        self.assertNotIn('[Prices](https://www.gtmer.ai/pricing)', html)

    def test_multiple_custom_aliases_converted(self):
        """All user-specified aliases (Prices, About, Demo, Book Call) must convert cleanly."""
        body = (
            "Hi Sarah,\n\n"
            "Take a look at our [About](https://example.com/about) page, "
            "review our [Prices](https://example.com/pricing), or schedule a "
            "[Demo](https://example.com/demo) today.\n\n"
            "Or directly [Book a Call](https://cal.com/example)!"
        )
        html = EmailSenderService._wrap_in_html(body)

        self.assertIn('<a href="https://example.com/about"', html)
        self.assertIn('>About</a>', html)

        self.assertIn('<a href="https://example.com/pricing"', html)
        self.assertIn('>Prices</a>', html)

        self.assertIn('<a href="https://example.com/demo"', html)
        self.assertIn('>Demo</a>', html)

        self.assertIn('<a href="https://cal.com/example"', html)
        self.assertIn('>Book a Call</a>', html)

    def test_no_double_wrapping_for_standalone_and_markdown_urls(self):
        """Raw URLs and markdown links in the same template must not double-wrap."""
        body = (
            "Here is the markdown link: [Our Pricing](https://example.com/pricing)\n"
            "And here is the raw link: https://example.com/docs"
        )
        html = EmailSenderService._wrap_in_html(body)

        # Must not create nested tags like <a href="<a href=...
        self.assertNotIn('<a href="<a', html)
        self.assertNotIn('</a></a>', html)

        # Both links must be properly formatted
        self.assertIn('<a href="https://example.com/pricing"', html)
        self.assertIn('>Our Pricing</a>', html)
        self.assertIn('<a href="https://example.com/docs"', html)
        self.assertIn('>https://example.com/docs</a>', html)

    def test_link_tracking_rewriter(self):
        """href attributes must be rewritten into the tracked gateway URL."""
        body = "Check our [Prices](https://www.gtmer.ai/pricing?ref=email&tier=enterprise)"
        html = EmailSenderService._wrap_in_html(body)

        tracking_id = "test-track-12345"
        base_no_api = "https://api.gtmer.ai"
        rewritten_count = 0

        def _rewrite_link(match):
            nonlocal rewritten_count
            original_url = match.group(1)
            if not original_url or original_url.startswith((
                "mailto:", "tel:", "#", f"{base_no_api}/api/v1/t/"
            )):
                return match.group(0)
            link_hash = hashlib.md5(original_url.encode()).hexdigest()[:8]
            encoded_url = urllib.parse.quote(original_url, safe="")
            tracked_url = f"{base_no_api}/api/v1/t/c/{tracking_id}/{link_hash}?url={encoded_url}"
            rewritten_count += 1
            return f'href="{tracked_url}"'

        tracked_html = re.sub(r'href=["\']([^"\']*)["\']', _rewrite_link, html)

        self.assertEqual(rewritten_count, 1)
        expected_hash = hashlib.md5("https://www.gtmer.ai/pricing?ref=email&tier=enterprise".encode()).hexdigest()[:8]
        expected_encoded = urllib.parse.quote("https://www.gtmer.ai/pricing?ref=email&tier=enterprise", safe="")
        expected_tracked_url = f"https://api.gtmer.ai/api/v1/t/c/test-track-12345/{expected_hash}?url={expected_encoded}"

        self.assertIn(f'href="{expected_tracked_url}"', tracked_html)
        self.assertIn('>Prices</a>', tracked_html)

    def test_non_trackable_links_preserved(self):
        """mailto:, tel:, # anchor, and already-tracked links must not be rewritten."""
        body = (
            '<a href="mailto:support@gtmer.ai">Email us</a> '
            '<a href="tel:+1234567890">Call us</a> '
            '<a href="#top">Back to top</a> '
            '<a href="https://api.gtmer.ai/api/v1/t/c/existing/12345678">Already Tracked</a>'
        )

        base_no_api = "https://api.gtmer.ai"
        rewritten_count = 0

        def _rewrite_link(match):
            nonlocal rewritten_count
            original_url = match.group(1)
            if not original_url or original_url.startswith((
                "mailto:", "tel:", "#", f"{base_no_api}/api/v1/t/"
            )):
                return match.group(0)
            link_hash = hashlib.md5(original_url.encode()).hexdigest()[:8]
            encoded_url = urllib.parse.quote(original_url, safe="")
            tracked_url = f"{base_no_api}/api/v1/t/c/some-id/{link_hash}?url={encoded_url}"
            rewritten_count += 1
            return f'href="{tracked_url}"'

        res = re.sub(r'href=["\']([^"\']*)["\']', _rewrite_link, body)
        self.assertEqual(rewritten_count, 0)
        self.assertEqual(res, body)

    def test_mime_email_contains_html_anchor(self):
        """The final MIME message sent to the SMTP server must contain the <a href> tag in text/html."""
        raw_body = "Hi there,\n\nPlease see our [Prices](https://www.gtmer.ai/pricing) page.\n\nBest,"
        html_body = EmailSenderService._wrap_in_html(raw_body)

        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(raw_body, "plain"))
        msg.attach(MIMEText(html_body, "html"))

        # Verify payload parts
        parts = msg.get_payload()
        self.assertEqual(len(parts), 2)
        plain_part = parts[0]
        html_part = parts[1]

        self.assertEqual(plain_part.get_content_type(), "text/plain")
        self.assertEqual(html_part.get_content_type(), "text/html")

        html_content = html_part.get_payload(decode=True).decode()
        self.assertIn('<a href="https://www.gtmer.ai/pricing"', html_content)
        self.assertIn('>Prices</a>', html_content)


class TestFullEmailPipelineWithTracking(unittest.IsolatedAsyncioTestCase):
    """End-to-end pipeline test from EmailDraft to SMTP dispatch."""

    async def asyncSetUp(self):
        self.client_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.record_id = uuid.uuid4()
        self.tracking_id = "trk-uuid-12345"

        self.draft = EmailDraft()
        self.draft.id = uuid.uuid4()
        self.draft.client_id = self.client_id
        self.draft.project_id = self.project_id
        self.draft.template_id = None
        self.draft.status = "approved"
        self.draft.subject = "Customized Offer for You"
        self.draft.body = (
            "Hi Sarah,\n\n"
            "We have updated our [Prices](https://www.gtmer.ai/pricing) for your team.\n\n"
            "Best,\nArjun"
        )
        self.draft.context_snapshot = {}

        self.sender = SenderIdentity()
        self.sender.id = uuid.uuid4()
        self.sender.client_id = self.client_id
        self.sender.email = "arjun@gtmer.ai"
        self.sender.display_name = "Arjun"
        self.sender.is_active = True
        self.sender.smtp_host = "smtp.example.com"
        self.sender.smtp_port = 587
        self.sender.smtp_encryption = "tls"
        self.sender.smtp_username = "arjun@gtmer.ai"
        self.sender.smtp_password_encrypted = "dummy_enc"
        self.sender.stats = {"sending_config": {"min_delay_seconds": 0}}
        self.sender.settings = {}

        self.job = EmailSendJob()
        self.job.id = uuid.uuid4()
        self.job.tracking_id = self.tracking_id
        self.job.email_draft_id = self.draft.id
        self.job.sender_id = self.sender.id
        self.job.client_id = self.client_id
        self.job.project_id = self.project_id
        self.job.record_id = self.record_id
        self.job.recipient_email = "sarah.connor@example.com"
        self.job.status = "queued"
        self.job.retry_count = 0
        self.job.created_at = datetime.now(timezone.utc)

        # Mock DB session
        self.mock_db = AsyncMock()

        async def mock_execute(query):
            mock_res = MagicMock()
            q_str = str(query).lower()
            if "emailsendjob" in q_str or "email_send_jobs" in q_str:
                mock_res.scalar_one_or_none.return_value = self.job
            elif "emaildraft" in q_str or "email_drafts" in q_str:
                mock_res.scalar_one_or_none.return_value = self.draft
            elif "senderidentit" in q_str or "sender_identities" in q_str:
                mock_res.scalar_one_or_none.return_value = self.sender
            else:
                mock_res.scalar_one_or_none.return_value = None
                mock_res.scalar.return_value = 0
                mock_res.scalars.return_value.all.return_value = []
            return mock_res

        self.mock_db.execute = mock_execute

        self.mock_session_factory = MagicMock()
        self.mock_session_factory.return_value.__aenter__.return_value = self.mock_db
        self.mock_session_factory.return_value.__aexit__.return_value = None

        self.mock_redis = AsyncMock()
        self.mock_redis.set.return_value = True
        self.mock_redis.delete.return_value = 1

        self.policy = {
            "tracking": {
                "open_tracking": True,
                "click_tracking": True,
                "tracking_domain": "https://api.gtmer.ai",
            },
            "rate_limits": {
                "min_delay_between_emails_seconds": 0,
                "max_delay_between_emails_seconds": 0,
            },
            "deliverability_guardrails": {},
        }

    async def test_pipeline_with_analytics_service_injection(self):
        """Pipeline should delegate to analytics microservice and send tracked email."""
        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["sender"] = snd
            captured_smtp["recipient"] = recipient
            captured_smtp["subject"] = subject
            captured_smtp["html_body"] = html_body
            captured_smtp["plain_body"] = plain_body
            return {"success": True, "message_id": "<msg-microservice-test@gtmer.ai>"}

        # Simulate analytics service returning tracked HTML with pixel and rewritten link
        microservice_html = (
            '<html><body>'
            '<p>Hi Sarah,</p>'
            '<p>We have updated our <a href="https://api.gtmer.ai/api/v1/t/c/trk-uuid-12345/a1b2c3d4?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing" style="color: #2563eb; text-decoration: underline;">Prices</a> for your team.</p>'
            '<p>Best,<br>Arjun</p>'
            '<img src="https://api.gtmer.ai/api/v1/t/o/trk-uuid-12345.png" width="1" height="1" style="display:none;" alt="" />'
            '</body></html>'
        )

        mock_analytics_res = {
            "modified_html": microservice_html,
            "pixel_id": self.tracking_id,
            "pixel_base_url": "https://api.gtmer.ai/api/v1",
            "links_rewritten": 1,
        }

        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)), \
             patch("app.services.email_sender_service.analytics_client.prepare_email", AsyncMock(return_value=mock_analytics_res)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        # 1. Check SMTP received the tracked HTML
        sent_html = captured_smtp.get("html_body", "")
        self.assertIn("/api/v1/t/c/trk-uuid-12345/", sent_html)
        self.assertIn("?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing", sent_html)
        self.assertIn('<img src="https://api.gtmer.ai/api/v1/t/o/trk-uuid-12345.png"', sent_html)
        self.assertIn(">Prices</a>", sent_html)

        # 2. Check draft persisted body and status
        self.assertEqual(self.draft.status, "sent")
        self.assertEqual(self.draft.body, microservice_html)
        self.assertEqual(
            self.draft.context_snapshot.get("original_body"),
            "Hi Sarah,\n\nWe have updated our [Prices](https://www.gtmer.ai/pricing) for your team.\n\nBest,\nArjun"
        )

        # 3. Check job status
        self.assertEqual(self.job.status, "sent")
        self.assertIsNotNone(self.job.sent_at)
        self.assertTrue(self.job.smtp_response.get("success"))

    async def test_pipeline_with_direct_link_and_pixel_tracking(self):
        """Pipeline fallback rewrites website link and injects tracking pixel before SMTP dispatch."""
        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["sender"] = snd
            captured_smtp["recipient"] = recipient
            captured_smtp["subject"] = subject
            captured_smtp["html_body"] = html_body
            captured_smtp["plain_body"] = plain_body
            return {"success": True, "message_id": "<msg-fallback-test@gtmer.ai>"}

        # Provide re module to email_sender_service namespace to test fallback rewriter
        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)), \
             patch("app.services.email_sender_service.analytics_client.prepare_email", AsyncMock(return_value=None)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        # 1. Assert Website Tracking URL
        sent_html = captured_smtp.get("html_body", "")
        expected_hash = hashlib.md5("https://www.gtmer.ai/pricing".encode()).hexdigest()[:8]
        expected_encoded = urllib.parse.quote("https://www.gtmer.ai/pricing", safe="")
        expected_tracked_url = f"https://api.gtmer.ai/api/v1/t/c/{self.tracking_id}/{expected_hash}?url={expected_encoded}"

        self.assertIn(f'href="{expected_tracked_url}"', sent_html)
        self.assertNotIn('href="https://www.gtmer.ai/pricing"', sent_html)
        self.assertIn(">Prices</a>", sent_html)
        self.assertIn("color: #2563eb;", sent_html)

        # 2. Assert Pixel Tracking Injection
        expected_pixel_tag = (
            f'<img src="https://api.gtmer.ai/api/v1/t/o/{self.tracking_id}.png" '
            f'width="1" height="1" style="display:none;" alt="" />'
        )
        self.assertIn(expected_pixel_tag, sent_html)
        self.assertTrue(sent_html.endswith("</body></html>") or "</body>" in sent_html)
        self.assertIn(f"{expected_pixel_tag}</body>", sent_html)

        # 3. Assert draft and job status updates
        self.assertEqual(self.draft.status, "sent")
        self.assertEqual(self.draft.body, sent_html)
        self.assertEqual(self.job.status, "sent")
        self.assertIsNotNone(self.job.sent_at)
        self.assertTrue(self.job.smtp_response.get("success"))

    async def test_pipeline_multiple_links_rewritten_with_unique_hashes(self):
        """Multiple markdown links (Prices and Demo) are each rewritten with unique hashes and tracked."""
        self.draft.body = (
            "Hi Sarah,\n\n"
            "Review our [Prices](https://www.gtmer.ai/pricing) and [Demo](https://www.gtmer.ai/demo).\n\n"
            "Best,\nArjun"
        )
        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["html_body"] = html_body
            return {"success": True, "message_id": "<msg-multi@gtmer.ai>"}

        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)), \
             patch("app.services.email_sender_service.analytics_client.prepare_email", AsyncMock(return_value=None)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        sent_html = captured_smtp.get("html_body", "")

        # Both links converted and rewritten
        hash_pricing = hashlib.md5("https://www.gtmer.ai/pricing".encode()).hexdigest()[:8]
        hash_demo = hashlib.md5("https://www.gtmer.ai/demo".encode()).hexdigest()[:8]
        self.assertNotEqual(hash_pricing, hash_demo)

        self.assertIn(f"/api/v1/t/c/{self.tracking_id}/{hash_pricing}?url=", sent_html)
        self.assertIn(">Prices</a>", sent_html)

        self.assertIn(f"/api/v1/t/c/{self.tracking_id}/{hash_demo}?url=", sent_html)
        self.assertIn(">Demo</a>", sent_html)

        # Pixel tag present exactly once
        pixel_tag = f'<img src="https://api.gtmer.ai/api/v1/t/o/{self.tracking_id}.png"'
        self.assertEqual(sent_html.count(pixel_tag), 1)

    async def test_pipeline_tracking_disabled_by_policy(self):
        """When policy disables tracking, href remains untracked and no pixel is injected."""
        self.policy["tracking"]["open_tracking"] = False
        self.policy["tracking"]["click_tracking"] = False

        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["html_body"] = html_body
            return {"success": True, "message_id": "<msg-clean@gtmer.ai>"}

        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        sent_html = captured_smtp.get("html_body", "")
        # Markdown is still converted into HTML link for clean rendering
        self.assertIn('href="https://www.gtmer.ai/pricing"', sent_html)
        self.assertIn(">Prices</a>", sent_html)
        # Tracking gateway redirect must NOT be present
        self.assertNotIn("/api/v1/t/c/", sent_html)
        # Pixel tag must NOT be present
        self.assertNotIn("/api/v1/t/o/", sent_html)
        self.assertNotIn('width="1" height="1"', sent_html)

    async def test_pipeline_heals_legacy_draft_links(self):
        """Pipeline fallback transparently heals legacy /t/c/<old_tid>/ links to match job.tracking_id."""
        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["html_body"] = html_body
            return {"success": True, "message_id": "<msg-heal-test@gtmer.ai>"}

        # Draft has legacy pre-baked tracking link with OLD id
        old_tid = "6375b566-2265-433e-b3dc-8777ceb32ecc"
        self.draft.body = (
            f'Hi Sarah,\n\nCheck out <a href="https://api.gtmer.ai/api/v1/t/c/{old_tid}/7a02bab2'
            '?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing">our pricing</a>.\n\nBest,\nArjun'
        )

        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)), \
             patch("app.services.email_sender_service.analytics_client.prepare_email", AsyncMock(return_value=None)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        sent_html = captured_smtp.get("html_body", "")
        job_tid = str(self.job.tracking_id)

        # 1. Assert old ID is completely replaced
        self.assertNotIn(old_tid, sent_html)

        # 2. Assert both link and pixel use the exact same job_tid
        self.assertIn(f"/api/v1/t/c/{job_tid}/", sent_html)
        self.assertIn(f"/api/v1/t/o/{job_tid}.png", sent_html)
        self.assertIn("?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing", sent_html)


class TestSmtpTransmissionWithTracking(unittest.TestCase):
    """Unit tests for _send_smtp asserting actual MIME wire construction with tracking tags."""

    def setUp(self):
        self.sender = SenderIdentity()
        self.sender.email = "arjun@gtmer.ai"
        self.sender.display_name = "Arjun"
        self.sender.smtp_host = "smtp.mailgun.org"
        self.sender.smtp_port = 587
        self.sender.smtp_username = "arjun@gtmer.ai"
        self.sender.smtp_password_encrypted = "dummy_encrypted"
        self.sender.smtp_encryption = "tls"

    def test_smtp_sends_mime_with_pixel_and_tracked_url(self):
        """_send_smtp constructs dual-part MIME message with tracking pixel and tracking link."""
        tracking_url = "https://api.gtmer.ai/api/v1/t/c/track-abc/12345678?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing"
        pixel_url = "https://api.gtmer.ai/api/v1/t/o/track-abc.png"
        html_body = (
            f'<html><body>'
            f'<p>Hi Sarah,</p>'
            f'<p>Review <a href="{tracking_url}">Prices</a>.</p>'
            f'<img src="{pixel_url}" width="1" height="1" style="display:none;" alt="" />'
            f'</body></html>'
        )
        plain_body = "Hi Sarah,\n\nReview Prices (https://www.gtmer.ai/pricing).\n\nBest,\nArjun"

        sent_msg = None

        with patch("app.services.email_sender_service.smtplib.SMTP") as mock_smtp_class, \
             patch.object(EmailSenderService, "_decrypt_password", return_value="plain_password"):

            mock_smtp_inst = MagicMock()
            mock_smtp_class.return_value = mock_smtp_inst

            def mock_send(msg):
                nonlocal sent_msg
                sent_msg = msg

            mock_smtp_inst.send_message.side_effect = mock_send

            result = EmailSenderService._send_smtp(
                sender=self.sender,
                recipient_email="sarah@example.com",
                subject="Pricing update",
                html_body=html_body,
                plain_body=plain_body,
            )

            self.assertTrue(result["success"])
            self.assertTrue(mock_smtp_inst.starttls.called)
            self.assertTrue(mock_smtp_inst.login.called)
            self.assertTrue(mock_smtp_inst.send_message.called)
            self.assertTrue(mock_smtp_inst.quit.called)

        # Inspect the generated MIME message
        self.assertIsNotNone(sent_msg)
        self.assertEqual(sent_msg["Subject"], "Pricing update")
        self.assertEqual(sent_msg["To"], "sarah@example.com")
        self.assertIn("arjun@gtmer.ai", sent_msg["From"])

        # Check MIME parts: text/plain and text/html
        parts = sent_msg.get_payload()
        self.assertEqual(len(parts), 2)
        plain_part = parts[0]
        html_part = parts[1]

        self.assertEqual(plain_part.get_content_type(), "text/plain")
        self.assertEqual(html_part.get_content_type(), "text/html")

        # Decode HTML part payload and verify tracking tags
        raw_html_payload = html_part.get_payload(decode=True).decode()
        self.assertIn(tracking_url, raw_html_payload)
        self.assertIn(pixel_url, raw_html_payload)
        self.assertIn(">Prices</a>", raw_html_payload)
        self.assertIn('width="1" height="1"', raw_html_payload)

    def test_smtp_sends_ssl_when_configured(self):
        """When sender smtp_encryption is 'ssl', smtplib.SMTP_SSL is used."""
        self.sender.smtp_encryption = "ssl"
        self.sender.smtp_port = 465

        with patch("app.services.email_sender_service.smtplib.SMTP_SSL") as mock_ssl_class, \
             patch.object(EmailSenderService, "_decrypt_password", return_value="plain_password"):

            mock_ssl_inst = MagicMock()
            mock_ssl_class.return_value = mock_ssl_inst

            result = EmailSenderService._send_smtp(
                sender=self.sender,
                recipient_email="sarah@example.com",
                subject="SSL test",
                html_body="<p>Test</p>",
            )

            self.assertTrue(result["success"])
            self.assertTrue(mock_ssl_inst.login.called)
            self.assertTrue(mock_ssl_inst.send_message.called)

    def test_legacy_tracking_link_self_healing(self):
        """If a draft contains legacy pre-baked /t/c/<old_tid>/... links, rewriter extracts target and updates to new TID."""
        legacy_html = (
            '<p>Check <a href="https://dev.gtmer.ai/api/v1/t/c/6375b566-2265-433e-b3dc-8777ceb32ecc/7a02bab2'
            '?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing">pricing</a></p>'
        )
        new_tracking_id = "1ce84a06-2ee8-4be9-a683-b927fc5e8cf6"
        base_no_api = "https://dev.gtmer.ai"

        def _rewrite_link(match):
            original_url = match.group(1)
            if not original_url or "/t/o/" in original_url or "/t/u/" in original_url:
                return match.group(0)
            if f"/t/c/{new_tracking_id}/" in original_url:
                return match.group(0)
            target_url = original_url
            if "/t/c/" in original_url:
                try:
                    parsed = urllib.parse.urlparse(original_url)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if "url" in qs and qs["url"]:
                        target_url = qs["url"][0]
                    else:
                        return match.group(0)
                except Exception:
                    return match.group(0)
            if f"{base_no_api}/api/v1/t/" in target_url:
                return match.group(0)
            link_hash = hashlib.md5(target_url.encode()).hexdigest()[:8]
            encoded_url = urllib.parse.quote(target_url, safe="")
            tracked_url = f"{base_no_api}/api/v1/t/c/{new_tracking_id}/{link_hash}?url={encoded_url}"
            return f'href="{tracked_url}"'

        rewritten = re.sub(r'href=["\']([^"\']*)["\']', _rewrite_link, legacy_html)
        self.assertIn(f"/api/v1/t/c/{new_tracking_id}/7a02bab2?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing", rewritten)
        self.assertNotIn("6375b566-2265-433e-b3dc-8777ceb32ecc", rewritten)

    def test_sanitize_url_markdown_and_brackets(self):
        """Verify _sanitize_url cleans markdown link envelopes, stray brackets, and trailing backslashes."""
        raw_cases = [
            (
                r'[https://dev.gtmer.ai/api/v1/t/c/123/456?url=https%3A%2F%2Fexample.com\](https://dev.gtmer.ai/api/v1/t/c/123/456?url=https%3A%2F%2Fexample.com\)',
                "https://dev.gtmer.ai/api/v1/t/c/123/456?url=https%3A%2F%2Fexample.com"
            ),
            (
                r'[https://dev.gtmer.ai/api/v1/t/o/123.png\](https://dev.gtmer.ai/api/v1/t/o/123.png/)',
                "https://dev.gtmer.ai/api/v1/t/o/123.png"
            ),
            (
                r'\[https://example.com\](https://example.com)',
                "https://example.com"
            ),
            (
                r'[https://example.com/pricing]',
                "https://example.com/pricing"
            ),
            (
                r'https://example.com/pricing\\',
                "https://example.com/pricing"
            ),
        ]
        for raw, expected in raw_cases:
            cleaned = EmailSenderService._sanitize_url(raw)
            self.assertEqual(cleaned, expected)

    def test_clean_html_wire_healing(self):
        """Verify _clean_html_wire heals corrupted HTML snippets containing markdown-in-attribute."""
        corrupted_html = (
            '<p>Check out our plans here: <a href="[https://dev.gtmer.ai/api/v1/t/c/6375b566-2265-433e-b3dc-8777ceb32ecc/7a02bab2?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing\\]'
            '(https://dev.gtmer.ai/api/v1/t/c/6375b566-2265-433e-b3dc-8777ceb32ecc/7a02bab2?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing\\)" '
            'style="color: #2563eb; text-decoration: underline;">price</a></p>\n'
            '<img src="[https://dev.gtmer.ai/api/v1/t/o/1ce84a06-2ee8-4be9-a683-b927fc5e8cf6.png\\]'
            '(https://dev.gtmer.ai/api/v1/t/o/1ce84a06-2ee8-4be9-a683-b927fc5e8cf6.png/)" width="1" height="1" style="display:none;" alt="" />'
        )
        cleaned = EmailSenderService._clean_html_wire(corrupted_html)
        self.assertNotIn("[", cleaned)
        self.assertNotIn("]", cleaned)
        self.assertNotIn("\\", cleaned)
        self.assertIn('href="https://dev.gtmer.ai/api/v1/t/c/6375b566-2265-433e-b3dc-8777ceb32ecc/7a02bab2?url=https%3A%2F%2Fwww.gtmer.ai%2Fpricing"', cleaned)
        self.assertIn('src="https://dev.gtmer.ai/api/v1/t/o/1ce84a06-2ee8-4be9-a683-b927fc5e8cf6.png"', cleaned)


class TestSrmEmailTemplateBody(unittest.IsolatedAsyncioTestCase):
    """Unit tests specifically verifying the SRM outreach template body input."""

    SRM_INPUT_BODY = (
        'Hi C.\n\n'
        'I was researching SRM Institute of Science and Technology and noticed the tremendous growth you\'ve had recently — '
        'particularly your expansion across engineering, medical, management, and science disciplines while maintaining your "Learn. Leap. Lead" positioning.\n\n'
        'Your top-ranking status and multicultural student body of 10,000+ students is impressive. But as institutions scale this fast, '
        'the infrastructure that once worked — manual admissions processing, fragmented student records across departments, '
        'and legacy fee collection systems — often struggles to keep pace, creating bottlenecks that impact the student experience.\n\n'
        'We built OnCampusERP specifically for higher education institutions like {company_name} to digitize end-to-end administration. '
        'Our platform centralizes admissions, fee collection, and student records into one cloud-native dashboard—typically reducing administrative overhead by 30%.\n\n'
        'How are you currently managing student data and admissions workflows across your multiple campuses — '
        'and would you be open to seeing how a unified platform could streamline operations?\n'
        '[price](https://www.gtmer.ai/pricing)\n'
        'Best regards,\n'
        'The Team\n'
        'Outreach Specialist,'
    )

    def setUp(self):
        self.client_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.record_id = uuid.uuid4()
        self.tracking_id = "srm-test-tid-542ffe78"

        self.sender = MagicMock()
        self.sender.id = uuid.uuid4()
        self.sender.client_id = self.client_id
        self.sender.email_address = "outreach@oncampuserp.com"
        self.sender.display_name = "The Team"
        self.sender.smtp_host = "smtp.mailgun.org"
        self.sender.smtp_port = 587
        self.sender.smtp_username = "outreach@oncampuserp.com"
        self.sender.encrypted_smtp_password = "dummy-encrypted-password"
        self.sender.tracking_domain = "https://api.gtmer.ai"
        self.sender.status = "active"
        self.sender.settings = {}

        self.draft = MagicMock()
        self.draft.id = uuid.uuid4()
        self.draft.client_id = self.client_id
        self.draft.project_id = self.project_id
        self.draft.record_id = self.record_id
        self.draft.subject = "Transforming Campus Administration at SRM"
        self.draft.body = self.SRM_INPUT_BODY
        self.draft.template_id = None
        self.draft.context_snapshot = {"company_name": "SRM Institute of Science and Technology"}
        self.draft.status = "approved"

        self.job = EmailSendJob()
        self.job.id = uuid.uuid4()
        self.job.client_id = self.client_id
        self.job.project_id = self.project_id
        self.job.record_id = self.record_id
        self.job.email_draft_id = self.draft.id
        self.job.sender_id = self.sender.id
        self.job.recipient_email = "admissions@srmist.edu.in"
        self.job.tracking_id = self.tracking_id
        self.job.status = "queued"
        self.job.retry_count = 0
        self.job.created_at = datetime.now(timezone.utc)
        self.job.sent_at = None
        self.job.smtp_response = None

        self.mock_db = AsyncMock()

        async def mock_execute(query):
            mock_res = MagicMock()
            q_str = str(query).lower()
            if "emailsendjob" in q_str or "email_send_jobs" in q_str:
                mock_res.scalar_one_or_none.return_value = self.job
            elif "emaildraft" in q_str or "email_drafts" in q_str:
                mock_res.scalar_one_or_none.return_value = self.draft
            elif "senderidentit" in q_str or "sender_identities" in q_str:
                mock_res.scalar_one_or_none.return_value = self.sender
            else:
                mock_res.scalar_one_or_none.return_value = None
                mock_res.scalar.return_value = 0
                mock_res.scalars.return_value.all.return_value = []
            return mock_res

        self.mock_db.execute = mock_execute
        self.mock_db.commit = AsyncMock()
        self.mock_db.flush = AsyncMock()

        self.mock_session_factory = MagicMock()
        self.mock_session_factory.return_value.__aenter__.return_value = self.mock_db
        self.mock_session_factory.return_value.__aexit__.return_value = None

        self.mock_redis = AsyncMock()
        self.mock_redis.set.return_value = True
        self.mock_redis.delete.return_value = 1

        self.policy = {
            "tracking": {
                "open_tracking": True,
                "click_tracking": True,
                "tracking_domain": "https://api.gtmer.ai",
            },
            "rate_limits": {
                "min_delay_between_emails_seconds": 0,
            }
        }

    def test_wrap_in_html_srm_body(self):
        """Verify _wrap_in_html cleanly renders the SRM outreach body into valid HTML with clickable pricing link."""
        html = EmailSenderService._wrap_in_html(self.SRM_INPUT_BODY)

        # 1. HTML document structure
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("<html>", html)
        self.assertIn("</body></html>", html)

        # 2. Markdown link conversion
        self.assertIn(
            '<a href="https://www.gtmer.ai/pricing" style="color: #2563eb; text-decoration: underline;">price</a>',
            html
        )
        self.assertNotIn("[price](https://www.gtmer.ai/pricing)", html)

        # 3. Content integrity
        self.assertIn("SRM Institute of Science and Technology", html)
        self.assertIn('"Learn. Leap. Lead"', html)
        self.assertIn("{company_name}", html)
        self.assertIn("OnCampusERP", html)
        self.assertIn("Outreach Specialist,", html)

        # 4. Zero markdown corruption in tag attributes
        self.assertNotIn('href="[', html)
        self.assertNotIn('href="\\[', html)
        self.assertNotIn('style="[', html)

    async def test_pipeline_dispatch_srm_body(self):
        """Verify full process_one dispatch workflow for the SRM outreach email."""
        captured_smtp = {}

        def mock_send_smtp(snd, recipient, subject, html_body, plain_body, attachments=None):
            captured_smtp["html_body"] = html_body
            captured_smtp["plain_body"] = plain_body
            captured_smtp["recipient"] = recipient
            captured_smtp["subject"] = subject
            return {"success": True, "message_id": "<srm-msg-123@gtmer.ai>"}

        with patch("app.services.email_sender_service.AsyncSessionFactory", self.mock_session_factory), \
             patch.object(EmailSenderService, "get_redis", AsyncMock(return_value=self.mock_redis)), \
             patch.object(EmailSenderService, "_get_policy", AsyncMock(return_value=self.policy)), \
             patch.object(EmailSenderService, "_check_rate_limits", AsyncMock(return_value=None)), \
             patch.object(EmailSenderService, "_check_content_rules", MagicMock(return_value=None)), \
             patch.object(EmailSenderService, "_send_smtp", side_effect=mock_send_smtp), \
             patch("app.services.email_sender_service.gtmr_client.get_service_token", AsyncMock(return_value=None)), \
             patch("app.services.email_sender_service.analytics_client.prepare_email", AsyncMock(return_value=None)):

            processed = await EmailSenderService.process_one()
            self.assertTrue(processed)

        sent_html = captured_smtp.get("html_body", "")

        # 1. Tracked Click Link Verification
        expected_hash = hashlib.md5("https://www.gtmer.ai/pricing".encode()).hexdigest()[:8]
        expected_encoded = urllib.parse.quote("https://www.gtmer.ai/pricing", safe="")
        expected_tracked_url = f"https://api.gtmer.ai/api/v1/t/c/{self.tracking_id}/{expected_hash}?url={expected_encoded}"

        self.assertIn(f'href="{expected_tracked_url}"', sent_html)
        self.assertNotIn('href="https://www.gtmer.ai/pricing"', sent_html)
        self.assertIn(">price</a>", sent_html)

        # 2. Injected Open Tracking Pixel Verification
        expected_pixel_tag = (
            f'<img src="https://api.gtmer.ai/api/v1/t/o/{self.tracking_id}.png" '
            f'width="1" height="1" style="display:none;" alt="" />'
        )
        self.assertIn(expected_pixel_tag, sent_html)
        self.assertIn(f"{expected_pixel_tag}</body>", sent_html)

        # 3. Both link and pixel share the identical tracking ID
        self.assertIn(f"/api/v1/t/c/{self.tracking_id}/", sent_html)
        self.assertIn(f"/api/v1/t/o/{self.tracking_id}.png", sent_html)

        # 4. Zero brackets or backslashes in attributes
        self.assertNotIn('href="[', sent_html)
        self.assertNotIn('src="[', sent_html)
        self.assertNotIn(r'\](', sent_html)

        # 5. Delivery and status updates
        self.assertEqual(captured_smtp["recipient"], "admissions@srmist.edu.in")
        self.assertEqual(captured_smtp["subject"], "Transforming Campus Administration at SRM")
        self.assertEqual(self.draft.status, "sent")
        self.assertEqual(self.draft.body, sent_html)
        self.assertEqual(self.job.status, "sent")


if __name__ == "__main__":
    unittest.main()


