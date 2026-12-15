"""
GTMR Email Service - Analytics Integration Client
Calls the analytics service to prepare emails with tracking (pixel + link rewriting).
"""
import logging
from typing import Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)
ANALYTICS_URL = getattr(settings, "ANALYTICS_SERVICE_URL", "http://analytics-service:8003")
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


def _resolve_analytics_url() -> str:
    url = (getattr(settings, "ANALYTICS_SERVICE_URL", None) or "").strip()
    if not url or "analytics-service:8003" in url:
        gtmr_url = getattr(settings, "GTMR_API_URL", "") or ""
        if "dev.gtmer.ai" in gtmr_url:
            return "https://dev.gtmer.ai/analytics-service"
        return "http://gtmer-alb-dev-1395471803.ap-south-1.elb.amazonaws.com/analytics-service"
    return url.rstrip("/")


class AnalyticsClient:
    """HTTP client to integrate with the analytics microservice."""

    async def prepare_email(
        self,
        html_body: str,
        token: str,
        record_id: Optional[str] = None,
        project_id: Optional[str] = None,
        email_send_job_id: Optional[str] = None,
        tracking_id: Optional[str] = None,
        subject: Optional[str] = None,
        campaign_id: Optional[str] = None,
    ) -> Optional[dict]:
        """
        Call analytics service to:
        1. Generate a tracking pixel
        2. Rewrite all links in the HTML body to tracked versions
        Returns the modified HTML with pixel + tracked links, or None on failure.
        """
        try:
            payload = {
                "html_body": html_body,
                "subject": subject,
                "record_id": record_id,
                "project_id": project_id,
                "email_send_job_id": email_send_job_id,
                "tracking_id": tracking_id,
                "campaign_id": campaign_id,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            }
            base_url = _resolve_analytics_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(
                    f"{base_url}/api/emails/prepare",
                    json=payload,
                    headers=headers,
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            logger.warning(f"Analytics prepare_email failed (non-fatal): {e}")
            return None

    async def register_identity_map(
        self,
        tracking_id: str,
        project_id: str,
        client_id: str,
        created_at: Optional[int] = None,
    ) -> bool:
        """Register tracking_id with its project_id and client_id in Analytics DB."""
        import time
        try:
            base_url = _resolve_analytics_url()
            endpoint = f"{base_url}/track/register" if not base_url.endswith("/track") else f"{base_url}/register"
            payload = {
                "tracking_id": str(tracking_id),
                "project_id": str(project_id),
                "client_id": str(client_id),
                "created_at": created_at or int(time.time()),
            }
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(
                    endpoint,
                    json=payload,
                )
                return resp.status_code in (200, 201)
        except Exception as e:
            logger.warning(f"Analytics register_identity_map failed (non-fatal): {e}")
            return False


analytics_client = AnalyticsClient()
