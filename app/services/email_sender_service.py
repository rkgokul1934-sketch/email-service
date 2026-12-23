"""
GTMR Email Service - Email Sender Worker
Background worker that sends approved email drafts via SMTP.
Enforces rate limits, sending windows, injects analytics tracking,
handles retries, bounces, and sender health.
"""
import asyncio
import json
import logging
import re
import smtplib
import uuid
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from typing import Optional, Dict

import httpx
import redis.asyncio as aioredis
from sqlalchemy import select, func, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.database import AsyncSessionFactory
from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.email_suppression import EmailSuppression
from app.models.sender_identity import SenderIdentity
from app.gtmr_client import gtmr_client
from app.analytics_client import analytics_client

logger = logging.getLogger(__name__)

# Redis keys
SEND_STATS_KEY = "gtmr:email_send_stats"
SEND_LOG_KEY = "gtmr:email_send_log"
POLICY_KEY = "gtmr:email_policy:{client_id}"
MAX_LOG_ENTRIES = 500

# SMTP error classification
BOUNCE_CODES = {550, 551, 552, 553, 554}
AUTH_FAIL_CODES = {535, 534}
TRANSIENT_CODES = {421, 450, 451, 452}


class EmailSenderService:
    """Background worker that sends approved email drafts via SMTP."""

    _redis: Optional[aioredis.Redis] = None
    _worker_task: Optional[asyncio.Task] = None
    _scanner_task: Optional[asyncio.Task] = None
    _running: bool = False

    # ─── Redis ────────────────────────────────────────

    @classmethod
    async def get_redis(cls) -> aioredis.Redis:
        if cls._redis is not None:
            try:
                await cls._redis.ping()
            except Exception:
                cls._redis = None
        if cls._redis is None:
            from app.core.local_redis import create_redis_client
            cls._redis = create_redis_client(settings.REDIS_URL)
        return cls._redis

    # ─── Policy ───────────────────────────────────────

    @classmethod
    async def _get_policy(cls, client_id: str, project_id: Optional[str] = None) -> dict:
        """Load client email policy from Redis cache or durable database fallback."""
        from app.api.policy import DEFAULT_POLICY, _load_policy_from_db, POLICY_KEY_CAMPAIGN
        r = await cls.get_redis()
        if project_id:
            camp_key = POLICY_KEY_CAMPAIGN.format(client_id=client_id, project_id=project_id)
            cdata = await r.get(camp_key)
            if cdata:
                saved = json.loads(cdata)
                merged = {**DEFAULT_POLICY}
                for k, v in saved.items():
                    merged[k] = {**merged[k], **v} if isinstance(v, dict) and isinstance(merged.get(k), dict) else v
                return merged
            db_camp = await _load_policy_from_db(None, client_id, project_id)
            if db_camp:
                await r.set(camp_key, json.dumps(db_camp))
                merged = {**DEFAULT_POLICY}
                for k, v in db_camp.items():
                    merged[k] = {**merged[k], **v} if isinstance(v, dict) and isinstance(merged.get(k), dict) else v
                return merged

        org_key = POLICY_KEY.format(client_id=client_id)
        data = await r.get(org_key)
        if data:
            saved = json.loads(data)
            merged = {**DEFAULT_POLICY}
            for k, v in saved.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k] = {**merged[k], **v}
                else:
                    merged[k] = v
            return merged
        db_org = await _load_policy_from_db(None, client_id, None)
        if db_org:
            await r.set(org_key, json.dumps(db_org))
            merged = {**DEFAULT_POLICY}
            for k, v in db_org.items():
                merged[k] = {**merged[k], **v} if isinstance(v, dict) and isinstance(merged.get(k), dict) else v
            return merged
        return DEFAULT_POLICY

    # ─── Sending Window ──────────────────────────────

    _COUNTRY_TIMEZONE_MAP = {
        "us": "America/New_York", "usa": "America/New_York", "united states": "America/New_York",
        "ca": "America/Toronto", "canada": "America/Toronto",
        "uk": "Europe/London", "gb": "Europe/London", "united kingdom": "Europe/London",
        "in": "Asia/Kolkata", "india": "Asia/Kolkata",
        "de": "Europe/Berlin", "germany": "Europe/Berlin",
        "fr": "Europe/Paris", "france": "Europe/Paris",
        "nl": "Europe/Amsterdam", "netherlands": "Europe/Amsterdam",
        "au": "Australia/Sydney", "australia": "Australia/Sydney",
        "sg": "Asia/Singapore", "singapore": "Asia/Singapore",
        "ae": "Asia/Dubai", "uae": "Asia/Dubai",
        "united arab emirates": "Asia/Dubai", "dubai": "Asia/Dubai", "abu dhabi": "Asia/Dubai", "sharjah": "Asia/Dubai",
        "jp": "Asia/Tokyo", "japan": "Asia/Tokyo",
    }

    @classmethod
    def _resolve_recipient_timezone(cls, lead_data: dict, fallback_tz: str = "Asia/Kolkata") -> str:
        """Resolve recipient business timezone from lead fields (timezone/country) with safe fallback."""
        if not isinstance(lead_data, dict):
            return fallback_tz
        import pytz
        for key in ("timezone", "tz", "time_zone"):
            candidate = str(lead_data.get(key) or "").strip()
            if candidate:
                try:
                    pytz.timezone(candidate)
                    return candidate
                except Exception:
                    pass
        country = str(lead_data.get("country") or lead_data.get("country_code") or "").strip().lower()
        return cls._COUNTRY_TIMEZONE_MAP.get(country, fallback_tz)

    @staticmethod
    def _is_within_sending_window(policy: dict, tz_override: Optional[str] = None) -> bool:
        """Check if current time is within the configured sending window.
        Handles both legacy flat 'sending_window' and UI 'sending_windows' formats.
        """
        # Resolve whichever key the policy uses
        sw = policy.get("sending_windows") or policy.get("sending_window") or {}

        if not sw.get("enabled"):
            return True  # Window not configured / disabled = always OK

        # Pull window entry (with minute-level precision)
        def _parse_hhmm(val, default_h: int) -> int:
            raw = str(val or "").strip()
            if ":" in raw:
                parts = raw.split(":", 1)
                try:
                    h, m = int(parts[0]), int(parts[1])
                    if 0 <= h <= 23 and 0 <= m <= 59:
                        return h * 60 + m
                except Exception:
                    pass
            try:
                h = int(raw)
                if 0 <= h <= 23:
                    return h * 60
            except Exception:
                pass
            return default_h * 60

        windows_list = sw.get("windows")
        if windows_list and isinstance(windows_list, list) and len(windows_list) > 0:
            # UI format: first window entry
            win = windows_list[0]
            days = win.get("days", ["mon", "tue", "wed", "thu", "fri"])
            start_min = _parse_hhmm(win.get("start", "09:00"), 9)
            end_min = _parse_hhmm(win.get("end", "18:00"), 18)
        else:
            # Legacy / default flat format
            days = sw.get("days", ["mon", "tue", "wed", "thu", "fri"])
            try:
                sh = int(sw.get("start_hour", 9))
                sm = int(sw.get("start_minute", 0))
                eh = int(sw.get("end_hour", 18))
                em = int(sw.get("end_minute", 0))
                start_min = sh * 60 + sm
                end_min = eh * 60 + em
            except Exception:
                start_min, end_min = 9 * 60, 18 * 60

        # Timezone
        tz_name = tz_override or sw.get("timezone", "Asia/Kolkata")
        try:
            import pytz
            tz = pytz.timezone(tz_name)
        except Exception:
            return True  # Bad timezone = skip check

        now = datetime.now(tz)
        day_name = now.strftime("%a").lower()  # "mon", "tue", ...

        # Excluded dates & day/minute-precision checks (supports overnight windows)
        excluded = sw.get("excluded_dates", [])
        today_str = now.strftime("%Y-%m-%d")
        now_min = now.hour * 60 + now.minute

        if start_min < end_min:
            if today_str in excluded:
                return False
            if day_name not in days:
                return False
            if not (start_min <= now_min < end_min):
                return False
        elif start_min > end_min:
            if now_min >= start_min:
                if today_str in excluded or day_name not in days:
                    return False
            elif now_min < end_min:
                prev_dt = now - timedelta(days=1)
                prev_day = prev_dt.strftime("%a").lower()
                prev_date_str = prev_dt.strftime("%Y-%m-%d")
                if prev_date_str in excluded or prev_day not in days:
                    return False
            else:
                return False
        else:
            return False

        return True

    # ─── Rate Limiting ───────────────────────────────

    @staticmethod
    async def _check_rate_limits(
        db: AsyncSession,
        sender: SenderIdentity,
        policy: dict | None = None,
    ) -> Optional[str]:
        """Check if sender is within daily and hourly limits. Returns skip reason or None."""
        import pytz

        # Determine the client's configured timezone
        sw = (policy or {}).get("sending_windows") or (policy or {}).get("sending_window") or {}
        tz_name = sw.get("timezone", "UTC")
        try:
            client_tz = pytz.timezone(tz_name)
        except Exception:
            client_tz = pytz.utc

        # Today's boundaries in the client's local timezone converted to UTC for DB
        now_local = datetime.now(client_tz)
        local_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start = local_midnight.astimezone(pytz.utc).replace(tzinfo=timezone.utc)

        now = datetime.now(timezone.utc)
        one_hour_ago = now - timedelta(hours=1)

        # Daily limit — effective = min(sender warm-up limit, policy cap)
        # Gap 2: warm-up may set sender.daily_limit to a low value (e.g. 20),
        # but policy.rate_limits.max_emails_per_day could be higher or lower.
        # We respect BOTH by taking the stricter (minimum) of the two.
        daily_count = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "sent",
                EmailSendJob.sent_at >= today_start,
            )
        )).scalar() or 0

        rate_limits_pre = (policy or {}).get("rate_limits", {})
        policy_daily_pre = rate_limits_pre.get("max_emails_per_day", 0)
        effective_daily = sender.daily_limit
        if policy_daily_pre and policy_daily_pre > 0:
            effective_daily = min(effective_daily, policy_daily_pre)

        if daily_count >= effective_daily:
            return f"Daily limit reached ({daily_count}/{effective_daily})"

        # Hourly limit (sender specific)
        stats = sender.stats or {}
        sending_config = stats.get("sending_config", {})
        hourly_limit = sending_config.get("hourly_limit", 20)

        hourly_count = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "sent",
                EmailSendJob.sent_at >= one_hour_ago,
            )
        )).scalar() or 0

        if hourly_count >= hourly_limit:
            return f"Hourly limit reached ({hourly_count}/{hourly_limit})"

        # Policy-level rate limits (secondary cap)
        rate_limits = (policy or {}).get("rate_limits", {})

        # Per-client daily cap (across all senders)
        policy_max_day = rate_limits.get("max_emails_per_day", 0)
        if policy_max_day and policy_max_day > 0:
            client_daily_count = (await db.execute(
                select(func.count()).where(
                    EmailSendJob.client_id == sender.client_id,
                    EmailSendJob.status == "sent",
                    EmailSendJob.sent_at >= today_start,
                )
            )).scalar() or 0
            if client_daily_count >= policy_max_day:
                return f"Policy daily cap reached ({client_daily_count}/{policy_max_day})"

        # Per-client hourly cap
        policy_max_hour = rate_limits.get("max_emails_per_hour", 0)
        if policy_max_hour and policy_max_hour > 0:
            client_hourly_count = (await db.execute(
                select(func.count()).where(
                    EmailSendJob.client_id == sender.client_id,
                    EmailSendJob.status == "sent",
                    EmailSendJob.sent_at >= one_hour_ago,
                )
            )).scalar() or 0
            if client_hourly_count >= policy_max_hour:
                return f"Policy hourly cap reached ({client_hourly_count}/{policy_max_hour})"

        # Per-mailbox daily cap (this sender specifically)
        policy_max_mailbox = rate_limits.get("max_emails_per_mailbox_per_day", 0)
        if policy_max_mailbox and policy_max_mailbox > 0:
            if daily_count >= policy_max_mailbox:
                return f"Policy mailbox daily cap reached ({daily_count}/{policy_max_mailbox})"

        # Minimum delay between sends (per sender)
        min_delay = rate_limits.get("min_delay_between_emails_seconds", 0)
        if min_delay and min_delay > 0:
            last_sent_result = await db.execute(
                select(EmailSendJob.sent_at)
                .where(
                    EmailSendJob.sender_id == sender.id,
                    EmailSendJob.status == "sent",
                )
                .order_by(EmailSendJob.sent_at.desc())
                .limit(1)
            )
            last_sent = last_sent_result.scalar_one_or_none()
            if last_sent:
                elapsed = (now - last_sent.replace(tzinfo=timezone.utc)).total_seconds()
                if elapsed < min_delay:
                    remaining = int(min_delay - elapsed)
                    return f"Min delay not met ({remaining}s remaining)"

        return None

    # ─── Content Rules ───────────────────────────────

    @staticmethod
    def _check_content_rules(draft, policy: dict, html_body: Optional[str] = None) -> Optional[str]:
        """Gap 10 + Phase 1: Enforce content_rules and pre-send spam checks on rendered HTML.
        Returns a rejection reason string, or None if the draft passes.
        """
        from app.services.spam_checker_service import SpamCheckerService

        body = draft.body or ""
        subject = draft.subject or ""
        rendered_html = html_body if html_body is not None else EmailSenderService._wrap_in_html(body)

        result = SpamCheckerService.analyze_email(
            subject=subject,
            body=body,
            html_body=rendered_html,
            policy=policy,
            email_type=getattr(draft, "email_type", "cold_outreach") or "cold_outreach",
        )
        if not result["passed"] and result["blocking_reasons"]:
            return result["blocking_reasons"][0]

        return None

    # ─── Deliverability Guardrails ───────────────────

    @classmethod
    async def _check_sender_guardrails(
        cls, sender, policy: dict, db
    ) -> Optional[str]:
        """Gaps 3-8: Check deliverability guardrails for a sender.
        - Gap 6: Auto-resume sender if cooldown has expired
        - Gap 7: Skip send if DNS verification fails (SPF/DKIM)
        - Gap 8: Skip send if domain is blacklisted
        - Gaps 3,4,5: Auto-pause sender if bounce/complaint rate exceeds threshold
        Returns a skip reason string, or None if the sender is clear to send.
        Per-sender scope: only the offending sender is paused, not the entire account.
        """
        from app.models.domain_health import DomainHealthSnapshot
        guardrails = (policy or {}).get("deliverability_guardrails", {})
        now = datetime.now(timezone.utc)

        # Gap 6: Auto-resume from cooldown
        stats = dict(sender.stats or {})
        paused_until_str = stats.get("paused_until")
        if paused_until_str:
            try:
                paused_until = datetime.fromisoformat(paused_until_str)
                if paused_until.tzinfo is None:
                    paused_until = paused_until.replace(tzinfo=timezone.utc)
                if now >= paused_until:
                    # Cooldown expired — re-activate sender
                    stats.pop("paused_until", None)
                    stats.pop("paused_reason", None)
                    sender.stats = stats
                    sender.is_active = True
                    await db.flush()
                    logger.info(
                        f"✅ Sender {sender.email} auto-resumed after cooldown"
                    )
                else:
                    remaining = int((paused_until - now).total_seconds() / 3600)
                    return f"Sender in cooldown — {remaining}h remaining"
            except Exception as e:
                logger.warning(f"Cooldown parse error for {sender.email}: {e}")

        if not sender.is_active:
            return "Sender inactive"

        # Gap 7: DNS verification (only if enabled; no snapshot → allow with warning)
        if guardrails.get("require_dns_verification"):
            try:
                snap_result = await db.execute(
                    select(DomainHealthSnapshot)
                    .where(DomainHealthSnapshot.sender_id == sender.id)
                    .order_by(DomainHealthSnapshot.created_at.desc())
                    .limit(1)
                )
                snap = snap_result.scalar_one_or_none()
                if snap:
                    if snap.spf_status != "pass" or snap.dkim_status != "pass":
                        return (
                            f"DNS verification failed: "
                            f"SPF={snap.spf_status}, DKIM={snap.dkim_status}"
                        )
                else:
                    # No snapshot available — allow but warn (never block indefinitely)
                    logger.warning(
                        f"⚠️  No DNS health snapshot for {sender.email} "
                        f"— allowing send (require_dns_verification=True)"
                    )
            except Exception as e:
                logger.warning(f"DNS check error for {sender.email} (non-fatal): {e}")

        # Gap 8: Blacklist check
        if guardrails.get("blacklist_check_enabled", True):
            try:
                snap_result = await db.execute(
                    select(DomainHealthSnapshot)
                    .where(DomainHealthSnapshot.sender_id == sender.id)
                    .order_by(DomainHealthSnapshot.created_at.desc())
                    .limit(1)
                )
                snap = snap_result.scalar_one_or_none()
                if snap and snap.blacklist_status == "blacklisted":
                    return f"Sender domain is blacklisted — stopping send"
            except Exception as e:
                logger.warning(f"Blacklist check error for {sender.email} (non-fatal): {e}")

        # Gaps 3,4,5: Bounce/complaint rate breach → auto-pause sender (per-sender)
        if guardrails.get("auto_pause_on_breach", True):
            try:
                max_bounce = guardrails.get("max_bounce_rate_percent", 5)
                max_complaint = guardrails.get("max_complaint_rate_percent", 0.1)
                cooldown_hours = guardrails.get("cooldown_hours", 24)
                window_start = now - timedelta(hours=24)
                breach_reset_str = stats.get("breach_reset_at")
                if breach_reset_str:
                    try:
                        reset_dt = datetime.fromisoformat(breach_reset_str.replace("Z", "+00:00"))
                        if reset_dt.tzinfo is None:
                            reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                        if reset_dt > window_start:
                            window_start = reset_dt
                    except Exception:
                        pass

                # Need at least 10 sends in window for a meaningful rate
                total_attempted = (await db.execute(
                    select(func.count()).where(
                        EmailSendJob.sender_id == sender.id,
                        EmailSendJob.status.in_(["sent", "bounced"]),
                        EmailSendJob.sent_at >= window_start,
                    )
                )).scalar() or 0

                if total_attempted >= 10:
                    bounced_count = (await db.execute(
                        select(func.count()).where(
                            EmailSendJob.sender_id == sender.id,
                            EmailSendJob.status == "bounced",
                            EmailSendJob.sent_at >= window_start,
                        )
                    )).scalar() or 0

                    bounce_rate = (bounced_count / total_attempted) * 100

                    if bounce_rate > max_bounce:
                        paused_until = now + timedelta(hours=cooldown_hours)
                        new_stats = dict(sender.stats or {})
                        new_stats["paused_until"] = paused_until.isoformat()
                        new_stats["paused_reason"] = (
                            f"Bounce rate {bounce_rate:.1f}% exceeded {max_bounce}% "
                            f"(24h window: {bounced_count}/{total_attempted} bounced)"
                        )
                        sender.stats = new_stats
                        sender.is_active = False
                        await db.flush()
                        logger.warning(
                            f"🛑 Sender {sender.email} auto-paused: "
                            f"bounce rate {bounce_rate:.1f}% > {max_bounce}% "
                            f"(cooldown: {cooldown_hours}h)"
                        )
                        return (
                            f"Sender paused: bounce rate {bounce_rate:.1f}% "
                            f"exceeded {max_bounce}% threshold"
                        )

                    # Phase 3: Complaint-rate breach check
                    from app.models.email_tracking_event import EmailTrackingEvent
                    complaint_count = (await db.execute(
                        select(func.count())
                        .select_from(EmailTrackingEvent)
                        .join(EmailSendJob, EmailTrackingEvent.send_job_id == EmailSendJob.id)
                        .where(
                            EmailSendJob.sender_id == sender.id,
                            EmailTrackingEvent.event_type == "complaint",
                            EmailTrackingEvent.created_at >= window_start,
                        )
                    )).scalar() or 0

                    complaint_rate = (complaint_count / total_attempted) * 100
                    if complaint_rate > max_complaint:
                        paused_until = now + timedelta(hours=cooldown_hours)
                        new_stats = dict(sender.stats or {})
                        new_stats["paused_until"] = paused_until.isoformat()
                        new_stats["paused_reason"] = (
                            f"Complaint rate {complaint_rate:.2f}% exceeded {max_complaint}% "
                            f"(24h window: {complaint_count}/{total_attempted} complaints)"
                        )
                        sender.stats = new_stats
                        sender.is_active = False
                        await db.flush()
                        logger.warning(
                            f"🛑 Sender {sender.email} auto-paused: "
                            f"complaint rate {complaint_rate:.2f}% > {max_complaint}% "
                            f"(cooldown: {cooldown_hours}h)"
                        )
                        return (
                            f"Sender paused: complaint rate {complaint_rate:.2f}% "
                            f"exceeded {max_complaint}% threshold"
                        )

            except Exception as e:
                logger.warning(
                    f"Bounce rate guardrail check error for {sender.email} (non-fatal): {e}"
                )

        return None

    # ─── Send-Time Optimization ──────────────────────

    @staticmethod
    def _is_within_preferred_time(sto: dict, tz_override: Optional[str] = None) -> bool:
        """Gap 11: Check if current time is within STO preferred hours and days.
        Returns True if STO is not configured or if current time matches preferences.
        If preferred_hours have passed today, returns False (scanner will retry next cycle).
        """
        import pytz
        preferred_hours = sto.get("preferred_hours", [])
        preferred_days = sto.get("preferred_days", [])

        # No preferences = always OK
        if not preferred_hours and not preferred_days:
            return True

        try:
            tz_name = tz_override or sto.get("default_timezone", "Asia/Kolkata")
            tz = pytz.timezone(tz_name)
            now = datetime.now(tz)
        except Exception:
            return True  # Bad timezone — don't block sends

        if preferred_days:
            day_name = now.strftime("%a").lower()  # "mon", "tue", ...
            if day_name not in preferred_days:
                return False

        if preferred_hours:
            if now.hour not in preferred_hours:
                return False

        return True

    # ─── HTML Wrapping ───────────────────────────────

    @staticmethod
    def _sanitize_url(raw: str) -> str:
        """Strip accidental markdown link wrappers, stray brackets, and trailing backslashes from URLs."""
        if not raw:
            return ""
        s = raw.strip()
        # If link is enclosed in markdown: [anchor](url) or [url\](url)
        m = re.search(r'\((https?://[^\s\)]+)\)', s)
        if m and (s.startswith('[') or s.startswith(r'\[')):
            s = m.group(1)
        elif s.startswith('[') or s.startswith(r'\['):
            s = s.lstrip(r'\[')
            if ']' in s:
                s = s[:s.find(']')]
            elif r'\]' in s:
                s = s[:s.find(r'\]')]
        # Clean trailing backslashes
        while s.endswith('\\'):
            s = s[:-1]
        # Clean trailing slashes on image files like .png/ or .gif/
        if re.search(r'\.(png|gif|jpg|jpeg|svg)/+$', s, flags=re.IGNORECASE):
            s = re.sub(r'/+$', '', s)
        # Strip any stray brackets, quotes, whitespace
        s = s.strip("[]'\" \t\n\r")
        return s

    @staticmethod
    def _clean_html_wire(html: str) -> str:
        """Authoritatively strip any markdown link envelopes, stray brackets, or backslashes from attributes."""
        import re
        if not html:
            return ""
        # 1. Unpack markdown link envelope in href or src:
        # e.g. href="[https://...\](https://...)" -> href="https://..."
        # e.g. src="[https://...\](https://...)" -> src="https://..."
        html = re.sub(
            r'''(href|src)=["']\s*\\?\[.*?\\?\]\((https?://[^)"']+?)\\?/?\)\s*["']''',
            r'\1="\2"',
            html,
            flags=re.IGNORECASE
        )
        # 2. Strip stray brackets or trailing backslashes inside href/src attributes:
        def _clean_attr(match):
            attr = match.group(1)
            val = match.group(2)
            cleaned = EmailSenderService._sanitize_url(val)
            return f'{attr}="{cleaned}"'

        html = re.sub(r'''(href|src)=["']([^"']+)["']''', _clean_attr, html, flags=re.IGNORECASE)
        return html

    @staticmethod
    def _wrap_in_html(body: str) -> str:
        """Convert plain text body with markdown elements to clean, styled HTML."""
        import re
        if not body:
            return ""

        body_stripped = body.strip()
        # If already a full HTML document, preserve it directly without double-wrapping
        if body_stripped.lower().startswith("<!doctype html") or "<html" in body_stripped.lower():
            return EmailSenderService._clean_html_wire(body_stripped)

        # 1. Convert markdown bold **text** to <strong>text</strong>
        processed = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', body)

        # 2. Convert markdown links [text](url) to <a href="url">text</a> with sanitized URLs
        def _format_markdown_link(m):
            anchor = m.group(1).strip()
            raw_url = m.group(2).strip()
            clean_url = EmailSenderService._sanitize_url(raw_url)
            return f'<a href="{clean_url}" style="color: #2563eb; text-decoration: underline;">{anchor}</a>'

        processed = re.sub(
            r'\[([^\]]+)\]\((https?://[^\s\)]+)\)',
            _format_markdown_link,
            processed,
        )

        # 3. Autolink standalone raw URLs not already inside an href attribute or tag
        raw_url_pattern = re.compile(r'(?<!href=["\'])(?<!["\'>])(https?://[^\s<>"\'\)]+)')
        processed = raw_url_pattern.sub(
            r'<a href="\1" style="color: #2563eb; text-decoration: underline;">\1</a>',
            processed,
        )

        # 4. Parse bullet points (• item) into styled <ul> and <li> structures
        lines = processed.split("\n")
        in_list = False
        html_lines = []

        for line in lines:
            stripped = line.strip()
            # Match bullet points starting with • or *
            if stripped.startswith("•") or stripped.startswith("*"):
                item_content = stripped[1:].strip()
                if not in_list:
                    html_lines.append('<ul style="margin: 10px 0; padding-left: 20px; list-style-type: disc;">')
                    in_list = True
                html_lines.append(f'<li style="margin-bottom: 6px;">{item_content}</li>')
            else:
                if in_list:
                    html_lines.append('</ul>')
                    in_list = False
                html_lines.append(line)
        
        if in_list:
            html_lines.append('</ul>')

        # Reconstruct paragraphs
        processed_body = "\n".join(html_lines)
        html_paragraphs = processed_body.replace("\n\n", "</p><p>").replace("\n", "<br>")

        # Clean up double breaks around list elements
        html_paragraphs = html_paragraphs.replace("<p></ul>", "</ul>").replace("<ul></p>", "<ul>")

        full_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
             max-width: 640px; margin: 0; padding: 0; color: #1a1a1a;
             font-size: 14px; line-height: 1.55;">
