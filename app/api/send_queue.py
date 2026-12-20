"""
Email Service - Send Queue Control API
Endpoints to monitor and control the email send worker.
"""
import logging
import uuid as _uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional
from sqlalchemy import select

from app.core.auth import get_current_user, get_admin_user, ServiceUser
from app.database import AsyncSessionFactory
from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.email_suppression import EmailSuppression
from app.models.sender_identity import SenderIdentity
from app.services.email_sender_service import EmailSenderService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/send-queue", tags=["Email Send Queue"])


# ── Schemas ────────────────────────────────────────

class EnqueueDraftRequest(BaseModel):
    draft_id: str
    project_id: str
    record_id: str
    client_id: str
    subject: str
    body: str
    email_type: str = "cold_outreach"
    version: int = 1
    tone: str = "professional"
    recipient_email: str
    recipient_name: Optional[str] = ""


# ── Endpoints ──────────────────────────────────────

@router.get("/stats")
async def send_stats(
    project_id: Optional[str] = Query(None, description="Filter stats by project"),
    user: ServiceUser = Depends(get_current_user),
):
    return await EmailSenderService.get_stats(
        project_id=project_id or "",
        client_id=str(user.client_id),
    )


@router.get("/log")
async def send_log(
    limit: int = 50,
    project_id: Optional[str] = Query(None, description="Filter log by project"),
    user: ServiceUser = Depends(get_current_user),
):
    entries = await EmailSenderService.get_log(
        limit=min(limit, 200),
        project_id=project_id or "",
        client_id=str(user.client_id),
    )
    return {"log": entries, "total": len(entries)}


async def _get_client_active_senders(
    db,
    client_id: _uuid.UUID,
    project_id: Optional[str],
) -> list[SenderIdentity]:
    """Return active senders belonging to client_id, optionally scoped to project_id."""
    if project_id:
        try:
            pid = _uuid.UUID(project_id)
            from app.models.campaign_sender import CampaignSender
            q = select(SenderIdentity).join(
                CampaignSender, SenderIdentity.id == CampaignSender.sender_id
            ).where(
                CampaignSender.project_id == pid,
                SenderIdentity.client_id == client_id,
                SenderIdentity.is_active == True,
            )
            return (await db.execute(q)).scalars().all()
        except ValueError:
            pass
    q = select(SenderIdentity).where(
        SenderIdentity.client_id == client_id,
        SenderIdentity.is_active == True,
    )
    return (await db.execute(q)).scalars().all()


def _assert_client_access(user: ServiceUser, client_id: str) -> None:
    """Ensure the authenticated user owns the target client_id."""
    if str(user.client_id) != str(client_id):
        raise HTTPException(403, "Forbidden: cannot access another account's send queue")


@router.get("/jobs")
async def list_jobs(
    status: Optional[str] = Query(None, description="Filter by status: queued, sending, failed, sent"),
    project_id: Optional[str] = Query(None, description="Filter by project"),
    limit: int = Query(50, le=200),
    user: ServiceUser = Depends(get_current_user),
):
    """List send jobs filtered by status and/or project for the current account."""
    async with AsyncSessionFactory() as db:
        from sqlalchemy import and_
        filters = [EmailSendJob.client_id == user.client_id]
        if status:
            # "queued" includes retry
            if status == "queued":
                filters.append(EmailSendJob.status.in_(["queued", "retry"]))
            else:
                filters.append(EmailSendJob.status == status)
        if project_id:
            try:
                filters.append(EmailSendJob.project_id == _uuid.UUID(project_id))
            except ValueError:
                raise HTTPException(400, "Invalid project ID format")
        q = (
            select(EmailSendJob)
            .where(and_(*filters))
            .order_by(EmailSendJob.created_at.desc())
            .limit(limit)
        )
        result = await db.execute(q)
        rows = result.scalars().all()

        # Load sender identities to populate sender email and domain
        s_ids = list({j.sender_id for j in rows if j.sender_id})
        senders_by_id = {}
        if s_ids:
            s_res = await db.execute(
                select(SenderIdentity).where(
                    SenderIdentity.id.in_(s_ids),
                    SenderIdentity.client_id == user.client_id,
                )
            )
            senders_by_id = {s.id: s for s in s_res.scalars().all()}

    jobs = []
    for j in rows:
        snd = senders_by_id.get(j.sender_id)
        jobs.append({
            "id": str(j.id),
            "status": j.status,
            "recipient_email": j.recipient_email,
            "recipient_name": j.recipient_name or "",
            "project_id": str(j.project_id) if j.project_id else None,
            "email_draft_id": str(j.email_draft_id),
            "sender_id": str(j.sender_id) if j.sender_id else None,
            "sender_email": snd.email if snd else "",
            "sender_domain": (snd.domain or (snd.email.split("@")[1] if snd and "@" in snd.email else "")) if snd else "",
            "attempt_count": j.retry_count,
            "max_attempts": j.max_attempts,
            "scheduled_at": j.scheduled_at.isoformat() if j.scheduled_at else None,
            "actual_sent_at": j.sent_at.isoformat() if j.sent_at else None,
            "error_message": j.error_message or "",
            "smtp_response": j.smtp_response or {},
            "created_at": j.created_at.isoformat() if j.created_at else None,
        })
    return {"jobs": jobs, "total": len(jobs), "status_filter": status}


