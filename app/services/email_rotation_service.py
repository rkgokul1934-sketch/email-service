"""
GTMR Email Service - Email Rotation Engine
Orchestrates multi-mailbox and multi-domain sender rotation.
Enforces domain balancing, thread stickiness, deliverability guardrails,
and capacity-based rate limiting.
"""
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from sqlalchemy import select, func, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sender_identity import SenderIdentity
from app.models.campaign_sender import CampaignSender
from app.models.email_send_job import EmailSendJob
from app.models.email_draft import EmailDraft

logger = logging.getLogger(__name__)


class EmailRotationService:
    """Core multi-mailbox and multi-domain rotation service."""

    @classmethod
    async def select_sender_for_email(
        cls,
        db: AsyncSession,
        project_id: uuid.UUID | str,
        client_id: uuid.UUID | str,
        recipient_email: str = "",
        record_id: Optional[uuid.UUID | str] = None,
        policy: Optional[Dict[str, Any]] = None,
        draft_sender_id: Optional[uuid.UUID | str] = None,
        enforce_limits: bool = True,
    ) -> Optional[SenderIdentity]:
        """
        Select the optimal SenderIdentity for an outbound email.
        Handles:
        1. Thread stickiness (lead continuity for follow-up emails)
        2. Pre-assigned draft sender checks
        3. Deliverability and health filtering
        4. Rate limit / daily & hourly capacity filtering
        5. Rotation strategy (domain_balanced, round_robin, capacity_weighted, health_based)
        6. Atomic last_used_at update
        """
        policy = policy or {}
        rotation_cfg = policy.get("rotation") or {}
        strategy = (
            rotation_cfg.get("strategy")
            or policy.get("sender_rotation")
            or "domain_balanced"
        )
        thread_stickiness = rotation_cfg.get(
            "thread_stickiness",
            policy.get("thread_stickiness", True),
        )

        p_id = uuid.UUID(str(project_id)) if project_id else None
        c_id = uuid.UUID(str(client_id)) if client_id else None
        rec_id = uuid.UUID(str(record_id)) if record_id else None

        # ── 1. Thread Stickiness Check ──────────────────────────────────────
        # If this lead (record_id) already received an email in this project,
        # reuse the same sender to preserve conversation continuity & threading headers.
        if thread_stickiness and p_id and rec_id:
            prior_job_stmt = (
                select(EmailSendJob)
                .where(
                    EmailSendJob.project_id == p_id,
                    EmailSendJob.record_id == rec_id,
                    EmailSendJob.status == "sent",
                )
                .order_by(EmailSendJob.sent_at.desc())
                .limit(1)
            )
            prior_job = (await db.execute(prior_job_stmt)).scalar_one_or_none()
            if prior_job and prior_job.sender_id:
                sticky_sender = (await db.execute(
                    select(SenderIdentity).where(
                        SenderIdentity.id == prior_job.sender_id,
                        SenderIdentity.client_id == c_id,
                        SenderIdentity.is_active == True,
                        SenderIdentity.is_verified == True,
                    )
                )).scalar_one_or_none()

                if sticky_sender and sticky_sender.smtp_status != "disconnected":
                    if not enforce_limits or (await cls._is_sender_available(db, sticky_sender, policy)):
                        logger.info(
                            f"📌 Thread stickiness: reusing sender {sticky_sender.email} "
                            f"for lead {str(rec_id)[:8]}"
                        )
                        await cls._record_sender_used(db, sticky_sender, p_id)
                        return sticky_sender

        # ── 2. Pre-assigned Draft Sender Check ──────────────────────────────
        if draft_sender_id:
            try:
                ds_id = uuid.UUID(str(draft_sender_id))
                draft_sender = (await db.execute(
                    select(SenderIdentity).where(
                        SenderIdentity.id == ds_id,
                        SenderIdentity.client_id == c_id,
                        SenderIdentity.is_active == True,
                        SenderIdentity.is_verified == True,
                    )
                )).scalar_one_or_none()
                if draft_sender and draft_sender.smtp_status != "disconnected":
                    if not enforce_limits or (await cls._is_sender_available(db, draft_sender, policy)):
                        logger.info(
                            f"🎯 Using draft pre-assigned sender: {draft_sender.email}"
                        )
                        await cls._record_sender_used(db, draft_sender, p_id)
                        return draft_sender
            except Exception as e:
                logger.warning(f"Error checking draft_sender_id: {e}")

        # ── 3. Candidate Pool Retrieval ─────────────────────────────────────
        candidates: List[SenderIdentity] = []
        if p_id:
            # Query senders assigned to this campaign where CampaignSender.is_active == True
            camp_q = (
                select(SenderIdentity)
                .join(CampaignSender, CampaignSender.sender_id == SenderIdentity.id)
                .where(
                    CampaignSender.project_id == p_id,
                    CampaignSender.client_id == c_id,
                    CampaignSender.is_active == True,
                    SenderIdentity.is_active == True,
                    SenderIdentity.is_verified == True,
                )
            )
            candidates = list((await db.execute(camp_q)).scalars().all())

        # Fallback: if no senders explicitly mapped to campaign, use all client senders
        if not candidates:
            client_q = (
                select(SenderIdentity)
                .where(
                    SenderIdentity.client_id == c_id,
                    SenderIdentity.is_active == True,
                    SenderIdentity.is_verified == True,
                )
            )
            candidates = list((await db.execute(client_q)).scalars().all())

        if not candidates:
            logger.warning(f"No active, verified senders found for client {c_id}")
            return None

        # ── 4. Deliverability & Health Filtering ────────────────────────────
        eligible_candidates: List[SenderIdentity] = []
        now = datetime.now(timezone.utc)
        min_health = policy.get("min_health_score", 30)

        for s in candidates:
            # Skip disconnected or error state SMTP
            if s.smtp_status in ("disconnected", "error"):
                continue

            # Skip if sender is in cooldown
            stats = s.stats or {}
            settings_dict = s.settings or {}
            cooldown_until_str = stats.get("cooldown_until") or settings_dict.get("cooldown_until")
            if cooldown_until_str:
                try:
                    cooldown_until = datetime.fromisoformat(cooldown_until_str.replace("Z", "+00:00"))
                    if cooldown_until > now:
                        continue
                except Exception:
                    pass

            # Health threshold check
            if s.health_score is not None and s.health_score < min_health:
                continue

            eligible_candidates.append(s)

        if not eligible_candidates:
            logger.warning(
                f"All {len(candidates)} sender(s) filtered out by health/circuit breaker rules"
            )
            return None

        # ── 5. Rate Limit & Capacity Check ──────────────────────────────────
        if enforce_limits:
            available_candidates: List[SenderIdentity] = []
            for s in eligible_candidates:
                if await cls._is_sender_available(db, s, policy):
                    available_candidates.append(s)

            if not available_candidates:
                logger.info(
                    f"All {len(eligible_candidates)} eligible sender(s) have reached daily or hourly limits"
                )
                return None
            eligible_candidates = available_candidates

        # ── 6. Rotation Strategy Execution ──────────────────────────────────
        selected_sender = await cls._apply_strategy(
            db, eligible_candidates, strategy, p_id, policy
        )

        if selected_sender:
            await cls._record_sender_used(db, selected_sender, p_id)
            logger.info(
                f"🔄 Rotated sender selected: {selected_sender.email} "
                f"(domain={selected_sender.domain}, strategy={strategy})"
            )

        return selected_sender

    # ── Internal Helpers ──────────────────────────────────────────────────

    @classmethod
    async def _is_sender_available(
        cls,
        db: AsyncSession,
        sender: SenderIdentity,
        policy: Dict[str, Any],
    ) -> bool:
        """Check if a specific sender has remaining daily and hourly capacity."""
        import pytz

        sw = policy.get("sending_windows") or policy.get("sending_window") or {}
        tz_name = sw.get("timezone", "UTC")
        try:
            client_tz = pytz.timezone(tz_name)
        except Exception:
            client_tz = pytz.utc

        now_local = datetime.now(client_tz)
        local_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start = local_midnight.astimezone(pytz.utc).replace(tzinfo=timezone.utc)
        one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)

        # 1. Daily limit
        daily_count = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "sent",
                EmailSendJob.sent_at >= today_start,
            )
        )).scalar() or 0

        rate_limits = policy.get("rate_limits", {})
        policy_daily_cap = rate_limits.get("max_emails_per_day", 0)
        policy_mailbox_cap = rate_limits.get("max_emails_per_mailbox_per_day", 0)

        effective_daily = sender.daily_limit or 50
        if policy_mailbox_cap and policy_mailbox_cap > 0:
            effective_daily = min(effective_daily, policy_mailbox_cap)
        if policy_daily_cap and policy_daily_cap > 0:
            effective_daily = min(effective_daily, policy_daily_cap)

        if daily_count >= effective_daily:
            return False

        # 2. Hourly limit
        hourly_count = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "sent",
                EmailSendJob.sent_at >= one_hour_ago,
            )
        )).scalar() or 0

        stats = sender.stats or {}
        sending_config = stats.get("sending_config", {})
        hourly_limit = sending_config.get("hourly_limit") or rate_limits.get("max_emails_per_hour", 20)

        if hourly_count >= hourly_limit:
            return False

        return True

    @classmethod
    async def _apply_strategy(
        cls,
        db: AsyncSession,
        candidates: List[SenderIdentity],
        strategy: str,
        project_id: Optional[uuid.UUID],
        policy: Dict[str, Any],
    ) -> SenderIdentity:
        """Apply the chosen rotation algorithm across eligible candidates."""
        if len(candidates) == 1:
            return candidates[0]

        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        # ── Strategy: Domain-Balanced Round Robin (Default) ───────────────
        # Alternates between different domains so outbound traffic is balanced
        # across root domains, preventing spam-filter spikes on any single domain.
        if strategy == "domain_balanced":
            # Group candidates by domain
            domain_map: Dict[str, List[SenderIdentity]] = {}
            for s in candidates:
                dom = (s.domain or "").lower()
                if not dom and "@" in s.email:
                    dom = s.email.split("@")[1].lower()
                domain_map.setdefault(dom, []).append(s)

            # Calculate metrics per domain
            domain_scores = []
            for dom, senders in domain_map.items():
                sender_ids = [s.id for s in senders]
                # Total sent today across all senders in this domain
                dom_sents_today = (await db.execute(
                    select(func.count()).where(
                        EmailSendJob.sender_id.in_(sender_ids),
                        EmailSendJob.status == "sent",
                        EmailSendJob.sent_at >= today_start,
                    )
                )).scalar() or 0

                # Most recent send timestamp in this domain
                most_recent_used = max(
                    (s.last_used_at for s in senders if s.last_used_at),
                    default=datetime.min.replace(tzinfo=timezone.utc),
                )

                domain_scores.append({
                    "domain": dom,
                    "senders": senders,
                    "sents_today": dom_sents_today,
                    "most_recent_used": most_recent_used,
                })

            # Sort domains by fewest sents today, then least recently used
            domain_scores.sort(key=lambda d: (d["sents_today"], d["most_recent_used"]))
            chosen_domain_entry = domain_scores[0]
            domain_senders = chosen_domain_entry["senders"]

            # Within the chosen domain, pick the sender used least recently
            domain_senders.sort(
                key=lambda s: (
                    s.last_used_at or datetime.min.replace(tzinfo=timezone.utc),
                    s.id,
                )
            )
            return domain_senders[0]

        # ── Strategy: Capacity Weighted ───────────────────────────────────
        # Prioritizes mailboxes with the highest remaining daily capacity.
        elif strategy == "capacity_weighted":
            scored_candidates = []
            for s in candidates:
                daily_count = (await db.execute(
                    select(func.count()).where(
                        EmailSendJob.sender_id == s.id,
                        EmailSendJob.status == "sent",
                        EmailSendJob.sent_at >= today_start,
                    )
                )).scalar() or 0
                remaining = (s.daily_limit or 50) - daily_count
                scored_candidates.append((remaining, s))

            scored_candidates.sort(
                key=lambda x: (
                    -x[0],  # Most remaining first
                    x[1].last_used_at or datetime.min.replace(tzinfo=timezone.utc),
                )
            )
            return scored_candidates[0][1]

        # ── Strategy: Health Based ────────────────────────────────────────
        # Prioritizes senders with highest health score.
        elif strategy == "health_based":
            candidates.sort(
                key=lambda s: (
                    -(s.health_score or 0),
                    s.last_used_at or datetime.min.replace(tzinfo=timezone.utc),
                )
            )
            return candidates[0]

        # ── Strategy: Standard Round Robin ────────────────────────────────
        # Pure chronological rotation based on last_used_at timestamp.
        else:
            candidates.sort(
                key=lambda s: (
                    s.last_used_at or datetime.min.replace(tzinfo=timezone.utc),
                    s.id,
                )
            )
            return candidates[0]

    @classmethod
    async def _record_sender_used(
        cls,
        db: AsyncSession,
        sender: SenderIdentity,
        project_id: Optional[uuid.UUID],
    ):
        """Atomically record the usage timestamp on sender and campaign_sender."""
        now = datetime.now(timezone.utc)
        sender.last_used_at = now

        if project_id:
            cs = (await db.execute(
                select(CampaignSender).where(
                    CampaignSender.project_id == project_id,
                    CampaignSender.sender_id == sender.id,
                )
            )).scalar_one_or_none()
            if cs:
                cs.last_assigned_at = now

        await db.flush()

    @classmethod
    async def get_campaign_rotation_stats(
        cls,
        db: AsyncSession,
        project_id: uuid.UUID,
        client_id: uuid.UUID,
    ) -> Dict[str, Any]:
        """
        Return comprehensive multi-domain rotation statistics for a campaign.
        Used by the UI to show domain distribution and capacity meters.
        """
        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        one_hour_ago = now - timedelta(hours=1)

        result = await db.execute(
            select(SenderIdentity, CampaignSender.is_primary, CampaignSender.is_active, CampaignSender.rotation_weight)
            .join(CampaignSender, CampaignSender.sender_id == SenderIdentity.id)
            .where(
                CampaignSender.project_id == project_id,
                CampaignSender.client_id == client_id,
            )
        )
        rows = result.all()

        senders_out = []
        domains_summary: Dict[str, Dict[str, Any]] = {}
        total_capacity = 0
        total_sent_today = 0

        for s, is_primary, is_active, rot_weight in rows:
            daily_count = (await db.execute(
                select(func.count()).where(
                    EmailSendJob.sender_id == s.id,
                    EmailSendJob.status == "sent",
                    EmailSendJob.sent_at >= today_start,
                )
            )).scalar() or 0

            hourly_count = (await db.execute(
                select(func.count()).where(
                    EmailSendJob.sender_id == s.id,
                    EmailSendJob.status == "sent",
                    EmailSendJob.sent_at >= one_hour_ago,
                )
            )).scalar() or 0

            dom = s.domain.lower() if s.domain else (s.email.split("@")[1].lower() if "@" in s.email else "unknown")
            daily_limit = s.daily_limit or 50

            sender_data = {
                "id": str(s.id),
                "email": s.email,
                "display_name": s.display_name or "",
                "domain": dom,
                "is_primary": bool(is_primary),
                "is_active": bool(is_active),
                "rotation_weight": rot_weight or 1,
                "daily_limit": daily_limit,
                "sent_today": daily_count,
                "sent_hour": hourly_count,
                "remaining_today": max(0, daily_limit - daily_count),
                "health_score": s.health_score or 100,
                "smtp_status": s.smtp_status or "unknown",
                "last_used_at": s.last_used_at.isoformat() if s.last_used_at else None,
            }
            senders_out.append(sender_data)

            if is_active:
                total_capacity += daily_limit
                total_sent_today += daily_count

                if dom not in domains_summary:
                    domains_summary[dom] = {
                        "domain": dom,
                        "mailboxes_count": 0,
                        "total_capacity": 0,
                        "sent_today": 0,
                        "remaining_today": 0,
                    }
                domains_summary[dom]["mailboxes_count"] += 1
                domains_summary[dom]["total_capacity"] += daily_limit
                domains_summary[dom]["sent_today"] += daily_count
                domains_summary[dom]["remaining_today"] += max(0, daily_limit - daily_count)

        return {
            "project_id": str(project_id),
            "senders": senders_out,
            "total_senders": len(senders_out),
            "active_in_rotation": len([s for s in senders_out if s["is_active"]]),
            "domains": list(domains_summary.values()),
            "total_domains": len(domains_summary),
            "total_daily_capacity": total_capacity,
            "total_sent_today": total_sent_today,
            "total_remaining_today": max(0, total_capacity - total_sent_today),
        }
