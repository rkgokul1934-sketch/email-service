"""
Unit tests for the email tracking pipeline in gtmer-email-service.
Tests:
1. record_tracking_event for opens and clicks.
2. Rapid duplicate open deduplication (10s window).
3. FastAPI endpoint GET /t/o/{tracking_id}.png (transparent PNG returned).
4. FastAPI endpoint GET /t/c/{tracking_id}/{link_hash} (302 redirect with tid).
5. Internal ingestion endpoint POST /internal/track-event.
"""
import unittest
import uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.tracking import router, record_tracking_event, PIXEL_PNG
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent


class TestEmailTrackingPipeline(unittest.IsolatedAsyncioTestCase):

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
            status="sent",
        )

    async def test_record_tracking_event_open_success(self):
        """Valid tracking_id creates an open EmailTrackingEvent."""
        mock_db = AsyncMock()
        mock_db.add = MagicMock()

        # First query: look up EmailSendJob
        mock_job_result = MagicMock()
        mock_job_result.scalar_one_or_none.return_value = self.mock_job

        # Second query: recent open deduplication check (None means no recent open)
        mock_recent_result = MagicMock()
        mock_recent_result.scalar_one_or_none.return_value = None

        mock_db.execute.side_effect = [mock_job_result, mock_recent_result]

        event = await record_tracking_event(
            db=mock_db,
            tracking_id=str(self.tracking_id),
            event_type="open",
            user_agent="Mozilla/5.0 Test",
            ip="192.168.1.1",
        )

        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "open")
        self.assertEqual(event.send_job_id, self.job_id)
        self.assertEqual(event.email_draft_id, self.draft_id)
        self.assertEqual(event.client_id, self.client_id)
        self.assertEqual(event.event_data["user_agent"], "Mozilla/5.0 Test")
        self.assertEqual(event.event_data["ip"], "192.168.1.1")

        mock_db.add.assert_called_once()
        mock_db.commit.assert_called_once()

    async def test_record_tracking_event_open_deduplicated(self):
        """Opens within 10 seconds for the same send job are deduplicated."""
        mock_db = AsyncMock()

        # Job exists
        mock_job_result = MagicMock()
        mock_job_result.scalar_one_or_none.return_value = self.mock_job

        # Recent open exists (already opened 2 seconds ago)
        mock_recent_result = MagicMock()
        mock_recent_result.scalar_one_or_none.return_value = uuid.uuid4()

        mock_db.execute.side_effect = [mock_job_result, mock_recent_result]

        event = await record_tracking_event(
            db=mock_db,
            tracking_id=str(self.tracking_id),
            event_type="open",
        )

        self.assertIsNone(event)
        mock_db.add.assert_not_called()
        mock_db.commit.assert_not_called()

    async def test_record_tracking_event_click_success(self):
        """Link click records EmailTrackingEvent with link_url in event_data."""
        mock_db = AsyncMock()
        mock_db.add = MagicMock()

        mock_job_result = MagicMock()
        mock_job_result.scalar_one_or_none.return_value = self.mock_job
        mock_db.execute.return_value = mock_job_result

        target_url = "https://www.gtmer.ai/pricing"
        event = await record_tracking_event(
            db=mock_db,
            tracking_id=str(self.tracking_id),
            event_type="click",
            link_url=target_url,
            user_agent="Chrome/Test",
            ip="10.0.0.1",
        )

        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "click")
        self.assertEqual(event.event_data["link_url"], target_url)
        self.assertEqual(event.event_data["user_agent"], "Chrome/Test")
        self.assertEqual(event.event_data["ip"], "10.0.0.1")

        mock_db.add.assert_called_once()
        mock_db.commit.assert_called_once()

    async def test_record_tracking_event_job_not_found(self):
        """Non-existent tracking_id safely returns None without error."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        event = await record_tracking_event(
            db=mock_db,
            tracking_id=str(uuid.uuid4()),
            event_type="open",
        )
        self.assertIsNone(event)
        mock_db.add.assert_not_called()

    @patch("app.api.tracking.record_tracking_event")
    def test_endpoint_track_open_returns_pixel(self, mock_record):
        """GET /t/o/{tracking_id}.png returns 1x1 PNG and calls record_tracking_event."""
        mock_record.return_value = AsyncMock()

        response = self.client.get(f"/t/o/{self.tracking_id}.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.content, PIXEL_PNG)

    @patch("app.api.tracking.record_tracking_event")
    def test_endpoint_track_click_redirects_with_tid(self, mock_record):
        """GET /t/c/{tracking_id}/{hash} redirects cleanly by default and appends ?tid= only when enabled."""
        from app.config import settings
        mock_record.return_value = AsyncMock()

        target_url = "https://www.gtmer.ai/pricing"
        response = self.client.get(
            f"/t/c/{self.tracking_id}/7a02bab2",
            params={"url": target_url},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        location = response.headers.get("location", "")
        self.assertEqual(location, target_url)

        with patch.object(settings, "APPEND_TID_ON_CLICK_REDIRECT", True):
            resp_tid = self.client.get(
                f"/t/c/{self.tracking_id}/7a02bab2",
                params={"url": target_url},
                follow_redirects=False,
            )
            self.assertEqual(resp_tid.status_code, 302)
            loc_tid = resp_tid.headers.get("location", "")
            self.assertTrue(loc_tid.startswith("https://www.gtmer.ai/pricing"))
            self.assertIn(f"tid={self.tracking_id}", loc_tid)

    @patch("app.api.tracking.record_tracking_event")
    def test_endpoint_internal_track_event(self, mock_record):
        """POST /internal/track-event records event and returns event_id."""
        mock_event = MagicMock()
        mock_event.id = uuid.uuid4()
        mock_record.return_value = mock_event

        payload = {
            "tracking_id": str(self.tracking_id),
            "event_type": "click",
            "link_url": "https://www.gtmer.ai/pricing",
            "user_agent": "TestAgent",
            "ip": "127.0.0.1",
        }
        response = self.client.post("/internal/track-event", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["event_id"], str(mock_event.id))


if __name__ == "__main__":
    unittest.main()