@router.get("/health")
async def sender_health(
    project_id: Optional[str] = Query(None, description="Filter senders by project/campaign"),
    user: ServiceUser = Depends(get_current_user),
):
    """Return health summary of senders for the current account."""
    async with AsyncSessionFactory() as db:
        senders = await _get_client_active_senders(db, user.client_id, project_id)

    senders_out = []
    for s in senders:
        senders_out.append({
            "id": str(s.id),
            "email": s.email,
            "display_name": s.display_name or "",
            "domain": s.domain,
            "health_score": s.health_score,
            "smtp_status": s.smtp_status or "unknown",
            "warm_up_status": s.warm_up_status or "cold",
            "warm_up_day": s.warm_up_day or 0,
            "daily_limit": s.daily_limit,
            "is_verified": bool(s.is_verified),
            "is_active": bool(s.is_active),
            "dns_status": s.dns_records or {},
        })
    return {"senders": senders_out, "total": len(senders_out)}


@router.get("/senders/health")
async def sender_circuit_health(
    project_id: Optional[str] = Query(None, description="Filter senders by project/campaign"),
    user: ServiceUser = Depends(get_current_user),
):
    """Return circuit-breaker health state per sender for the current account."""
    async with AsyncSessionFactory() as db:
        senders = await _get_client_active_senders(db, user.client_id, project_id)

    circuit_out = []
    for s in senders:
        # Basic circuit state derived from smtp_status and health_score
        state = "closed"  # healthy
        if s.smtp_status in ("disconnected", "error"):
            state = "open"  # tripped
        elif s.health_score is not None and s.health_score < 50:
            state = "half_open"  # recovering

        circuit_out.append({
            "sender_id": str(s.id),
            "email": s.email,
            "state": state,
            "health_score": s.health_score,
            "smtp_status": s.smtp_status or "unknown",
        })
    return {"senders": circuit_out, "total": len(circuit_out)}



@router.get("/client-status/{client_id}")
async def client_send_status(
    client_id: str,
    user: ServiceUser = Depends(get_current_user),
):
    """Return sending pause/resume state for a client."""
    _assert_client_access(user, client_id)
    try:
        r = await EmailSenderService.get_redis()
        pause_key = f"gtmr:send_paused:{client_id}"
        is_paused = await r.exists(pause_key)
        paused_at = await r.get(f"{pause_key}:time")
    except Exception:
        is_paused = False
        paused_at = None

    return {
        "client_id": client_id,
        "paused": bool(is_paused),
        "paused_at": paused_at,
    }


@router.post("/pause/{client_id}")
async def pause_sending(
    client_id: str,
    user: ServiceUser = Depends(get_current_user),
):
    """Pause all outgoing sends for a client."""
    _assert_client_access(user, client_id)
    try:
        r = await EmailSenderService.get_redis()
        pause_key = f"gtmr:send_paused:{client_id}"
        now_iso = datetime.now(timezone.utc).isoformat()
        await r.set(pause_key, "1")
        await r.set(f"{pause_key}:time", now_iso)
        logger.info(f"Sending paused for client {client_id[:8]}")
        return {"status": "paused", "client_id": client_id, "paused_at": now_iso}
    except Exception as e:
        raise HTTPException(500, f"Failed to pause: {e}")


