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
from fastapi.responses import Response, RedirectResponse, HTMLResponse
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.database import get_db
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.email_draft import EmailDraft
from app.models.email_suppression import EmailSuppression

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
    raw_tid = str(tracking_id or "").strip()
    if raw_tid.lower().endswith((".png", ".gif")):
        raw_tid = raw_tid.rsplit(".", 1)[0]
    try:
        tid = uuid.UUID(raw_tid)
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
                        EmailDraft.ai_metadata["tracking_id"].astext == raw_tid,
                        EmailDraft.context_snapshot["tracking_id"].astext == raw_tid,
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

        if event_type == "click":
            await _maybe_reengage_on_click(
                db=db,
                job=job,
                link_url=link_url or payload_data.get("link_url"),
            )

        return event
    except Exception as exc:
        logger.error(f"Failed to record tracking event for tid={tracking_id}: {exc}", exc_info=True)
        await db.rollback()
        return None


async def _maybe_reengage_on_click(
    db: AsyncSession,
    job: EmailSendJob,
    link_url: Optional[str] = None,
) -> bool:
    """Re-open sending for a soft-stopped lead when they intentionally click a tracked link."""
    try:
        from app.models.local_lead import LocalLead
        try:
            from app.api.policy import get_effective_policy
            eff_pol = await get_effective_policy(
                str(job.client_id),
                str(job.project_id) if job.project_id else None,
                db=db,
            )
            fua = (eff_pol or {}).get("follow_up_automation") or {}
            if not fua.get("reengage_on_click", True):
                return False
        except Exception:
            pass

        rcpt_low = (job.recipient_email or "").strip().lower()
        conds = [LocalLead.id == job.record_id] if job.record_id else []
        if rcpt_low:
            conds.append(LocalLead.email == rcpt_low)
        if not conds:
            return False

        leads = (await db.execute(
            select(LocalLead).where(LocalLead.client_id == job.client_id, or_(*conds))
        )).scalars().all()

        sups = []
        if rcpt_low:
            sups = (await db.execute(
                select(EmailSuppression).where(
                    EmailSuppression.client_id == job.client_id,
                    EmailSuppression.email == rcpt_low,
                )
            )).scalars().all()

        # Never override bounces, one-click unsubscribe links, or explicit hard opt-outs
        if any(s.source not in ("negative_closure_sent",) for s in sups):
            return False

        stages = {
            (ld.custom_fields or {}).get("_neg_followup_state", {}).get("stage")
            for ld in leads
            if isinstance(ld.custom_fields, dict)
        }
        if "hard_stopped" in stages:
            return False

        has_closure_sup = any(s.source == "negative_closure_sent" for s in sups)
        if not has_closure_sup and not (stages & {"stopped", "closure_pending", "closure_drafted"}):
            return False

        for s in sups:
            if s.source == "negative_closure_sent":
                await db.delete(s)

        now_iso = datetime.now(timezone.utc).isoformat()
        for ld in leads:
            cf = dict(ld.custom_fields or {})
            cf["_neg_followup_state"] = {
                "stage": "reengaged_pending",
                "trigger": "click",
                "clicked_url": str(link_url or "")[:300],
                "trigger_job_id": str(job.id),
                "triggered_at": now_iso,
            }
            ld.custom_fields = cf
            flag_modified(ld, "custom_fields")

        await db.commit()

        try:
            from app.services.email_queue_service import EmailQueueService
            for ld in leads:
                await EmailQueueService.enqueue_if_idle(
                    record_id=str(ld.id),
                    project_id=str(ld.project_id or job.project_id),
                    client_id=str(job.client_id),
                    email_type="follow_up",
                    priority=15,
                )
        except Exception as eq_err:
            logger.debug(f"Click re-engagement queued for periodic scanner ({eq_err})")

        logger.info(f"🔓 Link click re-engaged stopped lead {rcpt_low or job.record_id} ({link_url or ''})")
        return True
    except Exception as exc:
        logger.warning(f"Click re-engagement check failed (non-fatal): {exc}")
        return False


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


@router.get("/t/o/{tracking_id}", summary="Open tracking pixel alternative", include_in_schema=False)
@router.get("/t/o/{tracking_id}.png", summary="Open tracking pixel", include_in_schema=False)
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

    # Propagate tracking_id only when explicitly enabled (some WordPress/WAF targets 404 on unknown ?tid=)
    redirect_url = url
    if getattr(settings, "APPEND_TID_ON_CLICK_REDIRECT", False):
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