<p>{html_paragraphs}</p>
</body></html>"""
        return EmailSenderService._clean_html_wire(full_html)

    # ─── SMTP Send ───────────────────────────────────

    @staticmethod
    def _decrypt_password(encrypted: str) -> str:
        from cryptography.fernet import Fernet
        key = settings.SMTP_ENCRYPTION_KEY or ""
        if not key:
            raise ValueError("SMTP_ENCRYPTION_KEY not configured")
        f = Fernet(key.encode() if isinstance(key, str) else key)
        return f.decrypt(encrypted.encode()).decode()


    @staticmethod
    async def _fetch_document_bytes(doc) -> bytes:
        """
        Fetch the raw bytes of a document file for MIME attachment.
        Supports local disk storage and S3.
        Returns bytes or raises an exception that callers should catch.
        """
        if doc.storage_backend == "s3":
            import boto3
            import asyncio as _asyncio
            from app.config import settings as _settings
            bucket = getattr(_settings, "S3_BUCKET_NAME", None)
            if not bucket:
                raise ValueError("S3_BUCKET_NAME not configured")
            key = doc.storage_path

            def _download_s3() -> bytes:
                s3 = boto3.client(
                    "s3",
                    aws_access_key_id=getattr(_settings, "AWS_ACCESS_KEY_ID", None),
                    aws_secret_access_key=getattr(_settings, "AWS_SECRET_ACCESS_KEY", None),
                    region_name=getattr(_settings, "AWS_REGION", "us-east-1"),
                )
                obj = s3.get_object(Bucket=bucket, Key=key)
                return obj["Body"].read()

            # Run the blocking boto3 call in the thread-pool to avoid blocking the event loop
            loop = _asyncio.get_event_loop()
            return await loop.run_in_executor(None, _download_s3)
        else:
            # Local disk — also run in executor to avoid blocking on large files
            import asyncio as _asyncio

            def _read_local() -> bytes:
                with open(doc.storage_path, "rb") as fh:
                    return fh.read()

            loop = _asyncio.get_event_loop()
            return await loop.run_in_executor(None, _read_local)


    @staticmethod
    def _build_unsubscribe_url(sender, tracking_config: dict, tracking_id: str) -> str:
        """Build the /t/u/{tracking_id} one-click unsubscribe URL."""
        tracking_base = (
            getattr(sender, "tracking_domain", None)
            or (tracking_config or {}).get("tracking_domain")
            or settings.BASE_URL
            or settings.GTMR_API_URL
        ).rstrip("/")
        base_no_api = tracking_base.replace("/api/v1", "").rstrip("/")
        return f"{base_no_api}/api/v1/email-service/t/u/{tracking_id}"

    @staticmethod
    def _inject_unsubscribe_footer(html_body: str, plain_body: str, unsub_url: str) -> tuple[str, str]:
        """Append a clean unsubscribe footer if one is not already present."""
        if not unsub_url:
            return html_body, plain_body

        new_html = html_body or ""
        new_plain = plain_body or ""

        if "unsubscribe" not in new_html.lower():
            footer_html = (
                '<p style="margin-top: 24px; padding-top: 12px; border-top: 1px solid #e2e8f0; '
                'font-size: 12px; color: #64748b;">'
                f'If you prefer not to receive these emails, you can '
                f'<a href="{unsub_url}" style="color: #64748b; text-decoration: underline;">unsubscribe</a>.'
                '</p>'
            )
            pixel_match = re.search(
                r'<img[^>]+src=["\'][^"\']*(?:/t/o/|/t/px/)[^"\']*["\'][^>]*\/?>',
                new_html,
                flags=re.IGNORECASE,
            )
            if pixel_match:
                idx = pixel_match.start()
                new_html = new_html[:idx] + footer_html + new_html[idx:]
            elif "</body>" in new_html:
                new_html = new_html.replace("</body>", f"{footer_html}</body>")
            else:
                new_html = new_html + footer_html

        if new_plain and "unsubscribe" not in new_plain.lower():
            new_plain = f"{new_plain.rstrip()}\n\n---\nUnsubscribe: {unsub_url}"

        return new_html, new_plain

    @staticmethod
    def _is_tracking_domain_aligned(sender_domain: str, tracking_url: str) -> bool:
        """Return True if tracking_url shares the same root domain (last 2 labels) as sender_domain."""
        from urllib.parse import urlparse
        if not sender_domain or not tracking_url:
            return True
        s_dom = sender_domain.strip().lower().rstrip(".")
        try:
            t_host = (urlparse(tracking_url).hostname or "").strip().lower().rstrip(".")
        except Exception:
            return False
        if not t_host:
            return False
        s_parts = s_dom.split(".")
        t_parts = t_host.split(".")
        s_root = ".".join(s_parts[-2:]) if len(s_parts) >= 2 else s_dom
        t_root = ".".join(t_parts[-2:]) if len(t_parts) >= 2 else t_host
        return s_root == t_root

    @classmethod
    def _send_smtp(
        cls, sender: SenderIdentity, recipient_email: str,
        subject: str, html_body: str, plain_body: str = "", attachments: list = None,
        unsubscribe_url: Optional[str] = None,
        plain_text_only: bool = False,
        in_reply_to: Optional[str] = None,
        references: Optional[str] = None,
    ) -> Dict:
        """
        Synchronous SMTP send. Returns dict with success/error info.
        Runs in executor to avoid blocking the event loop.

        attachments: optional list of dicts:
          [{"filename": "doc.pdf", "data": bytes, "content_type": "application/pdf"}, ...]
        """
        try:
            password = cls._decrypt_password(sender.smtp_password_encrypted)
        except Exception as e:
            return {"success": False, "error": f"decrypt_failed: {e}", "code": -1}

        try:
            if sender.smtp_encryption == "ssl":
                server = smtplib.SMTP_SSL(sender.smtp_host, sender.smtp_port, timeout=30)
            else:
                server = smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=30)
                server.ehlo()
                if sender.smtp_encryption == "tls":
                    server.starttls()
                    server.ehlo()

            # Only authenticate if credentials are configured (skip for no-auth servers like Mailpit)
            if sender.smtp_username:
                server.login(sender.smtp_username, password)

            # Build email MIME structure (pure text/plain if plain_text_only, else HTML + Plain)
            if plain_text_only:
                text_payload = plain_body or re.sub(r"<[^>]+>", "", html_body or "")
                if attachments:
                    msg = MIMEMultipart("mixed")
                    msg.attach(MIMEText(text_payload, "plain", "utf-8"))
                    for att in attachments:
                        part = MIMEApplication(att["data"], Name=att["filename"])
                        part["Content-Disposition"] = f'attachment; filename="{att["filename"]}"'
                        msg.attach(part)
                else:
                    msg = MIMEText(text_payload, "plain", "utf-8")
            elif attachments:
                # Mixed message: Body parts + file attachments
                msg = MIMEMultipart("mixed")
                body_part = MIMEMultipart("alternative")
                if plain_body:
                    body_part.attach(MIMEText(plain_body, "plain"))
                body_part.attach(MIMEText(html_body, "html"))
                msg.attach(body_part)
                for att in attachments:
                    part = MIMEApplication(att["data"], Name=att["filename"])
                    part["Content-Disposition"] = f'attachment; filename="{att["filename"]}"'
                    msg.attach(part)
            else:
                msg = MIMEMultipart("alternative")
                if plain_body:
                    msg.attach(MIMEText(plain_body, "plain"))
                msg.attach(MIMEText(html_body, "html"))

            msg["Subject"] = subject
            sender_display = (
                sender.display_name
                or (sender.email.split("@")[0] if sender.email and "@" in sender.email else "Sender")
            )
            msg["From"] = f"{sender_display} <{sender.email}>"
            msg["To"] = recipient_email
            sender_domain = (
                getattr(sender, "domain", None)
                or (sender.email.split("@")[1] if sender.email and "@" in sender.email else "localhost.localdomain")
            )
            if not msg.get("Message-ID"):
                msg["Message-ID"] = f"<{uuid.uuid4()}@{sender_domain}>"
            if in_reply_to:
                msg["In-Reply-To"] = in_reply_to
                msg["References"] = references or in_reply_to

            # Phase 2: RFC 8058 One-Click Unsubscribe headers
            effective_unsub = unsubscribe_url
            if not effective_unsub and html_body:
                m_unsub = re.search(r'href=["\']([^"\']*/t/u/[^"\']+)["\']', html_body, re.IGNORECASE)
                if m_unsub:
                    effective_unsub = m_unsub.group(1)
            if effective_unsub:
                msg["List-Unsubscribe"] = f"<{effective_unsub}>"
                msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

            server.send_message(msg)
            server.quit()

            return {"success": True, "message_id": msg.get("Message-ID", ""), "attachments_count": len(attachments or [])}

        except smtplib.SMTPRecipientsRefused as e:
            code = list(e.recipients.values())[0][0] if e.recipients else 550
            return {"success": False, "error": f"recipient_refused: {e}", "code": code}
        except smtplib.SMTPAuthenticationError as e:
            return {"success": False, "error": f"auth_failed: {e}", "code": 535}
        except smtplib.SMTPSenderRefused as e:
            return {"success": False, "error": f"sender_refused: {e}", "code": e.smtp_code}
        except smtplib.SMTPServerDisconnected as e:
            return {"success": False, "error": f"disconnected: {e}", "code": 421}
        except smtplib.SMTPConnectError as e:
            return {"success": False, "error": f"connect_error: {e}", "code": 0}
        except Exception as e:
            return {"success": False, "error": str(e)[:300], "code": 0}

    # ─── Logging ─────────────────────────────────────

    @classmethod
    async def _log(cls, record_id: str, success: bool, detail: str, client_id: str = "", project_id: str = ""):
        r = await cls.get_redis()
        entry = json.dumps({
            "record_id": record_id,
            "success": success,
            "detail": detail[:300],
            "client_id": client_id,
            "project_id": project_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        await r.lpush(SEND_LOG_KEY, entry)
        await r.ltrim(SEND_LOG_KEY, 0, MAX_LOG_ENTRIES - 1)
        if success:
            await r.hincrby(SEND_STATS_KEY, "total_sent", 1)
        else:
            await r.hincrby(SEND_STATS_KEY, "total_failed", 1)

    # ─── Stale Job Recycler ──────────────────────────

    @classmethod
    async def _recycle_stale_jobs(cls) -> int:
        """
        Reset orphaned queued/sending jobs so their drafts become eligible for re-queuing.

        - queued > 2h:   orphaned (no worker picked it up). Set to 'failed'.
          Ghost jobs left by the old core-api duplicate worker fall here.
        - sending > 30m: container crashed mid-send. Set to 'retry'.
          An SMTP send never legitimately takes 30 minutes.
        """
        now = datetime.now(timezone.utc)
        recycled = 0
        try:
            async with AsyncSessionFactory() as db:
                # Stale queued jobs (> 2h) — no worker will ever process them
                r1 = await db.execute(
                    select(EmailSendJob).where(
                        EmailSendJob.status == "queued",
                        EmailSendJob.created_at <= now - timedelta(hours=2),
                    )
                )
                for job in r1.scalars().all():
                    job.status = "failed"
                    job.error_message = "Recycled: queued >2h with no worker (orphaned job)"
                    recycled += 1

                # Stale sending jobs (> 30min) — container crashed mid-send
                r2 = await db.execute(
                    select(EmailSendJob).where(
                        EmailSendJob.status == "sending",
                        EmailSendJob.created_at <= now - timedelta(minutes=30),
                    )
                )
                for job in r2.scalars().all():
                    job.status = "retry"
                    job.error_message = "Recycled: stuck in sending >30min (container crash?)"
                    recycled += 1

                if recycled > 0:
                    await db.commit()
        except Exception as e:
            logger.error(f"Stale job recycler error: {e}")

        if recycled > 0:
            logger.info(f"♻️  Recycled {recycled} stale job(s) — drafts freed for re-queuing")
        return recycled

    @staticmethod
    async def _check_recipient_guardrails(
        db: AsyncSession,
        client_id,
        project_id,
        recipient_email: str,
        email_type: str,
        lead_data: dict,
        record: dict,
        policy: dict,
        engagement_signal: Optional[str] = None,
    ) -> Optional[str]:
        """Enforce recipient consent, per-recipient frequency cooldown, and follow-up caps."""
        guardrails = (policy or {}).get("deliverability_guardrails", {})
        rate_limits = (policy or {}).get("rate_limits", {})
        clean_email = recipient_email.strip().lower()
        is_special_signal = engagement_signal in ("negative_closure", "reengaged_click", "reengaged_reply")

        if guardrails.get("require_recipient_consent"):
            consent_vals = [
                lead_data.get("consent"),
                lead_data.get("opt_in"),
                lead_data.get("marketing_consent"),
                lead_data.get("email_permission"),
            ]
            if any(v is False for v in consent_vals) or not any(
                v in (True, 1, "true", "yes", "opted_in", "1") for v in consent_vals if v is not None
            ):
                return "Recipient lacks opt-in consent"

        if email_type == "follow_up" and guardrails.get("stop_on_reply", True) and not is_special_signal:
            replied = (
                lead_data.get("replied")
                or (record or {}).get("replied")
                or lead_data.get("reply_received")
                or str(lead_data.get("status") or "").lower() == "replied"
            )
            if not replied:
                from app.models.local_lead import LocalLead
                replied_lead = (await db.execute(
                    select(LocalLead.id).where(
                        LocalLead.client_id == client_id,
                        LocalLead.email == clean_email,
                        LocalLead.replied == True,
                    ).limit(1)
                )).scalar_one_or_none()
                replied = replied_lead is not None
            if replied:
                return "Recipient already replied — stopping follow-ups"

        min_days = int(rate_limits.get("min_days_between_recipient_emails", 0) or 0)
        max_per_week = int(rate_limits.get("max_emails_per_recipient_per_week", 0) or 0)
        max_follow_ups = int(guardrails.get("max_follow_ups", 0) or 0)

        if (min_days > 0 and not is_special_signal) or max_per_week > 0:
            now = datetime.now(timezone.utc)
            if min_days > 0 and not is_special_signal:
                cutoff = now - timedelta(days=min_days)
                recent_q = await db.execute(
                    select(func.count(EmailSendJob.id)).where(
                        EmailSendJob.client_id == client_id,
                        EmailSendJob.recipient_email == clean_email,
                        EmailSendJob.status == "sent",
                        EmailSendJob.created_at >= cutoff,
                    )
                )
                if (recent_q.scalar() or 0) > 0:
                    return f"Recipient cooldown active ({min_days}d)"

            if max_per_week > 0:
                week_cutoff = now - timedelta(days=7)
                week_q = await db.execute(
                    select(func.count(EmailSendJob.id)).where(
                        EmailSendJob.client_id == client_id,
                        EmailSendJob.recipient_email == clean_email,
                        EmailSendJob.status == "sent",
                        EmailSendJob.created_at >= week_cutoff,
                    )
                )
                week_cnt = week_q.scalar() or 0
                if week_cnt >= max_per_week:
                    return f"Recipient weekly frequency cap reached ({week_cnt}/{max_per_week})"

        if email_type == "follow_up" and max_follow_ups > 0 and not is_special_signal:
            fu_q = await db.execute(
                select(func.count(EmailSendJob.id)).where(
                    EmailSendJob.client_id == client_id,
                    EmailSendJob.project_id == project_id,
                    EmailSendJob.recipient_email == clean_email,
                    EmailSendJob.status == "sent",
                )
            )
            sent_cnt = fu_q.scalar() or 0
            if sent_cnt >= max_follow_ups:
                return f"Follow-up cap reached ({sent_cnt}/{max_follow_ups})"

        return None

    # ─── Scanner: Find approved drafts ───────────────

    @classmethod
    async def scan_for_sendable(cls) -> int:
        """Find approved drafts without pending send jobs and create send jobs."""
        enqueued = 0
        drafts_to_process = []

        try:
            # 1. Query candidates and exit DB session immediately to avoid transaction holding locks
            async with AsyncSessionFactory() as db:
                subq = (
                    select(EmailSendJob.email_draft_id)
                    .where(EmailSendJob.status.in_(["queued", "sending", "retry"]))
                    .subquery()
                )
                result = await db.execute(
                    select(EmailDraft)
                    .where(
                        EmailDraft.status == "approved",
                        ~EmailDraft.id.in_(select(subq.c.email_draft_id)),
                    )
                    .limit(50)
                )
                for d in result.scalars().all():
                    dtid = None
                    if d.ai_metadata and isinstance(d.ai_metadata, dict):
                        dtid = d.ai_metadata.get("tracking_id")
                    if not dtid and d.context_snapshot and isinstance(d.context_snapshot, dict):
                        dtid = d.context_snapshot.get("tracking_id")
                    eng_sig = None
                    if d.ai_metadata and isinstance(d.ai_metadata, dict):
                        eng_sig = d.ai_metadata.get("engagement_signal")
                    if not eng_sig and d.context_snapshot and isinstance(d.context_snapshot, dict):
                        eng_sig = d.context_snapshot.get("engagement_signal")
                    drafts_to_process.append({
                        "id": d.id,
                        "client_id": d.client_id,
                        "project_id": d.project_id,
                        "record_id": d.record_id,
                        "sender_id": getattr(d, "sender_id", None),
                        "email_type": getattr(d, "email_type", "cold_outreach"),
                        "tracking_id": dtid,
                        "engagement_signal": eng_sig,
                        "context_snapshot": d.context_snapshot if isinstance(d.context_snapshot, dict) else {},
                    })

            logger.info(f"📊 Scanner: found {len(drafts_to_process)} approved draft(s) to evaluate")
            if not drafts_to_process:
                return 0

            # 2. Iterate and fetch data outside of open DB transaction
            for draft_info in drafts_to_process:
                try:
                    policy = await cls._get_policy(str(draft_info["client_id"]))
                    use_rcpt_tz = (policy.get("deliverability_guardrails") or {}).get("use_recipient_timezone", True)
                    if not use_rcpt_tz and not cls._is_within_sending_window(policy):
                        logger.info(
                            f"⏰ Draft {str(draft_info['id'])[:8]}: skipped — outside sending window"
                        )
                        continue

                    # Gap 11: Send-time optimization — defer to preferred hour/day
                    sto = policy.get("send_time_optimization", {})
                    if not use_rcpt_tz and sto.get("enabled") and not cls._is_within_preferred_time(sto):
                        logger.info(
                            f"⏰ Draft {str(draft_info['id'])[:8]}: deferred — "
                            f"outside preferred send time (STO enabled)"
                        )
                        continue

                    # Select rotated sender via EmailRotationService + run deliverability guardrails
                    async with AsyncSessionFactory() as db:
                        from app.services.email_rotation_service import EmailRotationService
                        sender = await EmailRotationService.select_sender_for_email(
                            db=db,
                            project_id=draft_info["project_id"],
                            client_id=draft_info["client_id"],
                            record_id=draft_info["record_id"],
                            policy=policy,
                            draft_sender_id=draft_info.get("sender_id"),
                            enforce_limits=True,
                        )
                        if not sender:
                            logger.warning(
                                f"⚠️  Draft {str(draft_info['id'])[:8]}: skipped — "
                                f"no active, verified, limit-available sender for campaign {str(draft_info['project_id'])[:8]}"
                            )
                            continue

                        # Gaps 3-8: Deliverability guardrails check
                        # (handles cooldown auto-resume, DNS, blacklist, bounce rate auto-pause)
                        guardrail_skip = await cls._check_sender_guardrails(sender, policy, db)
                        if guardrail_skip:
                            # Commit any sender state changes (e.g. paused_until, is_active)
                            await db.commit()
                            logger.info(
                                f"🛡️  Draft {str(draft_info['id'])[:8]}: skipped — {guardrail_skip}"
                            )
                            continue
                        await db.commit()  # Commit auto-resume changes if any
                        sender_id = sender.id

                    # Resolve lead record: local DB / standalone draft snapshot first, else GTMR Core API
                    record = None
                    snap = draft_info.get("context_snapshot") or {}
                    async with AsyncSessionFactory() as lead_db:
                        from app.models.local_lead import LocalLead
                        local_lead = (await lead_db.execute(
                            select(LocalLead).where(
                                LocalLead.id == draft_info["record_id"],
                                LocalLead.client_id == draft_info["client_id"],
                            ).limit(1)
                        )).scalar_one_or_none()
                        if local_lead:
                            record = {
                                "recipient_name": local_lead.name,
                                "replied": local_lead.replied,
                                "data": {
                                    "email": local_lead.email,
                                    "name": local_lead.name,
                                    "company_name": local_lead.company_name,
                                    "country": local_lead.country,
                                    "timezone": local_lead.timezone,
                                    "replied": local_lead.replied,
                                    "consent": local_lead.consent,
                                    **(local_lead.custom_fields or {}),
                                },
                            }
                    if not record and snap.get("recipient_email"):
                        record = {
                            "recipient_name": snap.get("recipient_name", ""),
                            "data": {
                                "email": snap.get("recipient_email"),
                                "name": snap.get("recipient_name", ""),
                                "company_name": snap.get("company_name", ""),
                                "country": snap.get("country", ""),
                                "timezone": snap.get("timezone", ""),
                            },
                        }
                    if not record:
                        token = await gtmr_client.get_service_token(str(draft_info["client_id"]))
                        if not token:
                            continue

                        record = await gtmr_client.get_record(
                            str(draft_info["project_id"]), str(draft_info["record_id"]), token
                        )
                        if not record:
                            continue

                    lead_data = record.get("data", {})
                    if isinstance(lead_data, str):
                        import json as _json
                        try:
                            lead_data = _json.loads(lead_data)
                        except Exception:
                            lead_data = {}

                    recipient_email = (
                        lead_data.get("email") or lead_data.get("contact_email") or
                        lead_data.get("work_email") or lead_data.get("Email") or
                        lead_data.get("email_address") or ""
                    ).strip()

                    # Fallback: check _contacts.people then _contacts.general_contacts
                    if not recipient_email or "@" not in recipient_email:
                        contacts = lead_data.get("_contacts", {})
                        if isinstance(contacts, str):
                            import json as _json
                            try:
                                contacts = _json.loads(contacts)
                            except Exception:
                                contacts = {}
                        for person in contacts.get("people", []):
                            if person.get("email") and "@" in str(person["email"]):
                                recipient_email = str(person["email"]).strip()
                                break
                        if not recipient_email or "@" not in recipient_email:
                            for gc in contacts.get("general_contacts", []):
                                if gc.get("type") == "email" and gc.get("value") and "@" in str(gc["value"]):
                                    val = str(gc["value"]).strip()
                                    # Skip placeholder/example emails
                                    if "example.com" not in val and "nformation@" not in val:
                                        recipient_email = val
                                        break

                    if not recipient_email or "@" not in recipient_email:
                        logger.warning(
                            f"⚠️  Draft {str(draft_info['id'])[:8]}: skipped — no valid recipient email in lead record"
                        )
                        continue

                    if use_rcpt_tz:
                        sw_cfg = policy.get("sending_windows") or policy.get("sending_window") or {}
                        rcpt_tz = cls._resolve_recipient_timezone(
                            lead_data,
                            fallback_tz=sw_cfg.get("timezone") or sto.get("default_timezone", "Asia/Kolkata"),
                        )
                        if not cls._is_within_sending_window(policy, tz_override=rcpt_tz):
                            logger.info(
                                f"⏰ Draft {str(draft_info['id'])[:8]}: skipped — outside recipient sending window ({rcpt_tz})"
                            )
                            continue
                        if sto.get("enabled") and not cls._is_within_preferred_time(sto, tz_override=rcpt_tz):
                            logger.info(
                                f"⏰ Draft {str(draft_info['id'])[:8]}: deferred — outside recipient STO ({rcpt_tz})"
                            )
                            continue

                    # Phase 4: Pre-send recipient verification (syntax, disposable, noreply, cached MX)
                    from app.services.email_verification_service import EmailVerificationService
                    try:
                        r_cache = await cls.get_redis()
                    except Exception:
                        r_cache = None
                    verify_res = await EmailVerificationService.verify_email(
                        recipient_email, policy=policy, redis_client=r_cache
                    )
                    if not verify_res["valid"]:
                        logger.warning(
                            f"🚫 Draft {str(draft_info['id'])[:8]}: skipped — recipient {recipient_email} failed verification ({verify_res['reason']})"
                        )
                        if verify_res["reason"] in ("no_mx_record", "disposable_domain", "invalid_syntax"):
                            async with AsyncSessionFactory() as sup_db:
                                existing_sup = (await sup_db.execute(
                                    select(EmailSuppression).where(
                                        EmailSuppression.email == recipient_email.lower(),
                                        EmailSuppression.client_id == draft_info["client_id"],
                                    ).limit(1)
                                )).scalar_one_or_none()
                                if not existing_sup:
                                    sup_db.add(EmailSuppression(
                                        client_id=draft_info["client_id"],
                                        email=recipient_email.lower(),
                                        reason=verify_res["reason"],
                                        source="pre_send_verify",
                                        notes=f"Pre-send verification blocked: {verify_res['reason']}",
                                    ))
                                    await sup_db.commit()
                        continue

                    # Dedicated transaction block for suppression check & send job enqueue
                    async with AsyncSessionFactory() as db:
                        suppressed = await db.execute(
                            select(EmailSuppression).where(
                                EmailSuppression.email == recipient_email.lower(),
                                EmailSuppression.client_id == draft_info["client_id"],
                            ).limit(1)
                        )
                        if suppressed.scalar_one_or_none():
                            logger.info(
                                f"🚫 Draft {str(draft_info['id'])[:8]}: skipped — recipient {recipient_email} is suppressed"
                            )
                            continue

                        rcpt_skip = await cls._check_recipient_guardrails(
                            db=db,
                            client_id=draft_info["client_id"],
                            project_id=draft_info["project_id"],
                            recipient_email=recipient_email,
                            email_type=draft_info.get("email_type", "cold_outreach"),
                            lead_data=lead_data,
                            record=record,
                            policy=policy,
                            engagement_signal=draft_info.get("engagement_signal"),
                        )
                        if rcpt_skip:
                            logger.info(
                                f"🛡️  Draft {str(draft_info['id'])[:8]}: skipped — {rcpt_skip} ({recipient_email})"
                            )
                            continue

                        job_kwargs = {
                            "client_id": draft_info["client_id"],
                            "project_id": draft_info["project_id"],
                            "email_draft_id": draft_info["id"],
                            "sender_id": sender_id,
                            "record_id": draft_info["record_id"],
                            "recipient_email": recipient_email.lower(),
                            "recipient_name": record.get("recipient_name") or lead_data.get("name") or "",
                            "status": "queued",
                        }
                        if draft_info.get("tracking_id"):
                            try:
                                import uuid as _uuid
                                job_kwargs["tracking_id"] = _uuid.UUID(str(draft_info["tracking_id"]))
                            except Exception:
                                pass

                        job = EmailSendJob(**job_kwargs)
                        db.add(job)
                        await db.commit()
                        enqueued += 1

                except Exception as e:
                    logger.error(f"Scanner error for draft {str(draft_info['id'])[:8]}: {e}")
                    continue

        except Exception as e:
            logger.error(f"Send scanner error: {e}")

        r = await cls.get_redis()
        await r.hset(SEND_STATS_KEY, "last_scan", datetime.now(timezone.utc).isoformat())
        logger.info(f"📬 Scanner done: {enqueued} job(s) enqueued")
        return enqueued

    # ─── Reconciliation: Sync sent status back to main API ─────

    @classmethod
    async def reconcile_sent_status(cls) -> int:
        """
        Safety net: find all sent jobs in email_db and sync their status
        back to gtmr_db via HTTP callback. Catches sends where the
        inline callback was missed (container restarts, pre-callback sends).
        Uses a Redis set to track which drafts have already been synced,
        so each draft is only called back once.
        """
        SYNCED_KEY = "gtmr:email_sent_synced"
        RETRY_KEY = "gtmr:email_sent_retry_count"
        synced = 0

        try:
            r = await cls.get_redis()
            async with AsyncSessionFactory() as db:
                # Find all sent jobs
                result = await db.execute(
                    select(EmailSendJob, EmailDraft)
                    .join(EmailDraft, EmailSendJob.email_draft_id == EmailDraft.id)
                    .where(EmailSendJob.status == "sent")
                )
                rows = result.all()

                now_ts = datetime.now(timezone.utc).timestamp()

                for job, draft in rows:
                    draft_key = str(draft.id)
                    # Skip standalone drafts or already synced drafts
                    if await r.sismember(SYNCED_KEY, draft_key):
                        continue
                    if isinstance(draft.context_snapshot, dict) and draft.context_snapshot.get("standalone"):
                        await r.sadd(SYNCED_KEY, draft_key)
                        continue

                    # Exponential backoff check
                    retry_count = int(await r.hget(RETRY_KEY, draft_key) or 0)
                    last_retry = float(await r.hget(RETRY_KEY, f"{draft_key}_ts") or 0)
                    backoff_delay = min(60 * (2 ** retry_count), 86400) # Max 24 hours
                    if now_ts - last_retry < backoff_delay and retry_count > 0:
                        continue # Skip until backoff expires

                    try:
                        token = await gtmr_client.get_service_token(str(job.client_id))
                        if not token:
                            continue

                        async with httpx.AsyncClient(timeout=10.0) as http:
                            resp = await http.patch(
                                f"{settings.GTMR_API_URL}/projects/{draft.project_id}"
                                f"/records/{job.record_id}"
                                f"/emails/{draft.id}/status",
                                json={"status": "sent"},
                                headers={"Authorization": f"Bearer {token}",
                                         "Content-Type": "application/json"},
                            )
                            if resp.status_code == 200:
                                await r.sadd(SYNCED_KEY, draft_key)
                                synced += 1
                                logger.info(f"Reconciled: draft {draft_key[:8]} → sent in main API")
                                await r.hdel(RETRY_KEY, draft_key, f"{draft_key}_ts")
                            elif resp.status_code == 400:
                                # Already sent or invalid transition — mark as synced
                                await r.sadd(SYNCED_KEY, draft_key)
                                await r.hdel(RETRY_KEY, draft_key, f"{draft_key}_ts")
                            else:
                                logger.warning(f"Reconcile callback {resp.status_code} for {draft_key[:8]}")
                                await r.hset(RETRY_KEY, draft_key, retry_count + 1)
                                await r.hset(RETRY_KEY, f"{draft_key}_ts", now_ts)
                    except Exception as e:
                        logger.warning(f"Reconcile failed for {draft_key[:8]}: {e}")
                        await r.hset(RETRY_KEY, draft_key, retry_count + 1)
                        await r.hset(RETRY_KEY, f"{draft_key}_ts", now_ts)
                        continue

        except Exception as e:
            logger.error(f"Reconciliation error: {e}")

        # ── Also reconcile bounced jobs ──────────────────────────────────
        BOUNCE_SYNCED_KEY = "gtmr:email_bounce_synced"
        bounced_synced = 0
        try:
            r = await cls.get_redis()
            async with AsyncSessionFactory() as db:
                result = await db.execute(
                    select(EmailSendJob, EmailDraft)
                    .join(EmailDraft, EmailSendJob.email_draft_id == EmailDraft.id)
                    .where(EmailSendJob.status == "bounced")
                )
                rows = result.all()

                for job, draft in rows:
                    draft_key = str(draft.id)
                    if await r.sismember(BOUNCE_SYNCED_KEY, draft_key):
                        continue
                    try:
                        token = await gtmr_client.get_service_token(str(job.client_id))
                        if not token:
                            continue
                        async with httpx.AsyncClient(timeout=10.0) as http:
                            resp = await http.patch(
                                f"{settings.GTMR_API_URL}/projects/{draft.project_id}"
                                f"/records/{job.record_id}"
                                f"/emails/{draft.id}/status",
                                json={"status": "bounced"},
                                headers={"Authorization": f"Bearer {token}",
                                         "Content-Type": "application/json"},
                            )
                            if resp.status_code in (200, 400):
                                await r.sadd(BOUNCE_SYNCED_KEY, draft_key)
                                bounced_synced += 1
                                logger.info(f"Reconciled bounce: draft {draft_key[:8]} → bounced in main API")
                            else:
                                logger.warning(f"Bounce reconcile {resp.status_code} for {draft_key[:8]}")
                    except Exception as e:
                        logger.warning(f"Bounce reconcile failed for {draft_key[:8]}: {e}")
                        continue
        except Exception as e:
            logger.error(f"Bounce reconciliation error: {e}")

        total_synced = synced + bounced_synced
        if total_synced > 0:
            logger.info(f"Reconciled {synced} sent + {bounced_synced} bounced statuses to main API")
        return total_synced

    # ─── Worker: Process one send job ────────────────

    @classmethod
    async def process_one(cls) -> bool:
        """Process the oldest queued send job. Returns True if a job was processed."""
        async with AsyncSessionFactory() as db:
            # Pop oldest queued job
            result = await db.execute(
                select(EmailSendJob)
                .where(EmailSendJob.status.in_(["queued", "retry"]))
                .order_by(EmailSendJob.created_at.asc())
                .limit(1)
            )
            job = result.scalar_one_or_none()
            if not job:
                return False

            # ── Distributed lock (prevents duplicate sends during blue-green deploys) ──
            # Redis SET NX is atomic: only one container wins. Others skip and retry next cycle.
            lock_key = f"gtmr:email_job_lock:{job.id}"
            redis_client = None
            lock_acquired = False
            try:
                redis_client = await cls.get_redis()
                lock_acquired = await redis_client.set(lock_key, "1", nx=True, ex=120)
                if not lock_acquired:
                    logger.debug(f"Job {str(job.id)[:8]} already locked by another worker — skipping")
                    return False
            except Exception as redis_err:
                # Redis unavailable — proceed without lock (degraded mode, log warning)
                logger.warning(f"Redis lock unavailable ({redis_err}) — processing without distributed lock")

            job.status = "sending"
            await db.flush()

            record_id_short = str(job.record_id)[:8]
            logger.info(f"Processing send job: {str(job.id)[:8]} → {job.recipient_email}")

            # Wrap all processing in try/finally to guarantee lock release
            try:

                # Load draft
                draft_result = await db.execute(
                    select(EmailDraft).where(EmailDraft.id == job.email_draft_id)
                )
                draft = draft_result.scalar_one_or_none()
                if not draft:
                    job.status = "failed"
                    job.error_message = "Draft not found"
                    await db.commit()
                    await cls._log(record_id_short, False, "Draft not found", client_id=str(job.client_id))
                    return True

                # Safeguard against status transition changes while enqueued
                if draft.status != "approved":
                    job.status = "failed"
                    job.error_message = f"Draft is not approved (current status: {draft.status})"
                    await db.commit()
                    logger.warning(f"Aborted sending job {str(job.id)[:8]}: draft is in '{draft.status}' status")
                    return True

                # Final content validation check
                from app.services.email_service import EmailService
                is_valid, err_reason = EmailService.validate_email_content(draft.subject, draft.body)
                if not is_valid:
                    job.status = "failed"
                    job.error_message = f"Content validation failed: {err_reason}"
                    draft.status = "rejected"
                    await db.commit()
                    logger.warning(f"Aborted sending job {str(job.id)[:8]}: {err_reason}")
                    return True

                # Load sender
                sender_result = await db.execute(
                    select(SenderIdentity).where(SenderIdentity.id == job.sender_id)
                )
                sender = sender_result.scalar_one_or_none()
                if not sender or not sender.is_active:
                    job.status = "failed"
                    job.error_message = "Sender not found or inactive"
                    await db.commit()
                    await cls._log(record_id_short, False, "Sender inactive", client_id=str(job.client_id), project_id=str(draft.project_id))
                    return True

                # Get policy for tracking config and rate limiting
                policy = await cls._get_policy(str(job.client_id))

                # Rate limit check with dynamic rotation failover
                skip_reason = await cls._check_rate_limits(db, sender, policy)
                if skip_reason:
                    # Attempt failover rotation to another eligible sender in this campaign pool
                    from app.services.email_rotation_service import EmailRotationService
                    alt_sender = await EmailRotationService.select_sender_for_email(
                        db=db,
                        project_id=draft.project_id,
                        client_id=job.client_id,
                        record_id=job.record_id,
                        policy=policy,
                        enforce_limits=True,
                    )
                    if alt_sender and alt_sender.id != sender.id:
                        logger.info(
                            f"🔀 Sender {sender.email} reached limit ({skip_reason}) — "
                            f"re-routing job {str(job.id)[:8]} to available sender {alt_sender.email}"
                        )
                        job.sender_id = alt_sender.id
                        sender = alt_sender
                        skip_reason = await cls._check_rate_limits(db, sender, policy)

                if skip_reason:
                    job.status = "queued"  # Put back
                    await db.commit()
                    logger.info(f"Rate limited across available senders: {skip_reason}")
                    return False

                # Gap 10: Content rules check (before HTML wrapping — runs on raw body)
                content_violation = cls._check_content_rules(draft, policy)
                if content_violation:
                    job.status = "failed"
                    job.error_message = content_violation
                    draft.status = "rejected"
                    await db.commit()
                    logger.warning(
                        f"❌ Content policy violation for job {str(job.id)[:8]}: {content_violation}"
                    )
                    await cls._log(
                        record_id_short, False, content_violation,
                        client_id=str(job.client_id), project_id=str(draft.project_id)
                    )
                    return True

                # Store original body before tracking injection
                original_body = draft.body

                # Phase 5: Plain-text cold outreach mode
                content_rules = policy.get("content_rules", {})
                plain_text_only = bool(content_rules.get("plain_text_only", False))

                # Prepare HTML body (skipped when plain_text_only is enabled)
                html_body = "" if plain_text_only else cls._wrap_in_html(draft.body)

                # Analytics tracking injection
                # Gap 9: Resolve tracking flags — UI keys take priority, legacy keys are aliases
                tracking_config = policy.get("tracking", {})
                inject_pixel = False if plain_text_only else tracking_config.get(
                    "open_tracking",
                    tracking_config.get("inject_pixel", True)
                )
                rewrite_links = False if plain_text_only else tracking_config.get(
                    "click_tracking",
                    tracking_config.get("rewrite_links", True)
                )

                is_standalone = bool(isinstance(draft.context_snapshot, dict) and draft.context_snapshot.get("standalone"))
                # Phase 5: Tracking domain alignment check
                if inject_pixel or rewrite_links:
                    s_dom = getattr(sender, "domain", None) or (
                        sender.email.split("@")[1] if sender.email and "@" in sender.email else ""
                    )
                    cfg_tracking_base = (
                        getattr(sender, "tracking_domain", None)
                        or tracking_config.get("tracking_domain")
                        or (settings.BASE_URL.rstrip("/") if is_standalone else settings.GTMR_API_URL.rstrip("/"))
                    )
                    if s_dom and not cls._is_tracking_domain_aligned(s_dom, cfg_tracking_base):
                        logger.warning(
                            f"⚠️  Tracking domain '{cfg_tracking_base}' is not aligned with sender domain '{s_dom}'"
                        )
                        if tracking_config.get("require_aligned_tracking_domain", False):
                            logger.info(
                                f"Disabling pixel/link tracking for job {str(job.id)[:8]} due to unaligned tracking domain"
                            )
                            inject_pixel = False
                            rewrite_links = False

                tracking_pixel_id = None   # captured for callback
                tracking_pixel_base_url = None  # base URL used for pixel
                if inject_pixel or rewrite_links:
                    tracking_result = None
                    if not is_standalone:
                        try:
                            token = await gtmr_client.get_service_token(str(job.client_id))
                            tracking_result = await analytics_client.prepare_email(
                                html_body=html_body,
                                token=token or "",
                                record_id=str(job.record_id),
                                project_id=str(draft.project_id),
                                email_send_job_id=str(job.id),
                                tracking_id=str(getattr(job, "tracking_id", None) or job.id),
                                subject=draft.subject,
                            )
                        except Exception as e:
                            logger.warning(f"Analytics injection failed (non-fatal): {e}")

                    if tracking_result and tracking_result.get("modified_html"):
                        html_body = tracking_result["modified_html"]
                        tracking_pixel_id = tracking_result.get("pixel_id")
                        tracking_pixel_base_url = tracking_result.get("pixel_base_url")
                        logger.info(
                            f"Analytics injected: pixel={tracking_pixel_id or '?'}, "
                            f"links={tracking_result.get('links_rewritten', 0)}"
                        )
                    else:
                        # Direct fallback link rewriting & pixel injection
                        try:
                            import hashlib
                            import urllib.parse

                            tracking_id = str(job.tracking_id) if hasattr(job, "tracking_id") and job.tracking_id else str(job.id)
                            if is_standalone:
                                tracking_base = (
                                    getattr(sender, "tracking_domain", None)
                                    or tracking_config.get("tracking_domain")
                                    or settings.BASE_URL
                                ).rstrip("/")
                                track_prefix = f"{tracking_base}/api/v1/email-service/t"
                                tracking_pixel_base_url = f"{tracking_base}/api/v1/email-service"
                            else:
                                tracking_base = (
                                    getattr(sender, "tracking_domain", None)
                                    or tracking_config.get("tracking_domain")
                                    or settings.GTMR_API_URL.rstrip("/")
                                )
                                base_no_api = tracking_base.replace("/api/v1", "").rstrip("/")
                                track_prefix = f"{base_no_api}/api/v1/t"
                                tracking_pixel_base_url = f"{base_no_api}/api/v1"
                            tracking_pixel_id = tracking_id

                            # Register tracking identity map asynchronously with analytics service (skip standalone)
                            if not is_standalone:
                                try:
                                    asyncio.create_task(
                                        analytics_client.register_identity_map(
                                            tracking_id=tracking_id,
                                            project_id=str(job.project_id),
                                            client_id=str(job.client_id)
                                        )
                                    )
                                except Exception as reg_err:
                                    logger.warning(f"Could not dispatch register_identity_map: {reg_err}")

                            if rewrite_links:
                                rewritten_count = 0

                                def _rewrite_link(match):
                                    nonlocal rewritten_count
                                    original_url = match.group(1)
                                    if not original_url:
                                        return match.group(0)

                                    clean_original = EmailSenderService._sanitize_url(original_url)

                                    if (
                                        not clean_original
                                        or clean_original.startswith(("mailto:", "tel:", "#"))
                                        or "/t/o/" in clean_original
                                        or "/t/u/" in clean_original
                                    ):
                                        return match.group(0)

                                    # If already tracked with current tracking_id, preserve it (clean)
                                    if f"/t/c/{tracking_id}/" in clean_original:
                                        return f'href="{clean_original}"'

                                    target_url = clean_original
                                    # Self-healing: if link is already a /t/c/ URL (e.g. from legacy draft pre-baking),
                                    # extract the underlying destination and re-wrap it with current tracking_id
                                    if "/t/c/" in clean_original:
                                        try:
                                            parsed = urllib.parse.urlparse(clean_original)
                                            qs = urllib.parse.parse_qs(parsed.query)
                                            if "url" in qs and qs["url"]:
                                                target_url = EmailSenderService._sanitize_url(qs["url"][0])
                                            else:
                                                return match.group(0)
                                        except Exception:
                                            return match.group(0)

                                    if f"{track_prefix}/" in target_url:
                                        return match.group(0)

                                    link_hash = hashlib.md5(target_url.encode()).hexdigest()[:8]
                                    encoded_url = urllib.parse.quote(target_url, safe="")
                                    tracked_url = f"{track_prefix}/c/{tracking_id}/{link_hash}?url={encoded_url}"
                                    rewritten_count += 1
                                    return f'href="{tracked_url}"'

                                html_body = re.sub(r'href=["\']([^"\']*)["\']', _rewrite_link, html_body)
                                logger.info(f"Fallback link tracking: rewrote {rewritten_count} links for job {job.id}")

                            if inject_pixel:
                                # Remove any legacy, duplicate, or malformed tracking pixels first
                                html_body = re.sub(
                                    r'<img[^>]+src=["\'][^"\']*(?:/t/o/|/t/px/)[^"\']*["\'][^>]*\/?>',
                                    '',
                                    html_body,
                                    flags=re.IGNORECASE
                                )
                                pixel_tag = (
                                    f'<img src="{track_prefix}/o/{tracking_id}.png" '
                                    f'width="1" height="1" style="display:none;" alt="" />'
                                )
                                if "</body>" in html_body:
                                    html_body = html_body.replace("</body>", f"{pixel_tag}</body>")
                                else:
                                    html_body += pixel_tag
                                logger.info(f"Fallback pixel tracking injected for job {job.id}")

                            # Pre-flight wire sanitization: ensure no stray markdown brackets or backslashes exist in attributes
                            html_body = re.sub(r'(href|src)=["\']\s*\[(.*?)\]\((https?://.*?)\)\s*["\']', r'\1="\3"', html_body)
                            html_body = re.sub(r'(href|src)=["\']\s*\\?\[(https?://.*?)\\?\]\s*["\']', r'\1="\2"', html_body)
                        except Exception as fb_err:
                            logger.warning(f"Fallback analytics injection failed (non-fatal): {fb_err}")

                # ── Attachment Resolution ──────────────────────────────────
                # If the draft was generated from a template, check if that
                # template has documents that should be attached.
                attachments = []
                if draft.template_id:
                    try:
                        from app.models.email_template import EmailTemplate
                        from app.models.email_document import EmailDocument
                        tpl_result = await db.execute(
                            select(EmailTemplate).where(EmailTemplate.id == draft.template_id)
                        )
                        email_template = tpl_result.scalar_one_or_none()
                        if email_template and email_template.document_config:
                            doc_cfg = email_template.document_config
                            always_ids = [str(i) for i in (doc_cfg.get("always_attach") or [])]
                            ai_pool_ids = [str(i) for i in (doc_cfg.get("ai_pool") or [])]
                            ai_enabled = doc_cfg.get("ai_select_enabled", False)
                            max_ai = doc_cfg.get("ai_max_attachments", 2)

                            # Collect all document IDs to load
                            all_ids = list({*always_ids, *(ai_pool_ids if ai_enabled else [])})
                            if all_ids:
                                import uuid as _uuid
                                docs_result = await db.execute(
                                    select(EmailDocument).where(
                                        EmailDocument.id.in_([_uuid.UUID(i) for i in all_ids]),
                                        EmailDocument.client_id == draft.client_id,
                                        EmailDocument.is_active == True,
                                    )
                                )
                                all_docs = docs_result.scalars().all()
                                docs_by_id = {str(d.id): d for d in all_docs}

                                # Always-attach documents first
                                selected_docs = [docs_by_id[i] for i in always_ids if i in docs_by_id]

                                # AI-selected documents from the ai_pool (if enabled)
                                if ai_enabled and ai_pool_ids:
                                    ai_candidates = [docs_by_id[i] for i in ai_pool_ids if i in docs_by_id]
                                    if ai_candidates:
                                        from app.services.document_selector import DocumentSelector
                                        recipient_ctx = draft.context_snapshot or {}
                                        ai_result = await DocumentSelector.select_documents(
                                            email_subject=draft.subject,
                                            email_body=draft.body,
                                            recipient_data=recipient_ctx,
                                            candidates=ai_candidates,
                                            max_attachments=max_ai,
                                        )
                                        ai_selected_ids = {s["id"] for s in ai_result.get("selected", [])}
                                        selected_docs += [d for d in ai_candidates if str(d.id) in ai_selected_ids]

                                # ── Size limits & deduplication ─────────────
                                MAX_SINGLE_ATTACHMENT_BYTES = 10 * 1024 * 1024   # 10 MB per file
                                MAX_TOTAL_ATTACHMENTS_BYTES = 25 * 1024 * 1024   # 25 MB total
                                seen_ids: set = set()
                                total_bytes = 0

                                for doc in selected_docs:
                                    doc_id_str = str(doc.id)

                                    # Skip duplicates (doc in both always_attach and ai_pool)
                                    if doc_id_str in seen_ids:
                                        logger.debug(f"Skipping duplicate attachment '{doc.original_filename}'")
                                        continue
                                    seen_ids.add(doc_id_str)

                                    # Skip oversized individual files
                                    if doc.file_size > MAX_SINGLE_ATTACHMENT_BYTES:
                                        logger.warning(
                                            f"Attachment '{doc.original_filename}' is {doc.file_size // (1024*1024)}MB "
                                            f"— exceeds 10MB per-file limit, skipping"
                                        )
                                        continue

                                    # Stop if total size cap reached
                                    if total_bytes + doc.file_size > MAX_TOTAL_ATTACHMENTS_BYTES:
                                        logger.warning(
                                            f"Total attachment size would exceed 25MB after '{doc.original_filename}' "
                                            f"— stopping attachment resolution here"
                                        )
                                        break

                                    try:
                                        file_bytes = await cls._fetch_document_bytes(doc)
                                        attachments.append({
                                            "filename": doc.original_filename,
                                            "data": file_bytes,
                                            "content_type": doc.content_type,
                                        })
                                        total_bytes += len(file_bytes)
                                        logger.info(
                                            f"📎 Attaching '{doc.original_filename}' "
                                            f"({len(file_bytes) // 1024}KB) to {job.recipient_email}"
                                        )
                                    except Exception as att_err:
                                        logger.warning(f"Could not fetch attachment '{doc.original_filename}': {att_err} — skipping")
                    except Exception as att_block_err:
                        logger.warning(f"Attachment resolution failed (non-fatal): {att_block_err} — sending without attachments")
                # ──────────────────────────────────────────────────────────

                # Phase 2: One-Click Unsubscribe footer + headers when enabled in policy
                plain_to_send = original_body
                unsub_url = None
                if tracking_config.get("unsubscribe_link", False):
                    eff_tid = str(getattr(job, "tracking_id", None) or job.id)
                    unsub_url = cls._build_unsubscribe_url(sender, tracking_config, eff_tid)
                    html_body, plain_to_send = cls._inject_unsubscribe_footer(
                        html_body, plain_to_send, unsub_url
                    )

                # Authoritative Pre-flight wire sanitization: ensure 100% clean HTML before dispatch
                if not plain_text_only:
                    html_body = cls._clean_html_wire(html_body)

                # Thread follow-ups / re-engagements onto the original sent conversation (In-Reply-To + References + Re:)
                in_reply_to_hdr = None
                references_hdr = None
                if draft.email_type in ("follow_up", "re_engagement"):
                    try:
                        prior_drafts = (await db.execute(
                            select(EmailDraft)
                            .where(
                                EmailDraft.client_id == job.client_id,
                                EmailDraft.record_id == job.record_id,
                                EmailDraft.id != draft.id,
                                EmailDraft.status == "sent",
                            )
                            .order_by(EmailDraft.version.asc(), EmailDraft.created_at.asc())
                        )).scalars().all()
                        if prior_drafts:
                            prior_ids = [pd.id for pd in prior_drafts]
                            prior_jobs = (await db.execute(
                                select(EmailSendJob)
                                .where(
                                    EmailSendJob.email_draft_id.in_(prior_ids),
                                    EmailSendJob.status == "sent",
                                )
                                .order_by(EmailSendJob.sent_at.asc(), EmailSendJob.created_at.asc())
                            )).scalars().all()
                            msg_ids = []
                            for pj in prior_jobs:
                                mid = ((pj.smtp_response or {}).get("message_id") or "").strip()
                                if mid and "@" in mid and mid not in msg_ids:
                                    msg_ids.append(mid)
                            if msg_ids:
                                in_reply_to_hdr = msg_ids[-1]
                                references_hdr = " ".join(msg_ids)
                            orig_subj = (prior_drafts[0].subject or "").strip()
                            if orig_subj and not (draft.subject or "").strip().lower().startswith("re:"):
                                clean_orig = re.sub(r"^(?:re:\s*)+", "", orig_subj, flags=re.IGNORECASE).strip()
                                if clean_orig:
                                    draft.subject = f"Re: {clean_orig}"
                    except Exception as thr_err:
                        logger.debug(f"Thread header lookup note for draft {draft.id}: {thr_err}")

                # Send via SMTP (run in executor to avoid blocking)
                loop = asyncio.get_event_loop()
                if unsub_url or plain_text_only or in_reply_to_hdr:
                    import functools
                    smtp_fn = functools.partial(
                        cls._send_smtp,
                        sender,
                        job.recipient_email,
                        draft.subject,
                        html_body,
                        plain_to_send,
                        attachments if attachments else None,
                        unsubscribe_url=unsub_url,
                        plain_text_only=plain_text_only,
                        in_reply_to=in_reply_to_hdr,
                        references=references_hdr,
                    )
                    smtp_result = await loop.run_in_executor(None, smtp_fn)
                else:
                    smtp_result = await loop.run_in_executor(
                        None, cls._send_smtp, sender, job.recipient_email, draft.subject, html_body, plain_to_send,
                        attachments if attachments else None
                    )


                if smtp_result["success"]:
                    # Success
                    now = datetime.now(timezone.utc)
                    job.status = "sent"
                    job.sent_at = now
                    job.smtp_response = smtp_result

                    draft.status = "sent"
                    # EmailDraft.sent_at is TIMESTAMP WITHOUT TIME ZONE — use naive UTC
                    draft.sent_at = now.replace(tzinfo=None)
                    # Store tracked HTML (or plain text if plain_text_only) + preserve original
                    draft.body = plain_to_send if plain_text_only else html_body
                    if not draft.context_snapshot:
                        draft.context_snapshot = {}
                    draft.context_snapshot["original_body"] = original_body

                    # Enforce post-negative lifecycle after sending 1 closure or re-engagement follow-up
                    eng_sig = (
                        (draft.ai_metadata or {}).get("engagement_signal")
                        if isinstance(draft.ai_metadata, dict)
                        else None
                    ) or (
                        draft.context_snapshot.get("engagement_signal")
                        if isinstance(draft.context_snapshot, dict)
                        else None
                    )
                    if eng_sig in ("negative_closure", "reengaged_click", "reengaged_reply"):
                        from app.models.local_lead import LocalLead
                        rcpt_low = (job.recipient_email or "").strip().lower()
                        matched_leads = (await db.execute(
                            select(LocalLead).where(
                                LocalLead.client_id == job.client_id,
                                or_(LocalLead.id == job.record_id, LocalLead.email == rcpt_low),
                            )
                        )).scalars().all()
                        for ld in matched_leads:
                            cf = dict(ld.custom_fields or {})
                            nst = dict(cf.get("_neg_followup_state") or {})
                            if eng_sig == "negative_closure":
                                nst["stage"] = "stopped"
                                nst["closure_sent_at"] = now.isoformat()
                                nst["closure_job_id"] = str(job.id)
                            else:
                                nst["stage"] = "reengaged_sent"
                                nst["reengaged_sent_at"] = now.isoformat()
                                nst["reengaged_job_id"] = str(job.id)
                            cf["_neg_followup_state"] = nst
                            ld.custom_fields = cf
                            flag_modified(ld, "custom_fields")

                        if eng_sig == "negative_closure" and rcpt_low:
                            existing_sup = (await db.execute(
                                select(EmailSuppression.id).where(
                                    EmailSuppression.client_id == job.client_id,
                                    EmailSuppression.email == rcpt_low,
                                ).limit(1)
                            )).scalar_one_or_none()
                            if not existing_sup:
                                db.add(EmailSuppression(
                                    client_id=job.client_id,
                                    email=rcpt_low,
                                    reason="unsubscribe",
                                    source="negative_closure_sent",
                                    notes="Stopped after 1 post-negative closing follow-up",
                                ))

                    await db.commit()
                    await cls._log(record_id_short, True, f"Sent to {job.recipient_email}", client_id=str(job.client_id), project_id=str(draft.project_id))
                    logger.info(f"✅ Email sent: {str(job.id)[:8]} → {job.recipient_email}")

                    # Sync status back to external API only if not standalone
                    if not getattr(settings, "STANDALONE_MODE", True) and settings.GTMR_API_URL and not (isinstance(draft.context_snapshot, dict) and draft.context_snapshot.get("standalone")):
                        try:
                            token = await gtmr_client.get_service_token(str(job.client_id))
                            if token:
                                async with httpx.AsyncClient(timeout=10.0) as http:
                                    cb_resp = await http.patch(
                                        f"{settings.GTMR_API_URL}/projects/{draft.project_id}"
                                        f"/records/{job.record_id}"
                                        f"/emails/{draft.id}/status",
                                        json={"status": "sent", "tracking_pixel_id": tracking_pixel_id, "tracking_pixel_base_url": tracking_pixel_base_url},
                                        headers={"Authorization": f"Bearer {token}",
                                                 "Content-Type": "application/json"},
                                    )
                                    if cb_resp.status_code == 200:
                                        logger.info(f"✅ Status synced to main API: draft {str(draft.id)[:8]} → sent")
                                    else:
                                        logger.warning(f"Status sync returned {cb_resp.status_code}: {cb_resp.text[:200]}")
                        except Exception as cb_err:
                            logger.warning(f"Status callback failed (non-fatal): {cb_err}")

                else:
                    # Handle failure
                    error = smtp_result.get("error", "Unknown error")
                    code = smtp_result.get("code", 0)

                    if code == -1 or "decrypt_failed" in error:
                        # Decrypt failure → permanent error, disable sender to stop loop
                        job.status = "failed"
                        job.error_message = error[:500]
                        job.smtp_response = smtp_result

                        sender.is_active = False
                        logger.error(
                            f"🔐 Sender {sender.email} disabled: SMTP password decrypt failed. "
                            f"Re-enter credentials in Email Center → Setup → Senders."
                        )

                        await db.commit()
                        await cls._log(
                            record_id_short, False, f"Decrypt failed — sender disabled: {error[:100]}",
                            client_id=str(job.client_id), project_id=str(draft.project_id)
                        )

                    elif code in AUTH_FAIL_CODES:
                        # Auth failure → disable sender
                        job.status = "failed"
                        job.error_message = error[:500]
                        job.smtp_response = smtp_result

                        guardrails = policy.get("deliverability_guardrails", {})
                        if guardrails.get("pause_sender_on_auth_fail", True):
                            sender.is_active = False
                            logger.error(f"🔒 Sender {sender.email} disabled: auth failure")

                        await db.commit()
                        await cls._log(record_id_short, False, f"Auth failed: {error[:100]}", client_id=str(job.client_id), project_id=str(draft.project_id))

                    elif code in BOUNCE_CODES:
                        # Bounce → suppress recipient
                        job.status = "bounced"
                        job.error_message = error[:500]
                        job.smtp_response = smtp_result

                        draft.status = "bounced"

                        guardrails = policy.get("deliverability_guardrails", {})
                        if guardrails.get("auto_suppress_on_bounce", True):
                            sup = EmailSuppression(
                                client_id=job.client_id,
                                email=job.recipient_email.lower(),
                                reason="bounce",
                                source="send_worker",
                                notes=f"SMTP {code}: {error[:200]}",
                            )
                            db.add(sup)
                            logger.warning(f"📛 Bounce: {job.recipient_email} auto-suppressed")

                        await db.commit()
                        await cls._log(record_id_short, False, f"Bounced: {job.recipient_email}", client_id=str(job.client_id), project_id=str(draft.project_id))

                        # Sync bounce status back to external API only if not standalone
                        if not getattr(settings, "STANDALONE_MODE", True) and settings.GTMR_API_URL and not (isinstance(draft.context_snapshot, dict) and draft.context_snapshot.get("standalone")):
                            try:
                                token = await gtmr_client.get_service_token(str(job.client_id))
                                if token:
                                    async with httpx.AsyncClient(timeout=10.0) as http:
                                        cb_resp = await http.patch(
                                            f"{settings.GTMR_API_URL}/projects/{draft.project_id}"
                                            f"/records/{job.record_id}"
                                            f"/emails/{draft.id}/status",
                                            json={"status": "bounced"},
                                            headers={"Authorization": f"Bearer {token}",
                                                     "Content-Type": "application/json"},
                                        )
                                        if cb_resp.status_code == 200:
                                            logger.info(f"✅ Bounce synced to main API: draft {str(draft.id)[:8]}")
                                        else:
                                            logger.warning(f"Bounce sync returned {cb_resp.status_code}: {cb_resp.text[:200]}")
                            except Exception as cb_err:
                                logger.warning(f"Bounce callback failed (non-fatal): {cb_err}")

                    elif code in TRANSIENT_CODES:
                        # Transient error → retry
                        job.retry_count = (job.retry_count or 0) + 1
                        job.error_message = error[:500]

                        if job.retry_count >= settings.EMAIL_SEND_MAX_RETRIES:
                            job.status = "failed"
                            logger.warning(f"Max retries reached for {str(job.id)[:8]}")
                        else:
                            job.status = "retry"
                            logger.info(f"Retry {job.retry_count}/{settings.EMAIL_SEND_MAX_RETRIES}: {str(job.id)[:8]}")

                        await db.commit()
                        await cls._log(record_id_short, False, f"Retry {job.retry_count}: {error[:100]}", client_id=str(job.client_id), project_id=str(draft.project_id))

                    else:
                        # Unknown error → retry or fail
                        job.retry_count = (job.retry_count or 0) + 1
                        job.error_message = error[:500]
                        job.smtp_response = smtp_result

                        if job.retry_count >= settings.EMAIL_SEND_MAX_RETRIES:
                            job.status = "failed"
                        else:
                            job.status = "retry"

                        await db.commit()
                        await cls._log(record_id_short, False, f"Error: {error[:100]}", client_id=str(job.client_id), project_id=str(draft.project_id))

                # Gap 1: Policy-based random inter-send delay (replaces hardcoded sender delay)
                # Uses min_delay..max_delay from policy.rate_limits for a natural sending pattern
                import random as _random
                _rl = policy.get("rate_limits", {})
                _min_d = _rl.get("min_delay_between_emails_seconds", 0)
                _max_d = _rl.get("max_delay_between_emails_seconds", _min_d)
                if _max_d > _min_d > 0:
                    _delay = _random.uniform(_min_d, _max_d)
                elif _min_d > 0:
                    _delay = float(_min_d)
                else:
                    # Fallback to legacy sender config if policy has no delay set
                    _sending_cfg = (sender.stats or {}).get("sending_config", {})
                    _delay = float(_sending_cfg.get("min_delay_seconds", 5))
                if _delay > 0:
                    await asyncio.sleep(_delay)

                return True

            except Exception as e:
                logger.error(f"Send worker error for job {str(job.id)[:8]}: {e}")
                job.status = "retry" if (job.retry_count or 0) < settings.EMAIL_SEND_MAX_RETRIES else "failed"
                job.retry_count = (job.retry_count or 0) + 1
                job.error_message = str(e)[:500]
                await db.commit()
                await cls._log(record_id_short, False, f"Exception: {str(e)[:100]}", client_id=str(job.client_id))
                return True

            finally:
                # Always release the distributed lock, whether send succeeded or failed
                if redis_client and lock_acquired:
                    try:
                        await redis_client.delete(lock_key)
                    except Exception:
                        pass  # Lock will auto-expire after 120s

    # ─── Stats & Log ─────────────────────────────────

    @classmethod
    async def get_stats(cls, project_id: str = "", client_id: str = "") -> dict:
        r = await cls.get_redis()
        stats = await r.hgetall(SEND_STATS_KEY)

        filters = []
        for field, raw_val in ((EmailSendJob.client_id, client_id), (EmailSendJob.project_id, project_id)):
            if not raw_val:
                continue
            try:
                filters.append(field == uuid.UUID(raw_val))
            except ValueError:
                return {
                    "queue_size": 0,
                    "sending": 0,
                    "total_sent": 0,
                    "total_failed": 0,
                    "worker_running": cls._running,
                    "last_scan": stats.get("last_scan"),
                }

        async with AsyncSessionFactory() as db:
            async def _count(status_cond):
                return (
                    await db.execute(select(func.count()).where(and_(status_cond, *filters)))
                ).scalar() or 0

            queued = await _count(EmailSendJob.status.in_(["queued", "retry"]))
            sending = await _count(EmailSendJob.status == "sending")
            db_sent = await _count(EmailSendJob.status == "sent")
            db_failed = await _count(EmailSendJob.status == "failed")

        scoped = bool(project_id or client_id)
        return {
            "queue_size": queued,
            "sending": sending,
            "total_sent": db_sent if scoped else max(int(stats.get("total_sent", 0)), db_sent),
            "total_failed": db_failed if scoped else max(int(stats.get("total_failed", 0)), db_failed),
            "worker_running": cls._running,
            "last_scan": stats.get("last_scan"),
        }

    @classmethod
    async def get_log(cls, limit: int = 50, project_id: str = "", client_id: str = "") -> list:
        r = await cls.get_redis()
        entries = await r.lrange(SEND_LOG_KEY, 0, MAX_LOG_ENTRIES - 1)
        parsed = [json.loads(e) for e in entries]
        if client_id:
            parsed = [e for e in parsed if e.get("client_id") == client_id]
        if project_id:
            parsed = [e for e in parsed if e.get("project_id") == project_id]
        return parsed[:limit]

    # ─── Worker & Scanner Loops ──────────────────────

    @classmethod
    async def worker_loop(cls):
        cls._running = True
        logger.info("📤 Email send worker started")
        while cls._running:
            try:
                processed = await cls.process_one()
                if not processed:
                    await asyncio.sleep(settings.EMAIL_SEND_POLL_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Send worker error: {e}")
                await asyncio.sleep(settings.EMAIL_SEND_POLL_INTERVAL)
        cls._running = False
        logger.info("Email send worker stopped")

    # ─── Warmup Day Auto-Advance ───────────────────

    @classmethod
    async def _advance_warmup_days(cls) -> None:
        """
        Daily warmup progression: advance warm_up_day based on days elapsed
        since warmup_started_at (stored in sender.stats JSONB).
        Runs once per calendar day (Redis-keyed to prevent double-advance).
        Purely additive — only increments, never decreases warm_up_day.
        """
        try:
            async with AsyncSessionFactory() as db:
                result = await db.execute(
                    select(SenderIdentity).where(SenderIdentity.warm_up_status == "active")
                )
                senders = result.scalars().all()
                advanced = 0
                for sender in senders:
                    try:
                        stats = sender.stats or {}
                        started_at_str = stats.get("warmup_started_at")
                        if not started_at_str:
                            continue  # No start time recorded — skip safely

                        started_at = datetime.fromisoformat(started_at_str)
                        if started_at.tzinfo is None:
                            started_at = started_at.replace(tzinfo=timezone.utc)

                        days_elapsed = (datetime.now(timezone.utc) - started_at).days + 1
                        current_day = sender.warm_up_day or 1
                        if days_elapsed <= current_day:
                            continue  # Already up to date for today

                        schedule = stats.get("warmup_schedule", {})
                        total_days = int(stats.get("warmup_total_days", 28))
                        new_day = min(days_elapsed, total_days)
                        # Schedule keys may be int or str depending on JSON serialisation
                        new_limit = (
                            schedule.get(str(new_day))
                            or schedule.get(new_day)
                            or sender.daily_limit
                        )

                        sender.warm_up_day = new_day
                        sender.daily_limit = int(new_limit)
                        if new_day >= total_days:
                            sender.warm_up_status = "completed"
                            logger.info(
                                f"🎓 Warmup completed: {sender.email} — "
                                f"now sending at {new_limit}/day"
                            )
                        else:
                            logger.info(
                                f"📈 Warmup advanced: {sender.email} → "
                                f"Day {new_day}, limit={new_limit}/day"
                            )
                        advanced += 1
                    except Exception as sender_err:
                        logger.warning(
                            f"Warmup advance skipped for {sender.email}: {sender_err}"
                        )

                if advanced > 0:
                    await db.commit()
                    logger.info(f"📅 Warmup advance done: {advanced} sender(s) updated")
        except Exception as e:
            logger.error(f"Warmup advance error: {e}")

    @classmethod
    async def scanner_loop(cls):
        logger.info("📤 Email send scanner started")
        while cls._running:
            try:
                # Set health heartbeat in Redis
                try:
                    r = await cls.get_redis()
                    await r.ping()
                    await r.set("gtmr:email_scanner_heartbeat", datetime.now(timezone.utc).isoformat(), ex=120)
                except Exception as redis_err:
                    cls._redis = None
                    logger.warning(f"Failed to write scanner heartbeat to Redis: {redis_err}")

                # Warmup day auto-advance — runs once per calendar day (UTC)
                try:
                    r = await cls.get_redis()
                    today_key = f"gtmr:warmup_advance:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
                    if not await r.exists(today_key):
                        await cls._advance_warmup_days()
                        await r.setex(today_key, 90000, "1")  # 25-hour TTL prevents double-run
                except Exception as warmup_err:
                    logger.warning(f"Warmup advance check error (non-fatal): {warmup_err}")

                await cls._recycle_stale_jobs()   # Clear ghost orphaned jobs first
                await cls.scan_for_sendable()
                # Reconcile: sync any sent statuses back to main API
                await cls.reconcile_sent_status()
                await asyncio.sleep(settings.EMAIL_SEND_SCAN_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Send scanner error: {e}")
                await asyncio.sleep(settings.EMAIL_SEND_SCAN_INTERVAL)
        logger.info("Email send scanner stopped")


    # ─── Start / Stop ────────────────────────────────

    @classmethod
    async def start(cls):
        if cls._running:
            return
        cls._running = True
        cls._worker_task = asyncio.create_task(cls.worker_loop())
        cls._scanner_task = asyncio.create_task(cls.scanner_loop())
        logger.info("Email send system started")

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
        if cls._redis:
            await cls._redis.close()
            cls._redis = None
        logger.info("Email send system stopped")
