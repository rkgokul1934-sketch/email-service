"""
Email Service - Policy & Suppressions API
"""
from uuid import UUID
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionFactory, get_db
from app.core.auth import get_current_user, ServiceUser
from app.models.email_policy import EmailPolicy, ORG_SCOPE_KEY
from app.models.email_suppression import EmailSuppression
from app.models.domain_health import DomainHealthSnapshot

router = APIRouter(prefix="/api/policy", tags=["Policy"])


# ── Policy (stored in Redis for now) ──

import json
import redis.asyncio as aioredis
from app.config import settings

# Legacy org-level key (kept for backward-compat fallback)
POLICY_KEY_ORG = "gtmr:email_policy:{client_id}"
# Campaign-level key (preferred)
POLICY_KEY_CAMPAIGN = "gtmr:email_policy:{client_id}:{project_id}"

DEFAULT_POLICY = {
    "auto_approve": {
        "enabled": False,
        "mode": "ai_review",
        "min_confidence_score": 75,          # Cold outreach threshold (0-100)
        "min_confidence_score_follow_up": 0, # Follow-up threshold — 0 disables the check
        "require_lead_summary": True,
        "excluded_email_types": [],
        "max_auto_approvals_per_day": 50,
    },
    "sending_window": {
        "enabled": False,
        "timezone": "Asia/Kolkata",
        "start_hour": 9,
        "end_hour": 18,
        "days": ["mon", "tue", "wed", "thu", "fri"],
    },
    "sending_windows": {
        "enabled": False,
        "timezone": "Asia/Kolkata",
        "excluded_dates": [],
        "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "09:00", "end": "18:00"}],
        "base_reference": {
            "auto_convert": True,
            "timezone": "Asia/Kolkata",
            "start": "09:00",
            "end": "18:00",
        },
    },
    "rate_limits": {
        "max_emails_per_day": 0,
        "max_emails_per_hour": 0,
        "max_emails_per_mailbox_per_day": 0,
        "min_delay_between_emails_seconds": 10,
        "max_delay_between_emails_seconds": 30,
        "max_emails_per_recipient_per_week": 2,
        "min_days_between_recipient_emails": 2,
    },
    "deliverability_guardrails": {
        "max_bounce_rate_percent": 5,
        "max_complaint_rate_percent": 0.1,
        "auto_pause_on_breach": True,        # Pause sender when bounce/complaint rate exceeds threshold
        "cooldown_hours": 24,                # Hours before auto-resuming a paused sender
        "require_dns_verification": False,   # Safe default: don't block sends if no DNS snapshot
        "blacklist_check_enabled": True,     # Skip sending if domain is blacklisted
        "auto_suppress_on_bounce": True,
        "pause_sender_on_auth_fail": False,
        "verify_recipient_mx": True,         # Phase 4: pre-send MX / syntax verification
        "block_disposable_emails": True,     # Phase 4: skip disposable domains
        "block_role_emails": False,          # Phase 4: optionally skip info@/sales@/support@
        "max_follow_ups": 3,                 # Cap follow-up sends per recipient/campaign
        "stop_on_reply": True,               # Stop follow-ups if recipient already replied
        "require_recipient_consent": False,  # Optional consent/opt-in gate for marketing sends
        "use_recipient_timezone": True,      # Prefer recipient country/timezone for business-hour windows
    },
    # tracking: supports both UI keys and legacy analytics-client keys as aliases
    "tracking": {
        "open_tracking": True,      # UI key — controls pixel injection
        "click_tracking": True,     # UI key — controls link rewriting
        "unsubscribe_link": True,   # UI key — controls unsubscribe footer injection
        "inject_pixel": True,       # Legacy analytics-client key (alias of open_tracking)
        "rewrite_links": True,      # Legacy analytics-client key (alias of click_tracking)
        "require_aligned_tracking_domain": False,  # Phase 5: skip tracking if domain != sender root domain
    },
    "content_rules": {
        "max_links_per_email": 0,           # 0 = no limit
        "max_image_count": 0,               # 0 = no limit
        "require_plain_text_version": False,
        "plain_text_only": False,           # Phase 5: send pure text/plain (best for 1:1 cold outreach)
        "require_unsubscribe": False,
        "forbidden_words": [],
        "spam_check_enabled": True,         # Pre-send deterministic spam linter gate
        "max_spam_score": 60,               # Block auto-approve/send at or above this score (0-100)
    },
    "warm_up": {
        "enabled": False,
        "strategy": "conservative",         # conservative / moderate / aggressive
        "engagement_required": False,        # Gate daily limit increase on prior-day engagement
    },
    "send_time_optimization": {
        "enabled": False,
        "strategy": "default",
        "default_timezone": "Asia/Kolkata",
        "preferred_days": ["mon", "tue", "wed", "thu", "fri"],
        "preferred_hours": [9, 10, 11, 14, 15],
    },
    # Campaign-level sender assignment & multi-domain rotation
    "assigned_sender_ids": [],
    "sender_rotation": "domain_balanced",  # domain_balanced | round_robin | capacity_weighted | health_based
    "rotation": {
        "enabled": True,
        "strategy": "domain_balanced",  # domain_balanced | round_robin | capacity_weighted | health_based
        "thread_stickiness": True,      # Lock follow-ups to the original sender mailbox
        "domain_cooldown_seconds": 60,  # Minimum delay between sends on the same domain
    },
    # AI customization (campaign-scoped)
    "ai_customization": {
        "enabled": True,
        "custom_prompt": "",
        "default_tone": "professional",
    },
    # Follow-up timing & negative-reply / re-engagement automation
    "follow_up_automation": {
        "enabled": True,
        "after_click_days": 1,
        "after_open_days": 2,
        "after_no_open_days": 3,
        "re_engagement_days": 14,
        "negative_closure_enabled": True,
        "reengage_on_click": True,
        "reengage_on_positive_reply": True,
    },
}

