"""
Email Service - Email CRUD & Generation API
"""
import uuid
import json
from uuid import UUID
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.core.auth import get_current_user, ServiceUser
from app.services.email_service import EmailService
from app.services.email_queue_service import EmailQueueService
from app.core.aop_billing import auto_bill_ai_tokens

router = APIRouter(prefix="/api/emails", tags=["Emails"])

REGENERATE_STRATEGY = "async"  # "sync" | "async"

async def _get_redis():
    return await EmailQueueService.get_redis()


# ── Schemas ──

class EmailGenerateRequest(BaseModel):
    email_type: str = Field(default="cold_outreach")
    tone: str = Field(default="professional")
    custom_prompt: Optional[str] = None
    custom_instructions: Optional[str] = None
    body_instruction: Optional[str] = None
    include_website_content: bool = True
    include_activity_notes: bool = True
    max_prior_emails: int = 10

class EmailEditRequest(BaseModel):
    subject: Optional[str] = None
    body: Optional[str] = None

class EmailStatusRequest(BaseModel):
    status: str

class SpamCheckRequest(BaseModel):
    subject: str
    body: str
    email_type: str = "cold_outreach"
    project_id: Optional[str] = None

class VerifyRecipientRequest(BaseModel):
    email: str
    project_id: Optional[str] = None

class ManualDraftCreateRequest(BaseModel):
    recipient_email: str = Field(..., min_length=3, max_length=255)
    recipient_name: str = Field(default="", max_length=255)
    company_name: str = Field(default="", max_length=255)
    country: str = Field(default="", max_length=100)
    timezone: str = Field(default="", max_length=100)
    project_id: Optional[UUID] = None
    record_id: Optional[UUID] = None
    sender_id: Optional[UUID] = None
    email_type: str = Field(default="cold_outreach")
    subject: str = Field(..., min_length=1, max_length=500)
    body: str = Field(..., min_length=1)
    tone: str = Field(default="professional")
    auto_approve: bool = Field(default=False)

class EmailDraftResponse(BaseModel):
    id: UUID
    project_id: UUID
    record_id: UUID
    version: int
    email_type: str
    subject: str
    body: str
    tone: str
    prompt: Optional[str] = None
    status: str
    ai_metadata: dict = {}
    context_snapshot: dict = {}
    sent_at: Optional[datetime] = None
    created_by: Optional[UUID] = None
    created_at: datetime
    updated_at: datetime
    opens: Optional[int] = 0
    clicks: Optional[int] = 0
    replies: Optional[int] = 0
    bounces: Optional[int] = 0
    tracking_id: Optional[str] = None
    visitor_location: Optional[dict] = None
    send_status: Optional[str] = None
    class Config:
        from_attributes = True


# ── Endpoints ──

