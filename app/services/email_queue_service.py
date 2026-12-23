"""
GTMR Email Service - Email Generation Queue
Background worker that automatically generates outreach emails for eligible leads.
Uses Redis as the queue backend. Mirrors the SoulQueueService pattern.

Eligibility Engine:
  1. Soul exists for the project/client
  2. Lead has an email address
  3. Lead has been crawled (website intel)
  4. Lead has a GTM summary (_soul_summary)
  5. Lead email is not suppressed
  6. Cooldown rules pass (min gap, max emails, fit threshold)
  7. Thread state rules (no pending drafts, follow-up timing, etc.)
"""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Optional, Dict, List

import redis.asyncio as aioredis
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionFactory
from app.models.email_draft import EmailDraft
from app.models.email_suppression import EmailSuppression
from app.models.email_tracking_event import EmailTrackingEvent
from app.gtmr_client import gtmr_client
from app.services.email_service import EmailService

logger = logging.getLogger(__name__)

# Redis keys
QUEUE_KEY = "gtmr:email_gen_queue"
PROCESSING_KEY = "gtmr:email_gen_processing"
STATS_KEY = "gtmr:email_gen_stats"
LOG_KEY = "gtmr:email_gen_log"
CONFIG_KEY = "gtmr:email_gen_config"
REGEN_LOCK_KEY = "gtmr:email_regen_lock"  # distributed lock for Phase 2 regen loop

MAX_LOG_ENTRIES = 500

# Default config (can be overridden per-client via email policy)
DEFAULT_CONFIG = {
    "min_gap_days": 3,
    "max_emails_per_lead": 5,
    "min_fit_score": 3,
    "follow_up_after_no_open_days": 3,
    "follow_up_after_open_days": 2,
    "re_engagement_after_days": 14,
    "default_tone": "professional",
}