@router.post("/resume/{client_id}")
async def resume_sending(
    client_id: str,
    user: ServiceUser = Depends(get_current_user),
):
    """Resume sends for a client that was paused."""
    _assert_client_access(user, client_id)
    try:
        r = await EmailSenderService.get_redis()
        pause_key = f"gtmr:send_paused:{client_id}"
        await r.delete(pause_key)
        await r.delete(f"{pause_key}:time")
        logger.info(f"Sending resumed for client {client_id[:8]}")
        return {"status": "resumed", "client_id": client_id}
    except Exception as e:
        raise HTTPException(500, f"Failed to resume: {e}")


@router.post("/start")
async def start_worker(user: ServiceUser = Depends(get_admin_user)):
    await EmailSenderService.start()
    return {"status": "started", "message": "Email send worker started"}


@router.post("/stop")
async def stop_worker(user: ServiceUser = Depends(get_admin_user)):
    await EmailSenderService.stop()
    return {"status": "stopped", "message": "Email send worker stopped"}


@router.post("/scan")
async def trigger_scan(user: ServiceUser = Depends(get_admin_user)):
    created = await EmailSenderService.scan_for_sendable()
    return {"created": created, "message": f"Created {created} send jobs from approved drafts"}


@router.post("/enqueue-draft")
async def enqueue_draft(req: EnqueueDraftRequest, user: ServiceUser = Depends(get_admin_user)):
    """
    Called by the main API when a draft is approved.
    Syncs the draft into email_db and creates a send job.
    """
    try:
        client_id = _uuid.UUID(req.client_id)
        draft_id = _uuid.UUID(req.draft_id)
        project_id = _uuid.UUID(req.project_id)
        record_id = _uuid.UUID(req.record_id)
    except ValueError:
        raise HTTPException(400, "Invalid UUID format")

    if not req.recipient_email or "@" not in req.recipient_email:
        raise HTTPException(400, "Invalid recipient email")

    from app.api.policy import get_effective_policy
    from app.services.email_verification_service import EmailVerificationService
    policy = await get_effective_policy(req.client_id, req.project_id)
    try:
        r_cache = await EmailSenderService.get_redis()
    except Exception:
        r_cache = None
    verify_res = await EmailVerificationService.verify_email(
        req.recipient_email, policy=policy, redis_client=r_cache
    )
    if not verify_res["valid"]:
        return {
            "status": "invalid_recipient",
            "reason": verify_res["reason"],
            "message": f"Recipient {req.recipient_email} failed pre-send verification ({verify_res['reason']})",
        }

    from app.services.email_service import EmailService
    is_valid, err_reason = EmailService.validate_email_content(req.subject, req.body)
    if not is_valid:
        raise HTTPException(400, f"Draft validation failed: {err_reason}")

    async with AsyncSessionFactory() as db:
        # 1. Upsert draft into email_db (sync from main API)
        existing_draft = (await db.execute(
            select(EmailDraft).where(EmailDraft.id == draft_id)
        )).scalar_one_or_none()

        if existing_draft:
            # Update existing draft to approved
            existing_draft.status = "approved"
            existing_draft.subject = req.subject
            existing_draft.body = req.body
        else:
            # Insert new draft
            draft = EmailDraft(
                id=draft_id,
                project_id=project_id,
                record_id=record_id,
                client_id=client_id,
                version=req.version,
                email_type=req.email_type,
                subject=req.subject,
                body=req.body,
                tone=req.tone,
                status="approved",
                created_by=user.user_id,
            )
            db.add(draft)

        await db.flush()

        # 2. Select rotated sender via EmailRotationService
        from app.services.email_rotation_service import EmailRotationService
        draft_s_id = getattr(existing_draft, "sender_id", None) if existing_draft else None
        sender = await EmailRotationService.select_sender_for_email(
            db=db,
            project_id=project_id,
            client_id=client_id,
            recipient_email=req.recipient_email,
            record_id=record_id,
            draft_sender_id=draft_s_id,
            enforce_limits=True,
        )

        if not sender:
            await db.commit()
            raise HTTPException(
                422,
                f"No active, verified, or capacity-available sender for campaign {str(project_id)[:8]}. "
                "Draft synced but not queued for send."
            )

        # 3. Check suppression
        suppressed = (await db.execute(
            select(EmailSuppression).where(
                EmailSuppression.email == req.recipient_email.lower(),
                EmailSuppression.client_id == client_id,
            ).limit(1)
        )).scalar_one_or_none()

        if suppressed:
            await db.commit()
            return {
                "status": "suppressed",
                "message": f"Recipient {req.recipient_email} is suppressed",
            }

        # 4. Check no existing active send job for this draft
        existing_job = (await db.execute(
            select(EmailSendJob).where(
                EmailSendJob.email_draft_id == draft_id,
                EmailSendJob.status.in_(["queued", "sending", "retry"]),
            ).limit(1)
        )).scalar_one_or_none()

        if existing_job:
            await db.commit()
            return {
                "status": "already_queued",
                "job_id": str(existing_job.id),
                "message": "Send job already exists for this draft",
            }

        # 5. Create send job
        existing_tracking_id = None
        if existing_draft and existing_draft.ai_metadata:
            tid = existing_draft.ai_metadata.get("tracking_id")
            if tid:
                try:
                    existing_tracking_id = UUID(str(tid))
                except Exception:
                    pass
        if not existing_tracking_id and existing_draft and existing_draft.context_snapshot:
            tid = existing_draft.context_snapshot.get("tracking_id")
            if tid:
                try:
                    existing_tracking_id = UUID(str(tid))
                except Exception:
                    pass

        job_kwargs = {
            "client_id": client_id,
            "project_id": project_id,
            "email_draft_id": draft_id,
            "sender_id": sender.id,
            "record_id": record_id,
            "recipient_email": req.recipient_email.lower(),
            "recipient_name": req.recipient_name or "",
            "status": "queued",
        }
        if existing_tracking_id:
            job_kwargs["tracking_id"] = existing_tracking_id

        job = EmailSendJob(**job_kwargs)
        db.add(job)
        await db.commit()

        logger.info(
            f"✅ Enqueued draft {str(draft_id)[:8]} → {req.recipient_email} "
            f"via sender {sender.email}"
        )

        return {
            "status": "queued",
            "job_id": str(job.id),
            "sender_email": sender.email,
            "recipient_email": req.recipient_email,
            "message": "Draft synced and send job created",
        }


