"""
GTMR Email Service - GTMR API Client
Internal HTTP client for fetching lead data, soul, and crawl content
from the main GTMR API over the Docker network.
"""
import logging
from typing import Dict, Any, List, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Long timeout for AI-heavy endpoints
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class GTMRClient:
    """HTTP client for the main GTMR API (service-to-service calls)."""

    def __init__(self):
        self.base_url = settings.GTMR_API_URL
        self.service_key = settings.GTMR_SERVICE_KEY
        self._cached_api_url = None

    def _is_disabled(self) -> bool:
        """Disable all external CRM/GTMR calls when running standalone."""
        return bool(getattr(settings, "STANDALONE_MODE", True)) or not (self.base_url or "").strip()

    async def _get_api_url(self) -> str:
        """Resolve active API URL dynamically (port 18000 vs 8000) and cache indefinitely."""
        if "127.0.0.1" not in self.base_url and "localhost" not in self.base_url:
            return self.base_url

        if self._cached_api_url:
            return self._cached_api_url

        for port in ["8008", "18000", "8000"]:
            url = f"http://127.0.0.1:{port}/api/v1"
            try:
                async with httpx.AsyncClient(timeout=1.0) as client:
                    resp = await client.get(f"{url}/health")
                    if resp.status_code == 200:
                        self._cached_api_url = url
                        logger.info(f"Dynamically resolved active core API Gateway to {url}")
                        return url
            except Exception:
                continue

        return self.base_url

    def mark_url_failed(self):
        """Reset the cached URL when encountering a connection error to force a re-probe."""
        self._cached_api_url = None

    def _headers(self, token: str = None) -> dict:
        """Use the user's JWT for authenticated calls, or service key for internal."""
        if token:
            return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if self.service_key:
            return {"Authorization": f"Bearer {self.service_key}", "Content-Type": "application/json"}
        return {"Content-Type": "application/json"}

    async def get_record(self, project_id: str, record_id: str, token: str = None) -> Optional[Dict]:
        """Fetch a single lead record with all data."""
        if self._is_disabled():
            return None
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/projects/{project_id}/records/{record_id}",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                return resp.json()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch record {record_id[:8]} (connection failure): {e}")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch record {record_id[:8]}: {e}")
            return None

    async def get_bulk_records(self, record_ids: List[str], token: str = None) -> List[Dict]:
        """Fetch bulk records to get lead names and emails."""
        if not record_ids or self._is_disabled():
            return []
            
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(
                    f"{api_url}/records/bulk",
                    json={"record_ids": record_ids},
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                return resp.json()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch bulk records (connection failure): {e}")
            return [{"id": r, "name": f"Client Error: {str(e)}"} for r in record_ids]
        except Exception as e:
            logger.error(f"Failed to fetch bulk records: {e}")
            return [{"id": r, "name": f"Client Error: {str(e)}"} for r in record_ids]

    async def get_soul(self, project_id: str, token: str = None) -> Optional[Dict]:
        """Fetch the effective soul (project-level or client-level)."""
        if self._is_disabled():
            return None
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/soul/projects/{project_id}",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("soul")
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch soul for project {project_id[:8]} (connection failure): {e}")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch soul for project {project_id[:8]}: {e}")
            return None

    async def get_notes(self, project_id: str, record_id: str, token: str = None) -> List[str]:
        """Fetch activity notes for a lead."""
        if self._is_disabled():
            return []
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/projects/{project_id}/records/{record_id}/notes/",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                notes = data.get("notes", [])
                return [f"[{n.get('note_type', 'note').upper()}] {n.get('content', '')[:300]}" for n in notes[:10]]
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch notes for {record_id[:8]} (connection failure): {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to fetch notes for {record_id[:8]}: {e}")
            return []

    async def get_projects(self, token: str = None) -> List[Dict]:
        """Fetch all active projects (for scanning)."""
        if self._is_disabled():
            return []
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/projects/",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("projects", data) if isinstance(data, dict) else data
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch projects (connection failure): {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to fetch projects: {e}")
            return []

    async def get_records_for_scan(
        self, project_id: str, token: str = None, limit: int = 100, offset: int = 0
    ) -> List[Dict]:
        """Fetch records from a project for email queue scanning."""
        if self._is_disabled():
            return []
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/projects/{project_id}/records/",
                    params={"limit": limit, "offset": offset},
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("records", [])
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch records for project {project_id[:8]} (connection failure): {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to fetch records for project {project_id[:8]}: {e}")
            return []

    async def get_website_pages(self, website_id: str, token: str = None) -> List[Dict]:
        """Fetch crawled website pages for a lead."""
        if self._is_disabled():
            return []
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/firecrawl/websites/{website_id}",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("pages", [])
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch website {website_id} (connection failure): {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to fetch website {website_id}: {e}")
            return []

    async def get_page_content(self, page_id: str, token: str = None) -> Optional[Dict]:
        """Fetch content for a single crawled page."""
        if self._is_disabled():
            return None
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.get(
                    f"{api_url}/firecrawl/pages/{page_id}",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("page", data)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to fetch page {page_id} (connection failure): {e}")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch page {page_id}: {e}")
            return None

    async def get_service_token(self, client_id: str) -> Optional[str]:
        """Get a service JWT for background operations (disabled in standalone mode)."""
        if self._is_disabled():
            return None
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(
                    f"{api_url}/internal/service-token",
                    json={"service_key": self.service_key, "client_id": client_id},
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                data = resp.json()
                return data.get("access_token")
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.mark_url_failed()
            logger.error(f"Failed to get service token (connection failure): {e}")
            return None
        except Exception as e:
            logger.error(f"Failed to get service token: {e}")
            return None

    async def get_sender_name(self, token: str = None) -> str:
        """Fetch the logged-in user's full name for use in email signatures.
        Falls back to 'The Team' if unavailable so email generation never fails."""
        if self._is_disabled():
            return "The Team"
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
                resp = await client.get(
                    f"{api_url}/auth/me",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                data = resp.json()
                full_name = data.get("full_name") or data.get("name") or ""
                return full_name.strip() if full_name.strip() else "The Team"
        except Exception as e:
            logger.warning(f"Could not fetch sender name, using fallback: {e}")
            return "The Team"

    async def get_sender_profile(self, token: str = None) -> dict:
        """Fetch the logged-in user's profile for email signature and variables."""
        if self._is_disabled():
            return {}
        try:
            api_url = await self._get_api_url()
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
                resp = await client.get(
                    f"{api_url}/auth/me",
                    headers=self._headers(token),
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as e:
            logger.warning(f"Could not fetch sender profile: {e}")
            return {}




    async def consume_ai_tokens(
        self, client_id: str, input_tokens: int, output_tokens: int, model: str,
        ai_function: str, latency_ms: int = 0, reference_id: str = None,
        project_id: str = None, idempotency_key: str = None
    ) -> float:
        """Log AI usage and deduct fractional tokens via Core API (no-op in standalone mode)."""
        if self._is_disabled():
            return 0.0
        import asyncio
        import httpx

        billing_timeout = httpx.Timeout(5.0, connect=3.0)
        api_url = await self._get_api_url()
        token = await self.get_service_token(client_id)
        if not token:
            logger.error("Failed to get service token for AI consumption")
            raise RuntimeError("Failed to get service token")

        payload = {
            "client_id": client_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "model": model,
            "ai_function": ai_function,
            "latency_ms": latency_ms,
            "reference_id": reference_id,
            "project_id": project_id,
            "idempotency_key": idempotency_key,
        }

        last_exc = None
        for attempt in range(1, 4):
            try:
                async with httpx.AsyncClient(timeout=billing_timeout) as client:
                    resp = await client.post(
                        f"{api_url}/internal/credits/consume",
                        json=payload,
                        headers=self._headers(token),
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    return float(data.get("billed_cost_usd", 0.0))
            except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPStatusError) as e:
                last_exc = e
                if attempt < 3:
                    await asyncio.sleep(0.5 * attempt)
            except Exception as e:
                last_exc = e
                break

        logger.error(f"Failed to consume AI tokens after retries: {last_exc}")
        raise last_exc or RuntimeError("Failed to consume AI tokens")

# Singleton
gtmr_client = GTMRClient()