class EmailQueueService:
    """Redis-backed queue for automatic email generation."""

    _redis: Optional[aioredis.Redis] = None
    _worker_task: Optional[asyncio.Task] = None
    _scanner_task: Optional[asyncio.Task] = None
    _regen_task: Optional[asyncio.Task] = None  # Phase 2: existing low-confidence drafts
    _stale_task: Optional[asyncio.Task] = None  # Periodic cleanup of stale unapproved drafts
    _deferred_task: Optional[asyncio.Task] = None  # Automated quota sweeper for deferred drafts
    _running: bool = False

    @classmethod
    async def get_redis(cls) -> aioredis.Redis:
        if cls._redis is None:
            from app.core.local_redis import create_redis_client
            cls._redis = create_redis_client(settings.REDIS_URL)
        return cls._redis

    # ─── Queue Operations ──────────────────────────────

    @classmethod
    async def enqueue(
        cls, record_id: str, project_id: str, client_id: str,
        email_type: str = "cold_outreach", priority: int = 0,
    ):
        r = await cls.get_redis()
        item = json.dumps({
            "record_id": record_id,
            "project_id": project_id,
            "client_id": client_id,
            "email_type": email_type,
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
        })
        await r.zadd(QUEUE_KEY, {item: priority})
        await r.hincrby(STATS_KEY, "total_enqueued", 1)
        if client_id:
            await r.hincrby(f"{STATS_KEY}:{client_id}", "total_enqueued", 1)
        logger.info(f"Email queue: enqueued record={record_id[:8]} type={email_type} priority={priority}")

    @classmethod
    async def enqueue_if_idle(
        cls, record_id: str, project_id: str, client_id: str,
        email_type: str = "cold_outreach", priority: int = 0,
    ) -> bool:
        """Enqueue a record only if it is not already queued or actively processing."""
        r = await cls.get_redis()
        if await r.sismember(PROCESSING_KEY, record_id):
            return False
        queue_items = await r.zrange(QUEUE_KEY, 0, -1)
        if any(record_id in raw for raw in queue_items):
            return False
        await cls.enqueue(record_id, project_id, client_id, email_type, priority)
        return True

    @classmethod
    async def dequeue(cls) -> Optional[dict]:
        r = await cls.get_redis()
        items = await r.zpopmin(QUEUE_KEY, count=1)
        if not items:
            return None
        item_str, _score = items[0]
        item = json.loads(item_str)
        await r.sadd(PROCESSING_KEY, item["record_id"])
        return item

    @classmethod
    async def complete(cls, record_id: str, success: bool, detail: str = "", client_id: str = ""):
        r = await cls.get_redis()
        await r.srem(PROCESSING_KEY, record_id)
        stat_field = "total_completed" if success else "total_failed"
        await r.hincrby(STATS_KEY, stat_field, 1)
        if client_id:
            await r.hincrby(f"{STATS_KEY}:{client_id}", stat_field, 1)
        log_entry = json.dumps({
            "record_id": record_id,
            "client_id": client_id,
            "success": success,
            "detail": detail[:300],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        await r.lpush(LOG_KEY, log_entry)
        await r.ltrim(LOG_KEY, 0, MAX_LOG_ENTRIES - 1)

    @classmethod
    async def skip(cls, record_id: str, reason: str, client_id: str = ""):
        """Log a skip without counting as failure."""
        r = await cls.get_redis()
        await r.srem(PROCESSING_KEY, record_id)
        await r.hincrby(STATS_KEY, "total_skipped", 1)
        if client_id:
            await r.hincrby(f"{STATS_KEY}:{client_id}", "total_skipped", 1)
        log_entry = json.dumps({
            "record_id": record_id,
            "client_id": client_id,
            "success": None,
            "detail": f"SKIP: {reason}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        await r.lpush(LOG_KEY, log_entry)
        await r.ltrim(LOG_KEY, 0, MAX_LOG_ENTRIES - 1)

    @classmethod
    async def get_stats(cls, client_id: str = "") -> dict:
        r = await cls.get_redis()
        global_stats = await r.hgetall(STATS_KEY)
        if client_id:
            stats = await r.hgetall(f"{STATS_KEY}:{client_id}")
            raw_items = await r.zrange(QUEUE_KEY, 0, -1)
            queue_size = sum(1 for raw in raw_items if json.loads(raw).get("client_id") == client_id)
            processing = 0
        else:
            stats = global_stats
            queue_size = await r.zcard(QUEUE_KEY)
            processing = await r.scard(PROCESSING_KEY)
        return {
            "queue_size": queue_size,
            "processing": processing,
            "total_enqueued": int(stats.get("total_enqueued", 0)),
            "total_completed": int(stats.get("total_completed", 0)),
            "total_failed": int(stats.get("total_failed", 0)),
            "total_skipped": int(stats.get("total_skipped", 0)),
            "worker_running": cls._running,
            "last_scan": global_stats.get("last_scan"),
        }

    @classmethod
    async def get_log(cls, limit: int = 50, client_id: str = "") -> list:
        r = await cls.get_redis()
        entries = await r.lrange(LOG_KEY, 0, MAX_LOG_ENTRIES - 1)
        parsed = [json.loads(e) for e in entries]
        if client_id:
            parsed = [e for e in parsed if e.get("client_id") == client_id]
        return parsed[:limit]

    @classmethod
    async def clear_queue(cls):
        r = await cls.get_redis()
        await r.delete(QUEUE_KEY, PROCESSING_KEY)

    # ─── Scanner: Eligibility Engine ──────────────────

    @classmethod
    async def scan_for_eligible(cls, token: str = None, client_id: str = "") -> int:
        """
        Scan local leads (or external CRM when STANDALONE_MODE=False) for eligible email generation.
        """
        r = await cls.get_redis()
        enqueued = 0

        try:
            projects = [] if getattr(settings, "STANDALONE_MODE", True) else await gtmr_client.get_projects(token)
            if not projects:
                # Standalone mode: scan LocalLead rows, skipping normal replied & suppressed contacts
                # (except leads with pending soft-negative closure or re-engagement states)
                from app.models.local_lead import LocalLead
                async with AsyncSessionFactory() as local_db:
                    q = select(LocalLead)
                    if client_id:
                        try:
                            q = q.where(LocalLead.client_id == uuid.UUID(client_id))
                        except ValueError:
                            return 0
                    leads = (await local_db.execute(
                        q.order_by(LocalLead.created_at.desc()).limit(200)
                    )).scalars().all()
                    for ld in leads:
                        neg_state = (ld.custom_fields or {}).get("_neg_followup_state") if isinstance(ld.custom_fields, dict) else None
                        neg_stage = neg_state.get("stage") if isinstance(neg_state, dict) else None
                        if ld.replied and neg_stage not in ("closure_pending", "reengaged_pending"):
                            continue
                        is_sup = (await local_db.execute(
                            select(EmailSuppression.id).where(
                                EmailSuppression.client_id == ld.client_id,
                                EmailSuppression.email == (ld.email or "").strip().lower(),
                            ).limit(1)
                        )).scalar_one_or_none()
                        if is_sup:
                            continue
                        has_draft = (await local_db.execute(
                            select(EmailDraft.id).where(EmailDraft.record_id == ld.id).limit(1)
                        )).scalar_one_or_none()
                        if not has_draft:
                            email_type, priority = ("cold_outreach", 1)
                        else:
                            decision = await cls._evaluate_standalone_followup(local_db, ld)
                            if not decision:
                                continue
                            email_type, priority = decision
                        rid = str(ld.id)
                        if await r.sismember(PROCESSING_KEY, rid):
                            continue
                        queue_items = await r.zrange(QUEUE_KEY, 0, -1)
                        if any(rid in item for item in queue_items):
                            continue
                        await cls.enqueue(rid, str(ld.project_id), str(ld.client_id), email_type, priority)
                        enqueued += 1
                await r.hset(STATS_KEY, "last_scan", datetime.now(timezone.utc).isoformat())
                return enqueued

            for project in projects:
                project_id = project.get("id", "")
                client_id = project.get("client_id", "")

                if not project_id or not client_id:
                    continue

                # Check soul exists
                soul = await gtmr_client.get_soul(project_id, token)
                if not soul:
                    continue  # No soul → can't generate emails

                # Fetch records
                records = await gtmr_client.get_records_for_scan(project_id, token, limit=100)

                for record in records:
                    try:
                        result = await cls._evaluate_lead(
                            r, record, project_id, client_id
                        )
                        if result:
                            email_type, priority = result
                            record_id = record.get("id", "")

                            # Check not already queued/processing
                            is_processing = await r.sismember(PROCESSING_KEY, record_id)
                            if is_processing:
                                continue

                            queue_items = await r.zrange(QUEUE_KEY, 0, -1)
                            already_queued = any(record_id in item for item in queue_items)
                            if already_queued:
                                continue

                            await cls.enqueue(record_id, project_id, client_id, email_type, priority)
                            enqueued += 1
                    except Exception as e:
                        logger.error(f"Email scan error for record: {e}")
                        continue

        except Exception as e:
            logger.error(f"Email scan error: {e}")

        await r.hset(STATS_KEY, "last_scan", datetime.now(timezone.utc).isoformat())
        logger.info(f"Email scan complete: enqueued {enqueued} leads")
        return enqueued

    @classmethod
    async def _evaluate_standalone_followup(cls, db: AsyncSession, lead: Any) -> Optional[tuple]:
        """Determine whether a LocalLead with existing drafts is due for an automatic follow_up or re_engagement."""
        from app.api.policy import get_effective_policy
        from app.models.email_send_job import EmailSendJob

        emails = (await db.execute(
            select(EmailDraft)
            .where(EmailDraft.record_id == lead.id, EmailDraft.client_id == lead.client_id)
            .order_by(EmailDraft.version.desc())
        )).scalars().all()
        if not emails:
            return ("cold_outreach", 1)

        last_email = emails[0]
        if last_email.status != "sent":
            return None

        last_sent_at = last_email.sent_at
        if not last_sent_at:
            job = (await db.execute(
                select(EmailSendJob)
                .where(EmailSendJob.email_draft_id == last_email.id, EmailSendJob.status == "sent")
                .order_by(EmailSendJob.sent_at.desc())
                .limit(1)
            )).scalar_one_or_none()
            last_sent_at = job.sent_at if job else None
        if not last_sent_at:
            return None

        if last_sent_at.tzinfo is None:
            last_sent_at = last_sent_at.replace(tzinfo=timezone.utc)
        days_since_sent = (datetime.now(timezone.utc) - last_sent_at).total_seconds() / 86400.0

        policy = await get_effective_policy(
            str(lead.client_id), str(lead.project_id) if lead.project_id else None, db=db
        )
        guardrails = policy.get("deliverability_guardrails") or {}
        fua = policy.get("follow_up_automation") or {}

        neg_state = (
            lead.custom_fields.get("_neg_followup_state")
            if isinstance(getattr(lead, "custom_fields", None), dict)
            else None
        )
        neg_stage = neg_state.get("stage") if isinstance(neg_state, dict) else None
        is_special_followup = neg_stage in ("closure_pending", "reengaged_pending")

        events = (await db.execute(
            select(EmailTrackingEvent.event_type)
            .where(EmailTrackingEvent.email_draft_id == last_email.id)
        )).scalars().all()
        event_types = set(events)

        if is_special_followup:
            if event_types & {"bounce", "hard_bounce"}:
                return None
            if neg_stage == "closure_pending" and not fua.get("negative_closure_enabled", True):
                return None
            if neg_stage == "reengaged_pending":
                trig = neg_state.get("trigger") if isinstance(neg_state, dict) else ""
                if trig == "click" and not fua.get("reengage_on_click", True):
                    return None
                if trig == "reply" and not fua.get("reengage_on_positive_reply", True):
                    return None
            return ("follow_up", 18 if neg_stage == "reengaged_pending" else 12)

        if not fua.get("enabled", True):
            return None

        if not guardrails.get("stop_on_reply", True) is False and getattr(lead, "replied", False):
            return None

        max_follow_ups = int(guardrails.get("max_follow_ups", 3) or 3)
        follow_up_cnt = sum(1 for e in emails if e.email_type in ("follow_up", "re_engagement"))
        if (max_follow_ups > 0 and follow_up_cnt >= max_follow_ups) or len(emails) >= DEFAULT_CONFIG["max_emails_per_lead"]:
            return None

        if event_types & {"reply", "unsubscribe", "bounce", "hard_bounce"}:
            return None

        click_days = float(fua.get("after_click_days", 1.0))
        no_open_days = float(fua.get("after_no_open_days", DEFAULT_CONFIG["follow_up_after_no_open_days"]))
        open_days = float(fua.get("after_open_days", DEFAULT_CONFIG["follow_up_after_open_days"]))
        re_engage_days = float(fua.get("re_engagement_days", DEFAULT_CONFIG["re_engagement_after_days"]))

        fit_score = 5
        if isinstance(getattr(lead, "custom_fields", None), dict):
            summary = lead.custom_fields.get("_soul_summary")
            if isinstance(summary, dict) and summary.get("fit_score") is not None:
                try:
                    fit_score = int(summary["fit_score"])
                except (TypeError, ValueError):
                    pass

        if days_since_sent >= re_engage_days:
            return ("re_engagement", cls._calculate_priority(fit_score, event_types, "re_engagement"))
        if "click" in event_types and days_since_sent >= click_days:
            return ("follow_up", cls._calculate_priority(fit_score, event_types, "follow_up"))
        if "open" in event_types and days_since_sent >= open_days:
            return ("follow_up", cls._calculate_priority(fit_score, event_types, "follow_up"))
        if "open" not in event_types and days_since_sent >= no_open_days:
            return ("follow_up", cls._calculate_priority(fit_score, event_types, "follow_up"))
        return None

    @classmethod
    async def _evaluate_lead(
        cls, r: aioredis.Redis, record: Dict, project_id: str, client_id: str,
    ) -> Optional[tuple]:
        """
        Evaluate a single lead for email eligibility.
        Returns (email_type, priority) if eligible, None if not.
        """
        data = record.get("data", {})
        record_id = record.get("id", "")
        config = DEFAULT_CONFIG

        # ── Pre-condition 1: Lead has valid, deliverable email ──
        lead_email = (
            data.get("email") or data.get("contact_email") or
            data.get("Email") or data.get("email_address") or ""
        )
        if not lead_email or "@" not in str(lead_email):
            return None  # No email → skip silently

        from app.api.policy import get_effective_policy
        from app.services.email_verification_service import EmailVerificationService
        policy = await get_effective_policy(client_id, project_id)
        verify_res = await EmailVerificationService.verify_email(
            str(lead_email), policy=policy, redis_client=r
        )
        if not verify_res["valid"]:
            logger.info(
                f"🚫 Lead {record_id[:8]} skipped ({lead_email}): {verify_res['reason']}"
            )
            return None

        # ── Pre-condition 2: Lead has been crawled ──
        fc = data.get("_firecrawl", {})
        if not fc or fc.get("firecrawl_status") != "already_crawled":
            return None  # Not crawled → skip

        # ── Pre-condition 3: Lead has GTM summary ──
        soul_summary = data.get("_soul_summary")
        if not soul_summary:
            return None  # No summary → skip

        # ── Pre-condition 4: Fit score threshold ──
        fit_score = soul_summary.get("fit_score", 5)
        try:
            fit_score = int(fit_score)
        except (ValueError, TypeError):
            fit_score = 5
        if fit_score < config["min_fit_score"]:
            return None  # Low fit → skip

        # ── Pre-condition 5: Check suppression ──
        async with AsyncSessionFactory() as db:
            suppressed = await db.execute(
                select(EmailSuppression).where(
                    EmailSuppression.email == str(lead_email).lower(),
                    EmailSuppression.client_id == uuid.UUID(client_id),
                ).limit(1)
            )
            if suppressed.scalar_one_or_none():
                return None  # Suppressed → skip

            # ── Check existing email thread ──
            existing = await db.execute(
                select(EmailDraft)
                .where(
                    EmailDraft.record_id == uuid.UUID(record_id),
                    EmailDraft.client_id == uuid.UUID(client_id),
                )
                .order_by(EmailDraft.version.desc())
            )
            emails = existing.scalars().all()

            if not emails:
                # No emails → generate cold outreach
                priority = cls._calculate_priority(fit_score, None, "cold_outreach")
                return ("cold_outreach", priority)

            # ── Max emails check ──
            if len(emails) >= config["max_emails_per_lead"]:
                return None  # Sequence complete

            last_email = emails[0]  # Most recent (desc order)

            # ── Pending review/send ──
            if last_email.status in ("draft", "approved"):
                return None  # Has pending email → skip

            # ── Bounced ──
            if last_email.status == "bounced":
                return None  # Bad address → skip

            # ── Rejected by auto-approve → retry with same email type ──
            if last_email.status == "rejected":
                priority = cls._calculate_priority(fit_score, None, last_email.email_type or "cold_outreach")
                return (last_email.email_type or "cold_outreach", priority)

            # ── Last email was sent → check timing and tracking ──
            if last_email.status == "sent" and last_email.sent_at:
                days_since_sent = (datetime.now(timezone.utc) - last_email.sent_at.replace(tzinfo=timezone.utc)).days

                # Check tracking events for this email
                tracking = await db.execute(
                    select(EmailTrackingEvent)
                    .where(EmailTrackingEvent.email_draft_id == last_email.id)
                    .order_by(EmailTrackingEvent.created_at.desc())
                )
                events = tracking.scalars().all()
                event_types = {e.event_type for e in events}

                has_open = "open" in event_types
                has_click = "click" in event_types

                # ── Re-engagement: very old thread ──
                if days_since_sent >= config["re_engagement_after_days"]:
                    priority = cls._calculate_priority(fit_score, event_types, "re_engagement")
                    return ("re_engagement", priority)

                # ── Follow-up after click (warm lead!) ──
                if has_click and days_since_sent >= 1:
                    priority = cls._calculate_priority(fit_score, event_types, "follow_up")
                    return ("follow_up", priority)

                # ── Follow-up after open but no click ──
                if has_open and days_since_sent >= config["follow_up_after_open_days"]:
                    priority = cls._calculate_priority(fit_score, event_types, "follow_up")
                    return ("follow_up", priority)

                # ── Follow-up after no open ──
                if not has_open and days_since_sent >= config["follow_up_after_no_open_days"]:
                    priority = cls._calculate_priority(fit_score, event_types, "follow_up")
                    return ("follow_up", priority)

                # Too soon → skip
                return None

        return None

    @staticmethod
    def _calculate_priority(fit_score: int, event_types: Optional[set], email_type: str) -> int:
        """Higher priority = processed first. Range: -10 to +20."""
        priority = 0

        # Fit score boost
        if fit_score >= 8:
            priority += 10
        elif fit_score >= 5:
            priority += 1

        # Engagement boost
        if event_types:
            if "click" in event_types:
                priority += 5
            elif "open" in event_types:
                priority += 3

        # Type adjustment
        if email_type == "re_engagement":
            priority -= 5  # Lower priority for cold leads

        return priority

    # ─── Worker: Process one item ─────────────────────

    @classmethod
    async def process_one(cls) -> bool:
        item = await cls.dequeue()
        if not item:
            return False

        record_id = item["record_id"]
        project_id = item["project_id"]
        client_id = item["client_id"]
        email_type = item.get("email_type", "cold_outreach")

        logger.info(f"Email queue: generating {email_type} for record={record_id[:8]}")

        try:
            # Get a service token for GTMR API calls (or allow standalone LocalLead)
            token = await gtmr_client.get_service_token(client_id)
            if not token:
                from app.models.local_lead import LocalLead
                async with AsyncSessionFactory() as chk_db:
                    has_local = (await chk_db.execute(
                        select(LocalLead.id).where(LocalLead.id == uuid.UUID(record_id)).limit(1)
                    )).scalar_one_or_none()
                if not has_local:
                    await cls.complete(record_id, False, "Lead record not found in local database", client_id=client_id)
                    return True

            async with AsyncSessionFactory() as db:
                # Double-check: skip if unsent email already exists
                existing = await db.execute(
                    select(EmailDraft)
                    .where(
                        EmailDraft.record_id == uuid.UUID(record_id),
                        EmailDraft.client_id == uuid.UUID(client_id),
                        EmailDraft.status.in_(["draft", "approved"]),
                    )
                )
                pending = existing.scalars().first()
                if pending:
                    await cls.skip(record_id, f"Pending {pending.status} email v{pending.version} exists", client_id=client_id)
                    return True

                result = await EmailService.generate_email(
                    db=db,
                    project_id=uuid.UUID(project_id),
                    client_id=uuid.UUID(client_id),
                    record_id=uuid.UUID(record_id),
                    user_id=None,
                    token=token,
                    email_type=email_type,
                    tone=DEFAULT_CONFIG["default_tone"],
                )

                # Auto-approval check (campaign-scoped policy)
                draft = result["email"]
                auto_approved = await cls._try_auto_approve(db, draft, client_id, project_id, allow_regen=True)

                await db.commit()

                version = result.get("context_summary", {}).get("version", "?")
                if auto_approved:
                    await cls.complete(record_id, True, f"v{version} {email_type} generated + auto-approved", client_id=client_id)
                    logger.info(f"Email generated + auto-approved: record={record_id[:8]} v{version}")
                else:
                    await cls.complete(record_id, True, f"v{version} {email_type} generated (pending review)", client_id=client_id)
                    logger.info(f"Email generated: record={record_id[:8]} v{version}")
                return True

        except Exception as e:
            logger.error(f"Email queue error for {record_id[:8]}: {e}")
            await cls.complete(record_id, False, str(e)[:200], client_id=client_id)
            return True

    @classmethod
    async def _try_auto_approve(cls, db: AsyncSession, draft, client_id: str, project_id: str = None, allow_regen: bool = False) -> bool:
        """
        Check if a draft should be auto-approved based on campaign policy.
        Uses 3-level fallback: campaign policy → org policy → default.
        Returns True if auto-approved, False if left as draft.
        """
        try:
            r = await cls.get_redis()
            # Use campaign-scoped policy with fallback chain
            from app.api.policy import get_effective_policy
            policy = await get_effective_policy(client_id, project_id)

            auto_config = policy.get("auto_approve", {})
            if not auto_config.get("enabled", False):
                return False

            # Check confidence score
            ai_meta = draft.ai_metadata or {}
            confidence = ai_meta.get("confidence_score", 0)
            try:
                # Use round() not int() — int(0.85) truncates to 0,
                # but the AI sometimes returns 0.0–1.0 floats instead of 0–100 ints.
                # round(0.85) = 1, round(85.0) = 85 — both correct.
                confidence = round(float(confidence))
            except (ValueError, TypeError):
                confidence = 0

            # Use a lower (or disabled) threshold for follow-up emails.
            # Follow-ups have less fresh personalization data so the AI
            # naturally scores them lower. Cold outreach keeps the 75 bar.
            if draft.email_type == "follow_up":
                min_score = auto_config.get("min_confidence_score_follow_up", 0)
            else:
                min_score = auto_config.get("min_confidence_score", 75)

            # Only gate on confidence when threshold is > 0 (0 = gate disabled)
            if min_score > 0 and confidence < min_score:
                regen_count = int(ai_meta.get("auto_regen_count", 0))
                max_regen   = int(auto_config.get("max_auto_regen", 2))

                if allow_regen and regen_count < max_regen:
                    # ── Mirror the manual "Regenerate" button: delete + regenerate inline ──
                    logger.info(
                        f"\U0001f504 Draft for record={str(draft.record_id)[:8]} scored {confidence} < {min_score} "
                        f"\u2014 auto-regenerating (attempt {regen_count + 1}/{max_regen})"
                    )
                    _project_id = draft.project_id
                    _record_id  = draft.record_id
                    _email_type = draft.email_type
                    _tone       = draft.tone or DEFAULT_CONFIG["default_tone"]

                    try:
                        await db.delete(draft)
                        await db.flush()

                        _token = await gtmr_client.get_service_token(client_id)
                        new_result = await EmailService.generate_email(
                            db=db,
                            project_id=_project_id,
                            client_id=uuid.UUID(client_id),
                            record_id=_record_id,
                            user_id=None,
                            token=_token,
                            email_type=_email_type,
                            tone=_tone,
                        )
                        new_draft = new_result["email"]
                        new_draft.ai_metadata = {
                            **(new_draft.ai_metadata or {}),
                            "auto_regen_count": regen_count + 1,
                        }
                        return await cls._try_auto_approve(
                            db, new_draft, client_id, project_id, allow_regen=True
                        )
                    except Exception as regen_err:
                        logger.warning(
                            f"Auto-regen failed for record={str(_record_id)[:8]}: {regen_err}. "
                            f"Rolling back to preserve original draft."
                        )
                        await db.rollback()  # undo the flush'd DELETE — v1 is preserved
                        return False
                else:
                    # Max retries exhausted (or regen not allowed e.g. sweep context) → reject
                    draft.status = "rejected"
                    draft.ai_metadata = {
                        **ai_meta,
                        "auto_approve_failed_reason": (
                            f"Confidence {confidence} < {min_score}"
                            + (f" (after {regen_count} auto-regen attempt(s))" if regen_count > 0 else "")
                        ),
                        "approval_review": {
                            "reasoning": (
                                f"Confidence score ({confidence}) is below target threshold ({min_score})"
                                + (f" after {regen_count} regeneration attempt(s)." if regen_count > 0 else ".")
                            )
                        }
                    }
                    return False

            # Run content validation checks
            from app.services.email_service import EmailService
            is_valid, err_reason = EmailService.validate_email_content(draft.subject, draft.body)
            if not is_valid:
                draft.status = "rejected"
                draft.ai_metadata = {
                    **ai_meta,
                    "auto_approve_failed_reason": f"Content validation failed: {err_reason}",
                    "approval_review": {
                        "reasoning": f"Draft content validation failed: {err_reason}."
                    }
                }
                return False

            # Phase 1: Pre-send spam linter check (on rendered HTML so markdown links are counted)
            from app.services.spam_checker_service import SpamCheckerService
            from app.services.email_sender_service import EmailSenderService
            rendered_html = EmailSenderService._wrap_in_html(draft.body or "")
            spam_res = SpamCheckerService.analyze_email(
                subject=draft.subject or "",
                body=draft.body or "",
                html_body=rendered_html,
                policy=policy,
                email_type=draft.email_type or "cold_outreach",
            )
            ai_meta = {
                **ai_meta,
                "spam_score": spam_res["spam_score"],
                "spam_risk_level": spam_res["risk_level"],
                "spam_warnings": spam_res["warnings"],
            }
            draft.ai_metadata = ai_meta

            if not spam_res["passed"]:
                regen_count = int(ai_meta.get("auto_regen_count", 0))
                max_regen = int(auto_config.get("max_auto_regen", 2))
                fail_reason = "; ".join(spam_res["blocking_reasons"])

                if allow_regen and regen_count < max_regen:
                    logger.info(
                        f"🛡️ Draft for record={str(draft.record_id)[:8]} failed spam check "
                        f"(score={spam_res['spam_score']}) — auto-regenerating (attempt {regen_count + 1}/{max_regen})"
                    )
                    _project_id = draft.project_id
                    _record_id = draft.record_id
                    _email_type = draft.email_type
                    _tone = draft.tone or DEFAULT_CONFIG["default_tone"]
                    try:
                        await db.delete(draft)
                        await db.flush()
                        _token = await gtmr_client.get_service_token(client_id)
                        new_result = await EmailService.generate_email(
                            db=db,
                            project_id=_project_id,
                            client_id=uuid.UUID(client_id),
                            record_id=_record_id,
                            user_id=None,
                            token=_token,
                            email_type=_email_type,
                            tone=_tone,
                        )
                        new_draft = new_result["email"]
                        new_draft.ai_metadata = {
                            **(new_draft.ai_metadata or {}),
                            "auto_regen_count": regen_count + 1,
                        }
                        return await cls._try_auto_approve(
                            db, new_draft, client_id, project_id, allow_regen=True
                        )
                    except Exception as regen_err:
                        logger.warning(f"Spam-check auto-regen failed: {regen_err}. Preserving draft.")
                        await db.rollback()
                        return False

                draft.status = "rejected"
                draft.ai_metadata = {
                    **ai_meta,
                    "auto_approve_failed_reason": f"Spam check failed: {fail_reason}",
                    "approval_review": {
                        "reasoning": f"Pre-send spam check failed (score {spam_res['spam_score']}): {fail_reason}."
                    },
                }
                return False

            # Check data completeness
            ctx = draft.context_snapshot or {}
            if auto_config.get("require_lead_summary", True) and not ctx.get("had_lead_summary"):
                draft.ai_metadata = {
                    **ai_meta,
                    "auto_approve_failed_reason": "Missing lead summary",
                }
                return False

            # Note: require_website_crawl gate removed — the email generation scanner already
            # requires firecrawl_status == "already_crawled" as a hard pre-condition before any
            # draft is created. had_website_content=false only means pages returned empty text,
            # not that the lead was un-crawled. Blocking auto-approve for this is overly restrictive.

            # Check excluded email types
            excluded = auto_config.get("excluded_email_types", [])
            if draft.email_type in excluded:
                draft.ai_metadata = {
                    **ai_meta,
                    "auto_approve_failed_reason": f"Email type '{draft.email_type}' excluded",
                }
                return False

            # Check daily cap
            max_per_day = auto_config.get("max_auto_approvals_per_day", 50)
            today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            # Per-campaign daily counter (project_id scoped for individual campaign quotas)
            campaign_scope = f"{project_id}:" if project_id else ""
            counter_key = f"gtmr:auto_approve_count:{client_id}:{campaign_scope}{today_start.strftime('%Y%m%d')}"
            today_auto = await r.get(counter_key)
            if today_auto and int(today_auto) >= max_per_day:
                draft.status = "draft"
                draft.ai_metadata = {
                    **ai_meta,
                    "auto_approve_deferred_reason": f"Daily cap reached ({max_per_day})",
                }
                return False

            # All checks passed → auto-approve
            draft.status = "approved"
            draft.ai_metadata = {
                **ai_meta,
                "auto_approved": True,
                "auto_approved_at": datetime.now(timezone.utc).isoformat(),
            }

            # Increment per-campaign daily counter (expires at midnight)
            await r.incr(counter_key)
            await r.expire(counter_key, 86400)

            return True

        except Exception as e:
            logger.error(f"Auto-approve error: {e}")
            return False

    # ─── Phase 2: Regen existing low-confidence drafts ───────────────

    @classmethod
    async def scan_low_confidence_drafts(cls) -> List[str]:
        """
        Find existing 'draft' status emails with low AI confidence scores.
        These are candidates for automatic regeneration.
        Returns a list of draft IDs (up to EMAIL_REGEN_BATCH_SIZE).
        Only targets drafts that have an explicit confidence_score in ai_metadata
        (drafts with no score — e.g. from before auto-approve was enabled — are left untouched).
        """
        from app.database import IS_SQLITE
        if IS_SQLITE:
            async with AsyncSessionFactory() as db:
                rows = (await db.execute(
                    select(EmailDraft)
                    .where(EmailDraft.status.in_(["draft", "rejected"]))
                    .order_by(EmailDraft.created_at.asc())
                    .limit(100)
                )).scalars().all()
                matched = []
                for d in rows:
                    meta = d.ai_metadata if isinstance(d.ai_metadata, dict) else {}
                    if not meta or int(meta.get("auto_regen_count") or 0) >= 2:
                        continue
                    if d.status == "draft" and float(meta.get("confidence_score") or 0) < settings.EMAIL_REGEN_LOW_SCORE_THRESHOLD:
                        matched.append(str(d.id))
                    elif d.status == "rejected":
                        reason = str(meta.get("auto_approve_failed_reason") or "")
                        if reason.startswith("Confidence") or "placeholder" in reason or "Signature" in reason:
                            matched.append(str(d.id))
                    if len(matched) >= settings.EMAIL_REGEN_BATCH_SIZE:
                        break
                return matched
        from sqlalchemy import text
        async with AsyncSessionFactory() as db:
            result = await db.execute(
                text("""
                    SELECT id
                    FROM email_drafts
                    WHERE (
                        (status = 'draft' AND COALESCE((ai_metadata->>'confidence_score')::float, 0) < :threshold)
                        OR (
                            status = 'rejected'
                            AND (
                                ai_metadata->>'auto_approve_failed_reason' LIKE 'Confidence%'
                                OR ai_metadata->>'auto_approve_failed_reason' LIKE '%placeholder%'
                                OR ai_metadata->>'auto_approve_failed_reason' LIKE '%Signature%'
                            )
                        )
                    )
                      AND ai_metadata IS NOT NULL
                      AND COALESCE((ai_metadata->>'auto_regen_count')::int, 0) < 2
                    ORDER BY created_at ASC
                    LIMIT :batch_limit
                """),
                {
                    "threshold": settings.EMAIL_REGEN_LOW_SCORE_THRESHOLD,
                    "batch_limit": settings.EMAIL_REGEN_BATCH_SIZE,
                }
            )
            return [str(row[0]) for row in result.fetchall()]

    @classmethod
    async def _regen_existing_draft(cls, draft_id: str) -> str:
        """
        Regenerate one existing low-confidence draft.
        Same logic as the manual 'Regenerate' button:
          1. Load draft and check it is still in 'draft' or 'rejected' status (race guard)
          2. Delete old draft + flush
          3. Generate new email using same params
          4. Run _try_auto_approve on the new draft
          5. Commit
        Returns: 'approved' | 'regen_scheduled' | 'skipped' | 'error'
        """
        try:
            async with AsyncSessionFactory() as db:
                # Race-condition guard: re-fetch and re-check status
                draft = await db.get(EmailDraft, uuid.UUID(draft_id))
                if not draft:
                    logger.info(f"Regen skipped: draft {draft_id[:8]} no longer exists")
                    return "skipped"
                if draft.status not in ("draft", "rejected"):
                    logger.info(f"Regen skipped: draft {draft_id[:8]} status={draft.status} (already handled)")
                    return "skipped"

                # Snapshot params before delete
                project_id  = draft.project_id
                record_id   = draft.record_id
                client_id   = str(draft.client_id)
                email_type  = draft.email_type
                tone        = draft.tone or DEFAULT_CONFIG["default_tone"]
                regen_count = int((draft.ai_metadata or {}).get("auto_regen_count", 0))

                try:
                    # Step 1: Delete the low-confidence draft
                    await db.delete(draft)
                    await db.flush()

                    # Step 2: Generate a fresh email
                    token = await gtmr_client.get_service_token(client_id)
                    new_result = await EmailService.generate_email(
                        db=db,
                        project_id=project_id,
                        client_id=uuid.UUID(client_id),
                        record_id=record_id,
                        user_id=None,
                        token=token,
                        email_type=email_type,
                        tone=tone,
                    )
                    new_draft = new_result["email"]
                    new_draft.ai_metadata = {
                        **(new_draft.ai_metadata or {}),
                        "auto_regen_count": regen_count + 1,
                    }

                    # Step 3: Auto-approve the new draft (allow inline regen if also low)
                    auto_approved = await cls._try_auto_approve(
                        db, new_draft, client_id, str(project_id), allow_regen=True
                    )
                    await db.commit()

                    status = "approved" if auto_approved else "regen_scheduled"
                    logger.info(
                        f"\U0001f504 Regen existing draft={draft_id[:8]} → record={str(record_id)[:8]} → {status}"
                    )
                    return status

                except Exception as inner_err:
                    logger.warning(
                        f"Regen existing draft {draft_id[:8]} failed during generate/approve: {inner_err}. "
                        f"Rolling back to preserve original draft."
                    )
                    await db.rollback()  # preserve original draft
                    return "error"

        except Exception as e:
            logger.error(f"Regen existing draft {draft_id[:8]} outer error: {e}")
            return "error"

    @classmethod
    async def regen_loop(cls):
        """
        Background loop (Phase 2): periodically finds existing low-confidence
        drafts in the DB and auto-regenerates them in small batches.
        • Runs every EMAIL_REGEN_SCAN_INTERVAL seconds (default 5 min)
        • Processes EMAIL_REGEN_BATCH_SIZE drafts per run (default 5)
        • 3-second delay between each regen (rate-limit AI calls)
        • Redis distributed lock prevents concurrent batch runs
        """
        logger.info("Email regen loop started (Phase 2: existing low-confidence drafts)")
        while cls._running:
            try:
                r = await cls.get_redis()

                # Distributed lock: prevent concurrent regen batches across instances
                locked = await r.set(REGEN_LOCK_KEY, "1", nx=True, ex=120)
                if not locked:
                    logger.debug("Regen loop: lock held by another instance, skipping this cycle")
                    await asyncio.sleep(settings.EMAIL_REGEN_SCAN_INTERVAL)
                    continue

                try:
                    draft_ids = await cls.scan_low_confidence_drafts()
                    if draft_ids:
                        logger.info(f"Regen loop: found {len(draft_ids)} low-confidence draft(s) to process")
                        approved = regen_sched = errors = skipped = 0
                        for draft_id in draft_ids:
                            result = await cls._regen_existing_draft(draft_id)
                            if result == "approved":        approved     += 1
                            elif result == "regen_scheduled": regen_sched += 1
                            elif result == "skipped":        skipped      += 1
                            else:                           errors        += 1
                            # Throttle between AI calls to avoid rate limits
                            await asyncio.sleep(3)

                        logger.info(
                            f"Regen batch complete: {approved} approved, "
                            f"{regen_sched} re-queued, {skipped} skipped, {errors} errors"
                        )
                    else:
                        logger.debug("Regen loop: no low-confidence drafts found")
                finally:
                    await r.delete(REGEN_LOCK_KEY)  # always release lock

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Regen loop error: {e}")

            await asyncio.sleep(settings.EMAIL_REGEN_SCAN_INTERVAL)

        logger.info("Email regen loop stopped")


    # ─── Stale Drafts Cleanup ───────────────────────

    @classmethod
    async def auto_reject_stale_drafts(cls, stale_after_days: int = 7) -> int:
        """
        Auto-reject draft emails that have been sitting unapproved for more than
        `stale_after_days` days. This unblocks the scanner so it can re-generate
        a fresh email for those leads.

        Only targets 'draft' status (not 'approved' — those are ready to send).
        Returns count of drafts rejected.
        """
        from app.database import IS_SQLITE
        if IS_SQLITE:
            cutoff = datetime.now(timezone.utc) - timedelta(days=stale_after_days)
            rejected = 0
            try:
                async with AsyncSessionFactory() as db:
                    rows = (await db.execute(
                        select(EmailDraft).where(EmailDraft.status == "draft", EmailDraft.created_at < cutoff)
                    )).scalars().all()
                    for d in rows:
                        meta = dict(d.ai_metadata) if isinstance(d.ai_metadata, dict) else {}
                        if meta.get("auto_approve_deferred_reason") is not None:
                            continue
                        d.status = "rejected"
                        meta["auto_reject_reason"] = "Stale draft — not approved within 7 days"
                        d.ai_metadata = meta
                        rejected += 1
                    if rejected > 0:
                        await db.commit()
            except Exception as e:
                logger.error(f"Auto-reject stale drafts error: {e}")
            return rejected
        from sqlalchemy import text
        cutoff = datetime.now(timezone.utc) - timedelta(days=stale_after_days)
        rejected = 0
        try:
            async with AsyncSessionFactory() as db:
                result = await db.execute(
                    text("""
                        UPDATE email_drafts
                        SET status = 'rejected',
                            ai_metadata = COALESCE(ai_metadata, '{}'::jsonb) ||
                                '{"auto_reject_reason": "Stale draft — not approved within 7 days"}'::jsonb
                        WHERE status = 'draft'
                          AND created_at < :cutoff
                          AND (ai_metadata->>'auto_approve_deferred_reason') IS NULL
                        RETURNING id
                    """),
                    {"cutoff": cutoff}
                )
                rejected = len(result.fetchall())
                await db.commit()
        except Exception as e:
            logger.error(f"Auto-reject stale drafts error: {e}")

        if rejected > 0:
            logger.info(f"🗑️  Auto-rejected {rejected} stale draft(s) older than {stale_after_days} days")
        return rejected

    @classmethod
    async def stale_drafts_loop(cls):
        logger.info("Stale drafts cleanup loop started")
        while cls._running:
            try:
                await cls.auto_reject_stale_drafts(stale_after_days=7)
                await asyncio.sleep(86400)  # Run once every 24 hours
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Stale drafts loop error: {e}")
                await asyncio.sleep(3600)
        logger.info("Stale drafts cleanup loop stopped")

    @classmethod
    async def sweep_deferred_drafts(cls, batch_limit: int = 50) -> int:
        """
        Scans for drafts deferred due to daily sending caps and attempts auto-approval.
        If today's daily cap is reached for a campaign, _try_auto_approve returns False
        and leaves the draft deferred. When midnight resets the counter, it approves
        the next batch up to the campaign limit and enqueues send jobs.
        """
        from app.database import IS_SQLITE
        if IS_SQLITE:
            approved_count = 0
            try:
                async with AsyncSessionFactory() as db:
                    rows = (await db.execute(
                        select(EmailDraft).where(EmailDraft.status == "draft").order_by(EmailDraft.created_at.asc()).limit(200)
                    )).scalars().all()
                    for draft in rows:
                        meta = draft.ai_metadata if isinstance(draft.ai_metadata, dict) else {}
                        if not meta.get("auto_approve_deferred_reason"):
                            continue
                        if approved_count >= batch_limit:
                            break
                        if await cls._try_auto_approve(
                            db, draft, str(draft.client_id), str(draft.project_id) if draft.project_id else None, allow_regen=True
                        ):
                            approved_count += 1
                    await db.commit()
            except Exception as e:
                logger.error(f"Sweep deferred drafts error: {e}")
            return approved_count
        import uuid
        from sqlalchemy import text
        approved_count = 0
        try:
            async with AsyncSessionFactory() as db:
                result = await db.execute(
                    text("""
                        SELECT id, client_id, project_id
                        FROM email_drafts
                        WHERE status = 'draft'
                          AND ai_metadata->>'auto_approve_deferred_reason' IS NOT NULL
                        ORDER BY created_at ASC
                        LIMIT :batch_limit
                    """),
                    {"batch_limit": batch_limit}
                )
                candidates = result.fetchall()
                if not candidates:
                    return 0

                for row in candidates:
                    draft_id, client_id, project_id = row[0], str(row[1]), str(row[2]) if row[2] else None
                    draft = await db.get(EmailDraft, draft_id if isinstance(draft_id, uuid.UUID) else uuid.UUID(str(draft_id)))
                    if not draft or draft.status != "draft":
                        continue
                    approved = await cls._try_auto_approve(
                        db, draft, client_id, project_id, allow_regen=True
                    )
                    if approved:
                        approved_count += 1

                await db.commit()
        except Exception as e:
            logger.error(f"Sweep deferred drafts error: {e}")

        if approved_count > 0:
            logger.info(f"✨ Auto-approved {approved_count} deferred draft(s) within daily sending quotas")
        return approved_count

    @classmethod
    async def deferred_sweeper_loop(cls):
        logger.info("Deferred drafts daily quota sweeper loop started")
        while cls._running:
            try:
                await cls.sweep_deferred_drafts(batch_limit=50)
                await asyncio.sleep(600)  # Check every 10 minutes
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Deferred drafts sweeper loop error: {e}")
                await asyncio.sleep(60)
        logger.info("Deferred drafts daily quota sweeper loop stopped")


    # ─── Worker & Scanner Loops ─────────────────────

    @classmethod
    async def worker_loop(cls):
        cls._running = True
        logger.info("Email generation worker started")
        while cls._running:
            try:
                r = await cls.get_redis()
                processing = await r.scard(PROCESSING_KEY)
                if processing < settings.EMAIL_QUEUE_MAX_CONCURRENT:
                    processed = await cls.process_one()
                    if not processed:
                        await asyncio.sleep(settings.EMAIL_QUEUE_POLL_INTERVAL)
                else:
                    await asyncio.sleep(settings.EMAIL_QUEUE_POLL_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Email worker error: {e}")
                await asyncio.sleep(settings.EMAIL_QUEUE_POLL_INTERVAL)
        cls._running = False
        logger.info("Email generation worker stopped")

    @classmethod
    async def scanner_loop(cls):
        logger.info("Email scanner started")
        await asyncio.sleep(5)
        while cls._running:
            try:
                await cls.scan_for_eligible()
                await asyncio.sleep(settings.EMAIL_QUEUE_SCAN_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Email scanner error: {e}")
                await asyncio.sleep(settings.EMAIL_QUEUE_SCAN_INTERVAL)
        logger.info("Email scanner stopped")

    # ─── Start / Stop ──────────────────────────────────

    @classmethod
    async def start(cls):
        if cls._running:
            return
        cls._running = True
        cls._worker_task = asyncio.create_task(cls.worker_loop())
        cls._scanner_task = asyncio.create_task(cls.scanner_loop())
        if settings.EMAIL_REGEN_ENABLED:
            cls._regen_task = asyncio.create_task(cls.regen_loop())
        cls._stale_task = asyncio.create_task(cls.stale_drafts_loop())
        cls._deferred_task = asyncio.create_task(cls.deferred_sweeper_loop())
        logger.info("Email queue worker system started")

    @classmethod
    async def stop(cls):
        cls._running = False
        if cls._worker_task:
            cls._worker_task.cancel()
            try: await cls._worker_task
            except asyncio.CancelledError: pass
        if cls._scanner_task:
            cls._scanner_task.cancel()
            try: await cls._scanner_task
            except asyncio.CancelledError: pass
        if cls._regen_task:
            cls._regen_task.cancel()
            try: await cls._regen_task
            except asyncio.CancelledError: pass
        if cls._stale_task:
            cls._stale_task.cancel()
            try: await cls._stale_task
            except asyncio.CancelledError: pass
        if cls._deferred_task:
            cls._deferred_task.cancel()
            try: await cls._deferred_task
            except asyncio.CancelledError: pass
        if cls._redis:
            await cls._redis.close()
            cls._redis = None
        logger.info("Email queue system stopped")