@router.post("/retry/{job_id}")
async def retry_job(job_id: str, user: ServiceUser = Depends(get_current_user)):
    try:
        job_uuid = _uuid.UUID(job_id)
    except ValueError:
        raise HTTPException(400, "Invalid job ID format")

    async with AsyncSessionFactory() as db:
        job = (await db.execute(
            select(EmailSendJob).where(
                EmailSendJob.id == job_uuid,
                EmailSendJob.client_id == user.client_id,
            )
        )).scalar_one_or_none()

        if not job:
            raise HTTPException(404, "Job not found")

        job.status = "queued"
        job.retry_count = 0
        job.error_message = None
        await db.commit()

    return {"status": "success", "message": f"Job {job_id} has been re-queued for sending"}


@router.post("/retry-all-failed")
async def retry_all_failed(
    project_id: str = Query(..., description="Project ID to retry failed jobs for"),
    user: ServiceUser = Depends(get_current_user),
):
    try:
        project_uuid = _uuid.UUID(project_id)
    except ValueError:
        raise HTTPException(400, "Invalid project ID format")

    async with AsyncSessionFactory() as db:
        q = select(EmailSendJob).where(
            EmailSendJob.project_id == project_uuid,
            EmailSendJob.client_id == user.client_id,
            EmailSendJob.status == "failed",
        )
        jobs = (await db.execute(q)).scalars().all()

        if not jobs:
            return {"status": "success", "message": "No failed jobs found for this project", "count": 0}

        for job in jobs:
            job.status = "queued"
            job.retry_count = 0
            job.error_message = None

        await db.commit()
        count = len(jobs)

    return {"status": "success", "message": f"Re-queued {count} failed jobs for sending", "count": count}

