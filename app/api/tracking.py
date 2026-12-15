"""
GTMR Email Service - Email Tracking API
Handles open tracking pixels, click redirects, and inter-service tracking event ingestion.
Persists events directly into email_db (EmailTrackingEvent).
"""
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import Response, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.database import get_db
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.email_draft import EmailDraft

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Email Tracking"])

# 1x1 transparent PNG
PIXEL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TrackEventRequest(BaseModel):
    tracking_id: str
    event_type: str
    link_url: Optional[str] = None
    user_agent: Optional[str] = None
    ip: Optional[str] = None
    event_data: Optional[Dict[str, Any]] = None


async def record_tracking_event(
    db: AsyncSession,
    tracking_id: str,
    event_type: str,
    link_url: Optional[str] = None,
    user_agent: Optional[str] = None,
    ip: Optional[str] = None,
    event_data: Optional[Dict[str, Any]] = None,
) -> Optional[EmailTrackingEvent]:
    """
    Look up EmailSendJob in email_db and record an EmailTrackingEvent.
    Deduplicates opens occurring within 10 seconds.
    """
    try:
        tid = uuid.UUID(str(tracking_id).strip())
    except (ValueError, AttributeError):
        logger.warning(f"Invalid tracking_id format: {tracking_id}")
        return None

    try:
        job = (await db.execute(
            select(EmailSendJob).where(
                or_(EmailSendJob.tracking_id == tid, EmailSendJob.id == tid)
            )
        )).scalar_one_or_none()

        if not job:
            # Fallback: look up draft by tracking_id in ai_metadata or context_snapshot
            draft_res = await db.execute(
                select(EmailDraft).where(
                    or_(
                        EmailDraft.ai_metadata["tracking_id"].astext == str(tracking_id),
                        EmailDraft.context_snapshot["tracking_id"].astext == str(tracking_id),
                    )
                ).order_by(EmailDraft.created_at.desc()).limit(1)
            )
            draft = draft_res.scalar_one_or_none()
            if draft:
                job = (await db.execute(
                    select(EmailSendJob).where(EmailSendJob.email_draft_id == draft.id).order_by(EmailSendJob.created_at.desc()).limit(1)
                )).scalar_one_or_none()

        if not job:
            logger.warning(f"EmailSendJob not found in email_db for tracking_id: {tracking_id}")
            return None

        # Deduplicate opens within 10 seconds (e.g. proxy pre-fetchers or duplicated connections)
        if event_type == "open":
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=10)
            recent_open = (await db.execute(
                select(EmailTrackingEvent.id).where(
                    EmailTrackingEvent.send_job_id == job.id,
                    EmailTrackingEvent.event_type == "open",
                    EmailTrackingEvent.created_at >= cutoff,
                ).limit(1)
            )).scalar_one_or_none()

            if recent_open:
                logger.info(f"Deduplicated recent open for job {job.id}")
                return None

        payload_data = dict(event_data or {})
        if user_agent and "user_agent" not in payload_data:
            payload_data["user_agent"] = str(user_agent)[:300]
        if ip and "ip" not in payload_data:
            payload_data["ip"] = str(ip)[:100]
        if link_url and "link_url" not in payload_data:
            payload_data["link_url"] = str(link_url)[:500]

        event = EmailTrackingEvent(
            client_id=job.client_id,
            send_job_id=job.id,
            email_draft_id=job.email_draft_id,
            record_id=job.record_id,
            event_type=event_type,
            event_data=payload_data,
        )
        db.add(event)
        await db.commit()
        await db.refresh(event)
        logger.info(f"Recorded EmailTrackingEvent ({event_type}) for send_job={job.id}, event_id={event.id}")
        return event
    except Exception as exc:
        logger.error(f"Failed to record tracking event for tid={tracking_id}: {exc}", exc_info=True)
        await db.rollback()
        return None