# ── Preset Policies ──
PRESET_POLICIES = {
    "conservative": {
        "label": "Conservative",
        "description": "Low volume, manual approval only, high confidence bar. Best for high-value accounts.",
        "auto_approve": {"enabled": False, "min_confidence_score": 90, "max_auto_approvals_per_day": 10},
        "rate_limits": {"max_per_day": 20},
        "sending_window": {"enabled": True, "start_hour": 9, "end_hour": 17, "days": ["mon", "tue", "wed", "thu", "fri"]},
        "ai_customization": {"enabled": True, "default_tone": "consultative"},
    },
    "aggressive": {
        "label": "Aggressive",
        "description": "High volume, auto-approve enabled with a low confidence bar. Best for large-scale cold outreach.",
        "auto_approve": {"enabled": True, "min_confidence_score": 65, "max_auto_approvals_per_day": 200},
        "rate_limits": {"max_per_day": 200},
        "sending_window": {"enabled": True, "start_hour": 8, "end_hour": 20},
        "ai_customization": {"enabled": True, "default_tone": "professional"},
    },
    "warm_leads": {
        "label": "Warm Leads",
        "description": "For already-engaged or warm leads. Balanced auto-approve with refined tone.",
        "auto_approve": {"enabled": True, "min_confidence_score": 80, "max_auto_approvals_per_day": 75},
        "sending_window": {"enabled": True, "days": ["mon", "tue", "wed", "thu"], "start_hour": 10, "end_hour": 16},
        "ai_customization": {"enabled": True, "default_tone": "friendly"},
    },
    "event_followup": {
        "label": "Event Follow-up",
        "description": "Post-event rapid outreach. High volume, time-sensitive, auto-approve on.",
        "auto_approve": {"enabled": True, "min_confidence_score": 65, "max_auto_approvals_per_day": 300},
        "rate_limits": {"max_per_day": 300},
        "sending_window": {"enabled": False},
        "ai_customization": {"enabled": True, "default_tone": "casual", "custom_prompt": "Reference our recent event and be time-sensitive."},
    },
    "nurture": {
        "label": "Nurture",
        "description": "Long-term relationship building with low frequency and high quality.",
        "auto_approve": {"enabled": False, "min_confidence_score": 85},
        "rate_limits": {"max_per_day": 10},
        "sending_window": {"enabled": True, "start_hour": 10, "end_hour": 15, "days": ["tue", "wed", "thu"]},
        "ai_customization": {"enabled": True, "default_tone": "consultative"},
    },
}


POLICY_KEY_CAMPAIGN = "gtmr:email_policy:{client_id}:{project_id}"
POLICY_KEY_ORG = "gtmr:email_policy:{client_id}"


async def _get_redis():
    from app.core.local_redis import create_redis_client
    return create_redis_client(settings.REDIS_URL)


def _merge_policy(base: dict, saved: dict) -> dict:
    """Deep merge saved policy over defaults — new keys always present."""
    merged = {**base}
    for k, v in saved.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = {**merged[k], **v}
        else:
            merged[k] = v
    return merged


def _scope_key(project_id: Optional[str]) -> str:
    clean = str(project_id or "").strip()
    return clean if clean else ORG_SCOPE_KEY


def _parse_uuid_or_none(value: Optional[str]) -> Optional[UUID]:
    clean = str(value or "").strip()
    if not clean:
        return None
    try:
        return UUID(clean)
    except Exception:
        return None