async def record_unsubscribe(
    db: AsyncSession,
    tracking_id: str,
    user_agent: Optional[str] = None,
    ip: Optional[str] = None,
) -> Dict[str, Any]:
    """Record an unsubscribe tracking event and suppress the recipient email."""
    try:
        tid = uuid.UUID(str(tracking_id).strip())
    except (ValueError, AttributeError):
        return {"success": False, "message": "Invalid tracking_id"}

    job = (await db.execute(
        select(EmailSendJob).where(
            or_(EmailSendJob.tracking_id == tid, EmailSendJob.id == tid)
        )
    )).scalar_one_or_none()

    if not job:
        draft = (await db.execute(
            select(EmailDraft).where(
                or_(
                    EmailDraft.ai_metadata["tracking_id"].astext == str(tracking_id),
                    EmailDraft.context_snapshot["tracking_id"].astext == str(tracking_id),
                )
            ).order_by(EmailDraft.created_at.desc()).limit(1)
        )).scalar_one_or_none()
        if draft:
            job = (await db.execute(
                select(EmailSendJob)
                .where(EmailSendJob.email_draft_id == draft.id)
                .order_by(EmailSendJob.created_at.desc())
                .limit(1)
            )).scalar_one_or_none()

    if not job:
        logger.warning(f"Unsubscribe: EmailSendJob not found for tid={tracking_id}")
        return {"success": False, "message": "Send job not found"}

    recipient = (job.recipient_email or "").strip().lower()
    payload_data: Dict[str, Any] = {}
    if user_agent:
        payload_data["user_agent"] = str(user_agent)[:300]
    if ip:
        payload_data["ip"] = str(ip)[:100]

    event = EmailTrackingEvent(
        client_id=job.client_id,
        send_job_id=job.id,
        email_draft_id=job.email_draft_id,
        record_id=job.record_id,
        event_type="unsubscribe",
        event_data=payload_data,
    )
    db.add(event)

    already_suppressed = False
    if recipient:
        existing_sup = (await db.execute(
            select(EmailSuppression).where(
                EmailSuppression.client_id == job.client_id,
                EmailSuppression.email == recipient,
            ).limit(1)
        )).scalar_one_or_none()
        if existing_sup:
            already_suppressed = True
        else:
            db.add(EmailSuppression(
                client_id=job.client_id,
                email=recipient,
                reason="unsubscribe",
                source="tracking_link",
                notes=f"One-click unsubscribe via tracking_id={tracking_id}",
            ))

    await db.commit()
    logger.info(f"Recorded unsubscribe for {recipient or tracking_id} (job={job.id})")
    return {
        "success": True,
        "email": recipient,
        "already_suppressed": already_suppressed,
    }


@router.get("/t/u/{tracking_id}", summary="Unsubscribe confirmation page", include_in_schema=False)
@router.get("/t/u/{tracking_id}/", summary="Unsubscribe confirmation page trailing slash", include_in_schema=False)
async def unsubscribe_get(
    tracking_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Handle recipient clicking the unsubscribe link in an email."""
    ua = request.headers.get("user-agent", "")
    ip = request.client.host if request.client else ""
    res = await record_unsubscribe(db=db, tracking_id=tracking_id, user_agent=ua, ip=ip)
    msg = (
        "You have been unsubscribed and will no longer receive outreach emails from us."
        if res.get("success")
        else "This unsubscribe link is invalid or has already expired."
    )
    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Unsubscribe</title></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:480px;margin:64px auto;padding:24px;text-align:center;color:#1e293b;">
  <h2 style="margin-bottom:8px;">Email Preferences Updated</h2>
  <p style="color:#475569;line-height:1.6;">{msg}</p>
</body></html>"""
    return HTMLResponse(content=html, status_code=200)


@router.post("/t/u/{tracking_id}", summary="RFC 8058 one-click unsubscribe", include_in_schema=False)
@router.post("/t/u/{tracking_id}/", summary="RFC 8058 one-click unsubscribe trailing slash", include_in_schema=False)
async def unsubscribe_post(
    tracking_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Handle RFC 8058 one-click POST unsubscribe from mail clients (Gmail/Yahoo/Outlook)."""
    ua = request.headers.get("user-agent", "")
    ip = request.client.host if request.client else ""
    res = await record_unsubscribe(db=db, tracking_id=tracking_id, user_agent=ua, ip=ip)
    return {
        "success": bool(res.get("success")),
        "status": "unsubscribed" if res.get("success") else "not_found",
        "email": res.get("email"),
    }