@router.post("/internal/track-event", summary="Internal tracking event ingestion")
async def ingest_tracking_event(
    payload: TrackEventRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Internal endpoint called by gtmer-core-api or other services to record
    tracking events in the authoritative email_db.
    """
    event = await record_tracking_event(
        db=db,
        tracking_id=payload.tracking_id,
        event_type=payload.event_type,
        link_url=payload.link_url,
        user_agent=payload.user_agent,
        ip=payload.ip,
        event_data=payload.event_data,
    )
    if event:
        return {"success": True, "event_id": str(event.id)}
    return {"success": False, "message": "Event deduplicated or send job not found"}


class VisitorLocationRequest(BaseModel):
    tracking_id: str
    ip: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    country_code: Optional[str] = None
    page_url: Optional[str] = None
    visited_at: Optional[str] = None


@router.post("/internal/visitor-location", summary="Record visitor location in email_db")
@router.post("/visitor-location", summary="Record visitor location in email_db")
async def record_visitor_location(
    payload: VisitorLocationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Persist visitor location into EmailSendJob.metadata_ in email_db."""
    try:
        tid = uuid.UUID(str(payload.tracking_id).strip())
    except (ValueError, AttributeError):
        return {"success": False, "error": "Invalid tracking_id"}

    try:
        job = (await db.execute(
            select(EmailSendJob).where(
                or_(EmailSendJob.tracking_id == tid, EmailSendJob.id == tid)
            )
        )).scalar_one_or_none()

        if not job:
            # Fallback: look up draft by tracking_id in ai_metadata or context_snapshot
            draft_res = await db.execute(
                select(EmailDraft).where(
                    or_(
                        EmailDraft.ai_metadata["tracking_id"].astext == str(payload.tracking_id),
                        EmailDraft.context_snapshot["tracking_id"].astext == str(payload.tracking_id),
                    )
                ).order_by(EmailDraft.created_at.desc()).limit(1)
            )
            draft = draft_res.scalar_one_or_none()
            if draft:
                job = (await db.execute(
                    select(EmailSendJob).where(EmailSendJob.email_draft_id == draft.id).order_by(EmailSendJob.created_at.desc()).limit(1)
                )).scalar_one_or_none()

        if not job:
            logger.warning(f"EmailSendJob not found in email_db for visitor location tid={payload.tracking_id}")
            return {"success": False, "message": "EmailSendJob not found"}

        meta = dict(job.metadata_ or {})
        meta["visitor_location"] = {
            "city": payload.city,
            "region": payload.region,
            "country": payload.country,
            "country_code": payload.country_code,
            "ip": payload.ip,
            "page_url": payload.page_url,
            "visited_at": payload.visited_at or datetime.now(timezone.utc).isoformat(),
        }
        job.metadata_ = meta
        flag_modified(job, "metadata_")
        await db.commit()
        logger.info(f"Recorded visitor_location for job {job.id} (tid={payload.tracking_id}) in email_db: {payload.city}, {payload.country}")
        return {"success": True}
    except Exception as exc:
        logger.error(f"Failed to record visitor location for tid={payload.tracking_id}: {exc}", exc_info=True)
        await db.rollback()
        return {"success": False, "error": str(exc)}


@router.get("/t/o/{tracking_id}.png", summary="Open tracking pixel", include_in_schema=False)
@router.get("/t/o/{tracking_id}", summary="Open tracking pixel alternative", include_in_schema=False)
async def track_open(
    tracking_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Direct open tracking endpoint in email-service."""
    ua = request.headers.get("user-agent", "")
    ip = request.client.host if request.client else ""
    await record_tracking_event(
        db=db,
        tracking_id=tracking_id,
        event_type="open",
        user_agent=ua,
        ip=ip,
    )
    return Response(
        content=PIXEL_PNG,
        media_type="image/png",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/t/c/{tracking_id}", summary="Click redirect", include_in_schema=False)
@router.get("/t/c/{tracking_id}/{link_hash}", summary="Click redirect with hash", include_in_schema=False)
async def track_click(
    tracking_id: str,
    link_hash: str = "",
    url: str = "",
    request: Request = None,
    db: AsyncSession = Depends(get_db),
):
    """Direct click tracking endpoint in email-service."""
    if not url:
        raise HTTPException(400, "Missing URL parameter")

    ua = request.headers.get("user-agent", "") if request else ""
    ip = request.client.host if request and request.client else ""

    await record_tracking_event(
        db=db,
        tracking_id=tracking_id,
        event_type="click",
        link_url=url,
        user_agent=ua,
        ip=ip,
    )

    # Propagate tracking_id to destination URL
    redirect_url = url
    try:
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https"):
            query_dict = parse_qs(parsed.query, keep_blank_values=True)
            query_dict["tid"] = [str(tracking_id)]
            new_query = urlencode(query_dict, doseq=True)
            redirect_url = urlunparse(parsed._replace(query=new_query))
    except Exception:
        redirect_url = url

    return RedirectResponse(url=redirect_url, status_code=302)