async def _load_policy_from_db(
    db: Optional[AsyncSession], client_id: str, project_id: Optional[str] = None
) -> Optional[dict]:
    cid = _parse_uuid_or_none(client_id)
    if cid is None:
        return None
    skey = _scope_key(project_id)

    async def _query(session: AsyncSession) -> Optional[dict]:
        row = (await session.execute(
            select(EmailPolicy).where(
                EmailPolicy.client_id == cid,
                EmailPolicy.scope_key == skey,
            ).limit(1)
        )).scalar_one_or_none()
        return dict(row.policy) if row and isinstance(row.policy, dict) else None

    try:
        if db is not None:
            return await _query(db)
        async with AsyncSessionFactory() as session:
            return await _query(session)
    except Exception:
        return None


async def _persist_policy_to_db(
    db: Optional[AsyncSession], client_id: str, project_id: Optional[str], policy: dict
) -> None:
    cid = _parse_uuid_or_none(client_id)
    if cid is None:
        return
    skey = _scope_key(project_id)
    pid = _parse_uuid_or_none(project_id)

    async def _upsert(session: AsyncSession) -> None:
        existing = (await session.execute(
            select(EmailPolicy).where(
                EmailPolicy.client_id == cid,
                EmailPolicy.scope_key == skey,
            ).limit(1)
        )).scalar_one_or_none()
        if existing:
            existing.policy = dict(policy)
            if pid is not None:
                existing.project_id = pid
        else:
            session.add(EmailPolicy(
                client_id=cid,
                project_id=pid,
                scope_key=skey,
                policy=dict(policy),
            ))
        await session.flush()

    if db is not None:
        await _upsert(db)
        return
    async with AsyncSessionFactory() as session:
        await _upsert(session)
        await session.commit()


async def get_effective_policy(
    client_id: str,
    project_id: str = None,
    strict: bool = False,
    db: Optional[AsyncSession] = None,
) -> dict:
    """
    3-level fallback chain (Redis cache backed by durable PostgreSQL storage):
      1. Campaign-specific policy  (gtmr:email_policy:{client_id}:{project_id})
      2. Org-wide policy           (gtmr:email_policy:{client_id})   <- backward compat
      3. Built-in DEFAULT_POLICY
    """
    r = await _get_redis()
    try:
        # 1. Campaign-specific
        if project_id:
            camp_key = POLICY_KEY_CAMPAIGN.format(client_id=client_id, project_id=project_id)
            data = await r.get(camp_key)
            if data:
                return _merge_policy(DEFAULT_POLICY, json.loads(data))
            db_camp = await _load_policy_from_db(db, client_id, project_id)
            if db_camp:
                await r.set(camp_key, json.dumps(db_camp))
                return _merge_policy(DEFAULT_POLICY, db_camp)

        # 2. Org-wide (existing data — backward compat)
        if not strict:
            org_key = POLICY_KEY_ORG.format(client_id=client_id)
            data = await r.get(org_key)
            if data:
                return _merge_policy(DEFAULT_POLICY, json.loads(data))
            db_org = await _load_policy_from_db(db, client_id, None)
            if db_org:
                await r.set(org_key, json.dumps(db_org))
                return _merge_policy(DEFAULT_POLICY, db_org)

        # 3. Built-in defaults
        return dict(DEFAULT_POLICY)
    finally:
        await r.close()