@router.get(
    "/stats",
    summary="Get all emails stats",
)
async def get_all_stats(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await EmailService.get_all_emails_with_stats(
        db, user.client_id, user.token,
        page=1, page_size=1
    )
    return {"stats": res["stats"]}


@router.get(
    "/day-stats",
    summary="Accurate email counts for a single calendar day (timezone-aware)",
)
async def get_day_stats(
    target_date: str = Query(..., alias="date", description="Target date YYYY-MM-DD (in user's local timezone)"),
    project_id: Optional[str] = Query(None, description="Optional project UUID"),
    timezone: str = Query("UTC", description="IANA timezone name, e.g. 'Asia/Kolkata'"),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return the count of emails grouped by status for a specific calendar day.
    Uses the authoritative timestamp field per status — no pagination limit, always accurate.
      sent     → sent_at
      approved → updated_at
      rejected → updated_at
      draft    → created_at
    All timestamps are converted from UTC to the supplied `timezone` before date grouping.
    """
    from datetime import date as date_type
    try:
        d = date_type.fromisoformat(target_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    pid = UUID(project_id) if project_id else None
    stats = await EmailService.get_day_stats(db, user.client_id, d, pid, timezone)
    return {"date": target_date, **stats}


@router.get(
    "/range-stats",
    summary="Accurate per-day email counts for a date range (timezone-aware)",
)
async def get_range_stats(
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    project_id: Optional[str] = Query(None, description="Optional project UUID"),
    timezone: str = Query("UTC", description="IANA timezone name, e.g. 'Asia/Kolkata'"),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return per-day accurate email stats for a date range.
    Every day in the range is included (even zero-count days) via generate_series.
    Range is capped at 365 days.
    """
    from datetime import date as date_type
    try:
        s = date_type.fromisoformat(start_date)
        e = date_type.fromisoformat(end_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    if (e - s).days > 365:
        raise HTTPException(status_code=400, detail="Date range cannot exceed 365 days")
    if s > e:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    pid = UUID(project_id) if project_id else None
    stats = await EmailService.get_range_stats(db, user.client_id, s, e, pid, timezone)
    return stats


@router.get(
    "/day-emails",
    summary="Accurate per-day paginated email list matching day-stats",
)
async def get_day_emails(
    target_date: str = Query(..., alias="date", description="Target date YYYY-MM-DD"),
    status: Optional[str] = Query(None, description="Optional status filter"),
    project_id: Optional[str] = Query(None, description="Optional project UUID"),
    timezone: str = Query("UTC", description="IANA timezone name"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from datetime import date as date_type
    try:
        d = date_type.fromisoformat(target_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    pid = UUID(project_id) if project_id else None
    return await EmailService.get_day_emails(
        db=db,
        client_id=user.client_id,
        target_date=d,
        project_id=pid,
        status=status,
        timezone_name=timezone,
        page=page,
        page_size=page_size,
        token=user.token,
    )


@router.get(
    "/all",
    summary="List all emails across projects with tracking stats",
)
async def list_all_emails(
    status: Optional[str] = None,
    email_type: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a paginated list of all emails generated by this client."""
    result = await EmailService.get_all_emails_with_stats(
        db, user.client_id, user.token,
        project_id=None,
        status=status, email_type=email_type,
        page=page, page_size=page_size
    )
    return result


@router.get(
    "/replies",
    summary="List inbound prospect replies (interested vs negative/opt-out)",
)
async def list_inbound_replies(
    sentiment: str = Query("interested", description="interested | opt_out | all"),
    limit: int = Query(100, ge=1, le=500),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return inbound replies classified into interested (positive) vs negative/opt-out."""
    from sqlalchemy import select
    from app.models.email_draft import EmailDraft
    from app.models.email_send_job import EmailSendJob
    from app.models.email_suppression import EmailSuppression
    from app.models.email_tracking_event import EmailTrackingEvent
    from app.models.local_lead import LocalLead

    evs = (await db.execute(
        select(EmailTrackingEvent)
        .where(
            EmailTrackingEvent.client_id == user.client_id,
            EmailTrackingEvent.event_type.in_(["reply", "unsubscribe"]),
        )
        .order_by(EmailTrackingEvent.created_at.desc())
        .limit(limit * 3)
    )).scalars().all()

    reply_evs = [
        ev for ev in evs
        if ev.event_type == "reply"
        or (ev.event_type == "unsubscribe" and (ev.event_data or {}).get("source") == "reply_opt_out")
    ]

    draft_ids = {ev.email_draft_id for ev in reply_evs if ev.email_draft_id}
    job_ids = {ev.send_job_id for ev in reply_evs if ev.send_job_id}
    record_ids = {ev.record_id for ev in reply_evs if ev.record_id}

    drafts_map = {}
    if draft_ids:
        for d in (await db.execute(select(EmailDraft).where(EmailDraft.id.in_(draft_ids)))).scalars().all():
            drafts_map[d.id] = d

    jobs_map = {}
    if job_ids:
        for j in (await db.execute(select(EmailSendJob).where(EmailSendJob.id.in_(job_ids)))).scalars().all():
            jobs_map[j.id] = j

    leads_map = {}
    if record_ids:
        for l in (await db.execute(select(LocalLead).where(LocalLead.id.in_(record_ids)))).scalars().all():
            leads_map[l.id] = l

    sup_map = {}
    for s in (await db.execute(
        select(EmailSuppression).where(EmailSuppression.client_id == user.client_id)
    )).scalars().all():
        sup_map[(s.email or "").strip().lower()] = s

    all_items = []
    seen_event_keys = set()
    for ev in reply_evs:
        ed = ev.event_data if isinstance(ev.event_data, dict) else {}
        job = jobs_map.get(ev.send_job_id)
        draft = drafts_map.get(ev.email_draft_id)
        lead = leads_map.get(ev.record_id)
        from_email = str(
            ed.get("from_email")
            or (job.recipient_email if job else "")
            or (lead.email if lead else "")
        ).strip().lower()
        sup = sup_map.get(from_email)
        is_opt_out = (
            ev.event_type == "unsubscribe"
            or (sup is not None and sup.source == "reply_opt_out")
            or bool(job and isinstance(job.metadata_, dict) and job.metadata_.get("opt_out"))
        )
        item_sentiment = "opt_out" if is_opt_out else "interested"

        mid = str(ed.get("message_id") or ev.id)
        if mid in seen_event_keys:
            continue
        seen_event_keys.add(mid)

        snippet = str(ed.get("reply_snippet") or (sup.notes if is_opt_out and sup else "") or "").strip()
        all_items.append({
            "id": str(ev.id),
            "record_id": str(ev.record_id) if ev.record_id else None,
            "project_id": str(draft.project_id) if draft else (str(lead.project_id) if lead and lead.project_id else None),
            "email_draft_id": str(ev.email_draft_id) if ev.email_draft_id else None,
            "from_email": from_email,
            "lead_name": (lead.name if lead and lead.name else (job.recipient_name if job and job.recipient_name else from_email)),
            "company_name": (lead.company_name if lead else ""),
            "sentiment": item_sentiment,
            "original_subject": (draft.subject if draft else ""),
            "reply_subject": str(ed.get("subject") or ""),
            "reply_snippet": snippet,
            "replied_at": ev.created_at.isoformat() if ev.created_at else None,
        })

    interested_cnt = sum(1 for x in all_items if x["sentiment"] == "interested")
    opt_out_cnt = sum(1 for x in all_items if x["sentiment"] == "opt_out")
    if sentiment in ("interested", "opt_out"):
        filtered = [x for x in all_items if x["sentiment"] == sentiment][:limit]
    else:
        filtered = all_items[:limit]

    return {
        "replies": filtered,
        "total": len(all_items),
        "interested_count": interested_cnt,
        "opt_out_count": opt_out_cnt,
    }


@router.get(
    "/project/{project_id}",
    summary="List all emails for a specific project with tracking stats",
)
async def list_project_emails(
    project_id: UUID,
    status: Optional[str] = None,
    email_type: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a paginated list of emails generated for a specific project."""
    try:
        result = await EmailService.get_all_emails_with_stats(
            db, user.client_id, user.token,
            project_id=project_id,
            status=status, email_type=email_type,
            page=page, page_size=page_size
        )
        return result
    except Exception as e:
        import traceback
        return {"error": str(e), "traceback": traceback.format_exc()}

@router.get(
    "/project/{project_id}/stats",
    summary="Get emails stats for a specific project",
)
async def get_project_stats(
    project_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        res = await EmailService.get_all_emails_with_stats(
            db, user.client_id, user.token,
            project_id=project_id,
            page=1, page_size=1
        )
        return {"stats": res["stats"]}
    except Exception as e:
        import traceback
        return {"error": str(e), "traceback": traceback.format_exc()}

@router.post("/projects/{project_id}/records/{record_id}/emails")
@auto_bill_ai_tokens("email_ai")
async def generate_email(
    project_id: UUID, record_id: UUID,
    req: EmailGenerateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        result = await EmailService.generate_email(
            db, project_id, user.client_id, record_id, user.id,
            token=user.token,
            email_type=req.email_type, tone=req.tone,
            custom_prompt=req.custom_prompt or req.custom_instructions or "",
            body_instruction=req.body_instruction or "",
            include_website_content=req.include_website_content,
            include_activity_notes=req.include_activity_notes,
            max_prior_emails=req.max_prior_emails,
        )
        return {
            "email": EmailDraftResponse.model_validate(result["email"]),
            "credits_consumed": result["credits_consumed"],
            "context_summary": result["context_summary"],
        }
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/projects/{project_id}/records/{record_id}/emails")
async def list_emails(
    project_id: UUID, record_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await EmailService.list_emails(db, project_id, user.client_id, record_id)
    return {
        "emails": [EmailDraftResponse.model_validate(e) for e in result["emails"]],
        "total": result["total"],
        "record_id": result["record_id"],
    }


@router.get("/{email_id}")
@router.get("/projects/{project_id}/records/{record_id}/emails/{email_id}")
async def get_email(
    email_id: UUID,
    project_id: Optional[UUID] = None,
    record_id: Optional[UUID] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    draft = await EmailService.get_email(db, email_id, user.client_id)
    if not draft:
        raise HTTPException(404, "Email draft not found")
    return EmailDraftResponse.model_validate(draft)


@router.patch("/{email_id}")
@router.patch("/projects/{project_id}/records/{record_id}/emails/{email_id}")
async def edit_email(
    email_id: UUID,
    req: EmailEditRequest,
    project_id: Optional[UUID] = None,
    record_id: Optional[UUID] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        draft = await EmailService.get_email(db, email_id, user.client_id)
        if not draft:
            raise HTTPException(404, "Email draft not found")
        if draft.status not in ("draft", "approved"):
            raise HTTPException(400, "Can only edit draft or approved emails")
        if req.subject is not None:
            draft.subject = req.subject
        if req.body is not None:
            draft.body = req.body
        await db.flush()
        return EmailDraftResponse.model_validate(draft)
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        logger.error(f"Error fetching emails for project {project_id}: {error_trace}")
        return {"error": str(e), "traceback": error_trace}


@router.patch("/{email_id}/status")
@router.patch("/projects/{project_id}/records/{record_id}/emails/{email_id}/status")
async def update_status(
    email_id: UUID,
    req: EmailStatusRequest,
    project_id: Optional[UUID] = None,
    record_id: Optional[UUID] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        draft = await EmailService.update_status(db, email_id, user.client_id, req.status, token=user.token)
        return EmailDraftResponse.model_validate(draft)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/spam-check", summary="Analyze arbitrary subject/body for spam signals")
async def check_spam_payload(
    req: SpamCheckRequest,
    user: ServiceUser = Depends(get_current_user),
):
    from app.api.policy import get_effective_policy
    from app.services.email_sender_service import EmailSenderService
    from app.services.spam_checker_service import SpamCheckerService

    policy = await get_effective_policy(str(user.client_id), req.project_id)
    html_body = EmailSenderService._wrap_in_html(req.body or "")
    return SpamCheckerService.analyze_email(
        subject=req.subject,
        body=req.body,
        html_body=html_body,
        policy=policy,
        email_type=req.email_type,
    )


@router.post("/verify-recipient", summary="Verify recipient email syntax, disposable/role status, and MX records")
async def verify_recipient_email(
    req: VerifyRecipientRequest,
    user: ServiceUser = Depends(get_current_user),
):
    from app.api.policy import get_effective_policy
    from app.services.email_verification_service import EmailVerificationService

    policy = await get_effective_policy(str(user.client_id), req.project_id)
    try:
        r = await _get_redis()
    except Exception:
        r = None
    return await EmailVerificationService.verify_email(
        req.email, policy=policy, redis_client=r
    )


@router.post("/manual-draft", summary="Create a manual email draft for standalone queue delivery")
async def create_manual_draft(
    req: ManualDraftCreateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import uuid as _uuid
    from app.api.leads import DEFAULT_STANDALONE_PROJECT_ID, upsert_local_lead, _lead_to_dict
    from app.api.policy import get_effective_policy
    from app.models.email_draft import EmailDraft
    from app.services.email_sender_service import EmailSenderService
    from app.services.spam_checker_service import SpamCheckerService

    eff_project = req.project_id or DEFAULT_STANDALONE_PROJECT_ID
    try:
        lead = await upsert_local_lead(
            db=db,
            client_id=user.client_id,
            project_id=eff_project,
            email=req.recipient_email,
            name=req.recipient_name,
            company_name=req.company_name,
            country=req.country,
            timezone_str=req.timezone,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    policy = await get_effective_policy(str(user.client_id), str(eff_project))
    html_preview = EmailSenderService._wrap_in_html(req.body)
    spam_res = SpamCheckerService.analyze_email(
        subject=req.subject,
        body=req.body,
        html_body=html_preview,
        policy=policy,
        email_type=req.email_type,
    )

    next_version = await EmailService._get_next_version(db, lead.id)
    tracking_id = _uuid.uuid4()

    status_val = "draft"
    if req.auto_approve:
        is_valid, err_reason = EmailService.validate_email_content(req.subject, req.body)
        if not is_valid:
            raise HTTPException(400, f"Draft validation failed: {err_reason}")
        if not spam_res["passed"]:
            raise HTTPException(400, f"Spam guardrail blocked approval: {'; '.join(spam_res['blocking_reasons'])}")
        status_val = "approved"

    draft = EmailDraft(
        project_id=eff_project,
        record_id=lead.id,
        client_id=user.client_id,
        version=next_version,
        email_type=req.email_type,
        subject=req.subject.strip(),
        body=req.body.strip(),
        tone=req.tone,
        context_snapshot={
            "standalone": True,
            "recipient_email": lead.email,
            "recipient_name": lead.name,
            "company_name": lead.company_name,
            "country": lead.country,
            "timezone": lead.timezone,
            "tracking_id": str(tracking_id),
        },
        ai_metadata={
            "source": "manual",
            "tracking_id": str(tracking_id),
            "spam_score": spam_res["spam_score"],
            "spam_risk_level": spam_res["risk_level"],
            "spam_passed": spam_res["passed"],
            "spam_warnings": spam_res["warnings"],
        },
        status=status_val,
        created_by=user.id,
        sender_id=req.sender_id,
    )
    db.add(draft)
    await db.flush()

    return {
        "email": EmailDraftResponse.model_validate(draft),
        "lead": _lead_to_dict(lead),
        "spam_check": spam_res,
    }


@router.post("/{email_id}/spam-check", summary="Run pre-send spam check on an existing email draft")
async def check_draft_spam(
    email_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.api.policy import get_effective_policy
    from app.services.email_sender_service import EmailSenderService
    from app.services.spam_checker_service import SpamCheckerService

    draft = await EmailService.get_email(db, email_id, user.client_id)
    if not draft:
        raise HTTPException(404, "Email draft not found")

    policy = await get_effective_policy(
        str(user.client_id),
        str(draft.project_id) if draft.project_id else None,
    )
    html_body = EmailSenderService._wrap_in_html(draft.body or "")
    return SpamCheckerService.analyze_email(
        subject=draft.subject or "",
        body=draft.body or "",
        html_body=html_body,
        policy=policy,
        email_type=draft.email_type or "cold_outreach",
    )


@auto_bill_ai_tokens("email_ai")
async def _run_regenerate_job(
    job_id: str,
    project_id: UUID,
    client_id: UUID,
    record_id: UUID,
    user_id: UUID,
    old_email_id: UUID,
    token: str,
    email_type: str,
    tone: str,
    custom_prompt: str,
    body_instruction: str,
    include_website_content: bool,
    include_activity_notes: bool,
):
    import logging
    logger = logging.getLogger("email_regenerate_job")
    try:
        from app.database import AsyncSessionFactory
        async with AsyncSessionFactory() as db:
            result = await EmailService.generate_email(
                db=db,
                project_id=project_id,
                client_id=client_id,
                record_id=record_id,
                user_id=user_id,
                token=token,
                email_type=email_type,
                tone=tone,
                custom_prompt=custom_prompt,
                body_instruction=body_instruction,
                include_website_content=include_website_content,
                include_activity_notes=include_activity_notes,
            )
            
            # Delete the old draft only after successful generation
            if old_email_id:
                old = await EmailService.get_email(db, old_email_id, client_id)
                if old:
                    await db.delete(old)
                    
            await db.commit()
            draft = result["email"]
            r = await _get_redis()
            await r.setex(
                f"gtmr:regen_job:{job_id}",
                300,
                json.dumps({
                    "status": "completed",
                    "email_id": str(draft.id),
                    "email": {
                        "id": str(draft.id),
                        "project_id": str(draft.project_id),
                        "record_id": str(draft.record_id),
                        "version": draft.version,
                        "email_type": draft.email_type,
                        "subject": draft.subject,
                        "body": draft.body,
                        "tone": draft.tone,
                        "prompt": draft.prompt,
                        "status": draft.status,
                        "ai_metadata": draft.ai_metadata,
                        "context_snapshot": draft.context_snapshot,
                        "sent_at": draft.sent_at.isoformat() if draft.sent_at else None,
                        "created_by": str(draft.created_by) if draft.created_by else None,
                    },
                    "credits_consumed": result["credits_consumed"],
                    "context_summary": result["context_summary"],
                })
            )
    except Exception as e:
        logger.error(f"Regenerate job failed: {e}", exc_info=True)
        r = await _get_redis()
        await r.setex(
            f"gtmr:regen_job:{job_id}",
            300,
            json.dumps({
                "status": "failed",
                "error": str(e),
            })
        )


@router.post("/projects/{project_id}/records/{record_id}/emails/{email_id}/regenerate")
@auto_bill_ai_tokens("email_ai")
async def regenerate_email(
    project_id: UUID, record_id: UUID, email_id: UUID,
    req: EmailGenerateRequest,
    background_tasks: BackgroundTasks,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Regenerate an email — deletes the old draft and creates a new one in its place."""
    try:
        # Delete the old draft
        old = await EmailService.get_email(db, email_id, user.client_id)
        if not old:
            raise HTTPException(404, "Email draft not found")
        if old.status == "sent":
            raise HTTPException(400, "Cannot regenerate sent emails")


        if REGENERATE_STRATEGY == "sync":
            result = await EmailService.generate_email(
                db, project_id, user.client_id, record_id, user.id,
                token=user.token,
                email_type=req.email_type, tone=req.tone,
                custom_prompt=req.custom_prompt or "",
                body_instruction=req.body_instruction or "",
                include_website_content=req.include_website_content,
                include_activity_notes=req.include_activity_notes,
            )
            # Delete old draft after successful generation
            await db.delete(old)
            await db.commit()
            return {
                "strategy": "sync",
                "email": EmailDraftResponse.model_validate(result["email"]),
                "credits_consumed": result["credits_consumed"],
                "context_summary": result["context_summary"],
            }
        else:
            job_id = str(uuid.uuid4())
            r = await _get_redis()
            await r.setex(f"gtmr:regen_job:{job_id}", 300, json.dumps({"status": "processing"}))

            background_tasks.add_task(
                _run_regenerate_job,
                job_id=job_id,
                project_id=project_id,
                client_id=user.client_id,
                record_id=record_id,
                user_id=user.id,
                old_email_id=email_id,
                token=user.token,
                email_type=req.email_type,
                tone=req.tone,
                custom_prompt=req.custom_prompt or "",
                body_instruction=req.body_instruction or "",
                include_website_content=req.include_website_content,
                include_activity_notes=req.include_activity_notes,
            )
            return {"strategy": "async", "job_id": job_id, "status": "processing"}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/{email_id}/regenerate")
@auto_bill_ai_tokens("email_ai")
async def regenerate_email_shorthand(
    email_id: UUID,
    req: EmailGenerateRequest,
    background_tasks: BackgroundTasks,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Regenerate an email draft by email_id directly, resolving project_id and record_id from the existing draft."""
    try:
        # Delete the old draft
        old = await EmailService.get_email(db, email_id, user.client_id)
        if not old:
            raise HTTPException(404, "Email draft not found")
        if old.status == "sent":
            raise HTTPException(400, "Cannot regenerate sent emails")
        
        project_id = old.project_id
        record_id = old.record_id


        if REGENERATE_STRATEGY == "sync":
            result = await EmailService.generate_email(
                db, project_id, user.client_id, record_id, user.id,
                token=user.token,
                email_type=req.email_type, tone=req.tone,
                custom_prompt=req.custom_prompt or "",
                body_instruction=req.body_instruction or "",
                include_website_content=req.include_website_content,
                include_activity_notes=req.include_activity_notes,
            )
            # Delete old draft after successful generation
            await db.delete(old)
            await db.commit()
            return {
                "strategy": "sync",
                "email": EmailDraftResponse.model_validate(result["email"]),
                "credits_consumed": result["credits_consumed"],
                "context_summary": result["context_summary"],
            }
        else:
            job_id = str(uuid.uuid4())
            r = await _get_redis()
            await r.setex(f"gtmr:regen_job:{job_id}", 300, json.dumps({"status": "processing"}))

            background_tasks.add_task(
                _run_regenerate_job,
                job_id=job_id,
                project_id=project_id,
                client_id=user.client_id,
                record_id=record_id,
                user_id=user.id,
                old_email_id=email_id,
                token=user.token,
                email_type=req.email_type,
                tone=req.tone,
                custom_prompt=req.custom_prompt or "",
                body_instruction=req.body_instruction or "",
                include_website_content=req.include_website_content,
                include_activity_notes=req.include_activity_notes,
            )
            return {"strategy": "async", "job_id": job_id, "status": "processing"}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/regenerate-job/{job_id}")
async def get_regenerate_job_status(job_id: str, user: ServiceUser = Depends(get_current_user)):
    r = await _get_redis()
    data = await r.get(f"gtmr:regen_job:{job_id}")
    if not data:
        raise HTTPException(404, "Job not found or expired")
    return json.loads(data)
@router.delete("/{email_id}")
@router.delete("/projects/{project_id}/records/{record_id}/emails/{email_id}")
async def delete_email(
    email_id: UUID,
    project_id: Optional[UUID] = None,
    record_id: Optional[UUID] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await EmailService.delete_email(db, email_id, user.client_id)
        return {"status": "deleted"}
    except ValueError as e:
        raise HTTPException(400, str(e))