@router.get("/")
async def get_policy(
    request: Request,
    project_id: Optional[str] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get the effective policy for a campaign (with fallback to org -> default)."""
    strict_header = request.headers.get("x-strict-mode") == "true"
    return await get_effective_policy(str(user.client_id), project_id, strict=strict_header, db=db)


@router.put("/")
async def save_policy(
    policy: dict,
    project_id: Optional[str] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save policy durably to database and Redis cache."""
    cid_str = str(user.client_id)
    await _persist_policy_to_db(db, cid_str, project_id, policy)
    r = await _get_redis()
    if project_id:
        key = POLICY_KEY_CAMPAIGN.format(client_id=cid_str, project_id=project_id)
    else:
        key = POLICY_KEY_ORG.format(client_id=cid_str)
    await r.set(key, json.dumps(policy))
    await r.close()
    return policy
# ── Preset Policies ──

@router.get("/presets")
async def list_presets(user: ServiceUser = Depends(get_current_user)):
    """List all available preset policy templates."""
    return {
        "presets": [
            {"id": k, **{kk: vv for kk, vv in v.items() if kk in ("label", "description")}}
            for k, v in PRESET_POLICIES.items()
        ]
    }


class ApplyPresetRequest(BaseModel):
    preset_id: str
    project_id: str
    overrides: dict = {}


@router.post("/apply-preset")
async def apply_preset(
    req: ApplyPresetRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply a preset policy to a campaign, with optional field overrides."""
    preset = PRESET_POLICIES.get(req.preset_id)
    if not preset:
        raise HTTPException(404, f"Preset '{req.preset_id}' not found. Available: {list(PRESET_POLICIES.keys())}")

    # Start from defaults, apply preset, then apply user overrides
    policy = _merge_policy(DEFAULT_POLICY, {k: v for k, v in preset.items() if k not in ("label", "description")})
    if req.overrides:
        policy = _merge_policy(policy, req.overrides)

    cid_str = str(user.client_id)
    await _persist_policy_to_db(db, cid_str, req.project_id, policy)
    r = await _get_redis()
    key = POLICY_KEY_CAMPAIGN.format(client_id=cid_str, project_id=req.project_id)
    await r.set(key, json.dumps(policy))
    await r.close()

    return {"status": "applied", "preset_id": req.preset_id, "project_id": req.project_id, "policy": policy}


# ── Copy Campaign Policy ──

class CopyCampaignPolicyRequest(BaseModel):
    source_project_id: str
    target_project_id: str
    copy_sender_assignment: bool = True


@router.post("/copy-campaign")
async def copy_campaign_policy(
    req: CopyCampaignPolicyRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Copy policy config from one campaign to another.
    Never touches lead data, email drafts, or tracking events — config only.
    """
    client_id = str(user.client_id)
    source_policy = await get_effective_policy(client_id, req.source_project_id, db=db)
    if not req.copy_sender_assignment:
        source_policy["assigned_sender_ids"] = []
    await _persist_policy_to_db(db, client_id, req.target_project_id, source_policy)
    r = await _get_redis()
    key = POLICY_KEY_CAMPAIGN.format(client_id=client_id, project_id=req.target_project_id)
    await r.set(key, json.dumps(source_policy))
    await r.close()
    return {"status": "copied", "source_project_id": req.source_project_id, "target_project_id": req.target_project_id}


# ── Suppressions ── (intentionally kept at org level — applies across ALL campaigns)

@router.get("/suppressions")
async def list_suppressions(
    project_id: Optional[str] = None,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List suppressions. If project_id given, returns campaign-specific + org-wide (additive)."""
    import uuid as _uuid
    query = select(EmailSuppression).where(EmailSuppression.client_id == user.client_id)
    if project_id:
        pid = _uuid.UUID(project_id)
        # Return both campaign-specific AND org-wide suppressions (additive)
        from sqlalchemy import or_
        query = query.where(
            or_(
                EmailSuppression.project_id == pid,
                EmailSuppression.project_id == None,
            )
        )
    result = await db.execute(query.order_by(EmailSuppression.created_at.desc()).limit(500))
    return {"suppressions": [
        {
            "id": str(s.id), "email": s.email, "reason": s.reason,
            "source": s.source or "",
            "notes": s.notes or "",
            "project_id": str(s.project_id) if s.project_id else None,
            "scope": "campaign" if s.project_id else "org-wide",
            "created_at": s.created_at.isoformat() if s.created_at else None,
        }
        for s in result.scalars().all()
    ]}


class SuppressionRequest(BaseModel):
    email: str
    reason: str = "manual"
    project_id: Optional[str] = None  # NULL = org-wide, string = campaign-specific


@router.post("/suppressions")
async def add_suppression(
    req: SuppressionRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import uuid as _uuid
    sup = EmailSuppression(
        client_id=user.client_id,
        email=req.email.lower().strip(),
        reason=req.reason,
        source="manual",
        project_id=_uuid.UUID(req.project_id) if req.project_id else None,
    )
    db.add(sup)
    await db.flush()
    return {"status": "added", "email": req.email, "scope": "campaign" if req.project_id else "org-wide"}



@router.delete("/suppressions/{sup_id}")
async def remove_suppression(
    sup_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(EmailSuppression).where(
            EmailSuppression.id == sup_id, EmailSuppression.client_id == user.client_id
        )
    )
    sup = result.scalar_one_or_none()
    if not sup:
        raise HTTPException(404, "Not found")
    await db.delete(sup)
    return {"status": "removed"}


# ── Health Dashboard ──

@router.get("/health")
async def domain_health(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DomainHealthSnapshot)
        .where(DomainHealthSnapshot.client_id == user.client_id)
        .order_by(DomainHealthSnapshot.created_at.desc())
        .limit(20)
    )
    snapshots = result.scalars().all()
    return {"snapshots": [
        {"id": str(s.id), "domain": s.domain, "health_score": s.health_score, "spf_status": s.spf_status,
         "dkim_status": s.dkim_status, "dmarc_status": s.dmarc_status,
         "blacklist_status": getattr(s, "blacklist_status", "clean"),
         "listed_on": (s.details or {}).get("listed_on", []),
         "bounce_rate": s.bounce_rate,
         "complaint_rate": s.complaint_rate, "created_at": s.created_at.isoformat() if s.created_at else None}
        for s in snapshots
    ]}
