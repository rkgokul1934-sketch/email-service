"""Warmup Service - Autonomous Peer-to-Peer (P2P) Synthetic Warmup Engine.

Responsible for:
1. Dispatching synthetic AI warmup emails between participating inboxes via SMTP.
2. Inbound IMAP polling to rescue warmup emails from SPAM to INBOX (positive deliverability signal).
3. Simulating human engagement (opening, starring, and sending contextual AI replies).
4. Automated midnight progression along provider-specific ramp-up curves.
5. Daily deliverability health logging to warm_up_logs.
"""
import asyncio
import email
from email.header import decode_header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import imaplib
import logging
import random
import re
import secrets
import smtplib
import uuid
from datetime import datetime, timezone, timedelta, date as date_type
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select, func, and_, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.database import AsyncSessionFactory
from app.models.sender_identity import SenderIdentity
from app.models.warm_up_log import WarmUpLog
from app.models.warmup_pool_message import WarmupPoolMessage
from app.models.email_send_job import EmailSendJob
from app.core.provider_presets import get_warmup_schedule, WARMUP_SCHEDULES

logger = logging.getLogger("warmup_service")

# Realistic professional conversation templates for synthetic warmup
WARMUP_CONVERSATION_STARTERS = [
    ("Quick question regarding Q3 roadmap", "Hi {name},\n\nI was reviewing our notes from last week's sync and wanted to confirm if the updated milestones for Q3 are still on schedule?\n\nLet me know if you have 5 minutes to connect tomorrow.\n\nBest regards,\n{sender_name}"),
    ("Follow-up on the integration documentation", "Hey {name},\n\nThanks for sharing the API documentation earlier. Everything looks clear on our end, but we had a brief question about the webhook payload structure.\n\nCould you take a look when you have a moment?\n\nWarmly,\n{sender_name}"),
    ("Feedback on the presentation deck", "Hi {name},\n\nGreat work on the updated slide deck. The executive summary slide is much punchier now. I made a few minor comments in slide 4 regarding the quarterly numbers.\n\nCheers,\n{sender_name}"),
    ("Scheduling next week's team check-in", "Hi {name},\n\nHope you are having a productive week! Are we still good for our recurring catch-up next Tuesday around 2:00 PM?\n\nLet me know if we need to adjust the timing.\n\nBest,\n{sender_name}"),
    ("Vendor inquiry & contract renewal", "Hey {name},\n\nOur operations team is currently reviewing vendor renewals for next quarter and wanted to check if there are any updated service terms we should be aware of?\n\nThanks in advance,\n{sender_name}"),
    ("Product feedback & feature request notes", "Hi {name},\n\nWe gathered initial feedback from the beta testing group this morning. Overall sentiments are very positive, especially around the speed improvements.\n\nI will send over the compiled summary shortly.\n\nBest,\n{sender_name}"),
    ("Coffee catch-up / quick sync", "Hi {name},\n\nIt has been a little while since we last spoke. Would love to catch up briefly this week if your schedule permits.\n\nLet me know what day works best for you.\n\nWarm regards,\n{sender_name}"),
]

WARMUP_REPLIES = [
    "Hi {sender_name},\n\nThanks for checking in! Yes, everything is on track for Q3. Let's sync briefly tomorrow afternoon.\n\nBest,\n{name}",
    "Hey {sender_name},\n\nGood timing! I just reviewed the payload structure and it aligns with the v2 specs. Happy to jump on a quick call if helpful.\n\nCheers,\n{name}",
    "Hi {sender_name},\n\nThanks for reviewing the deck! I incorporated your notes into slide 4 and re-uploaded the latest version.\n\nBest regards,\n{name}",
    "Hey {sender_name},\n\nTuesday at 2:00 PM works perfectly for me. Looking forward to our discussion.\n\nWarmly,\n{name}",
    "Hi {sender_name},\n\nNo changes to the standard renewal terms on our end. I'll send over the updated order form by end of day.\n\nThanks,\n{name}",
    "Hey {sender_name},\n\nThrilled to hear the beta feedback is positive! Really looking forward to the compiled summary.\n\nBest,\n{name}",
]


class WarmupService:
    _running: bool = False
    _task: Optional[asyncio.Task] = None
    _poll_interval_seconds: int = 60  # Poll IMAP for inbound replies & bounces every 60s
    _dispatch_interval_seconds: int = 600  # Run synthetic P2P warmup dispatch every 10 minutes
    _last_progression_date: Optional[date_type] = None
    _last_dispatch_at: Optional[datetime] = None

    @classmethod
    async def start(cls):
        """Start the background warmup worker."""
        if cls._running:
            return
        cls._running = True
        cls._task = asyncio.create_task(cls._loop())
        logger.info("🔥 Autonomous Warmup Service started (P2P Pool + IMAP Rescue + Auto-Progression)")

    @classmethod
    async def stop(cls):
        """Stop the background warmup worker."""
        cls._running = False
        if cls._task:
            cls._task.cancel()
            try:
                await cls._task
            except asyncio.CancelledError:
                pass
            cls._task = None
        logger.info("Autonomous Warmup Service stopped")

    @classmethod
    async def _loop(cls):
        """Main autonomous daemon loop."""
        while cls._running:
            try:
                async with AsyncSessionFactory() as db:
                    now_utc = datetime.now(timezone.utc)

                    # 1. Midnight Progression Cycle (Runs once per calendar day at 00:05+ UTC)
                    today = now_utc.date()
                    if cls._last_progression_date != today:
                        logger.info(f"Running daily warmup progression evaluation for {today}...")
                        await cls.advance_daily_warmup(db)
                        cls._last_progression_date = today

                    # 2. Inbound IMAP Scan (Replies, Bounces & Spam Rescue)
                    await cls.run_imap_scan_cycle(db)

                    # 3. P2P Synthetic Warmup Dispatch Cycle (every _dispatch_interval_seconds)
                    if (
                        cls._last_dispatch_at is None
                        or (now_utc - cls._last_dispatch_at).total_seconds() >= cls._dispatch_interval_seconds
                    ):
                        await cls.run_dispatch_cycle(db)
                        cls._last_dispatch_at = now_utc

                    await db.commit()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in WarmupService loop: {e}", exc_info=True)

            try:
                await asyncio.sleep(cls._poll_interval_seconds)
            except asyncio.CancelledError:
                break

    # ──────────────────────────────────────────────────────────────────────────
    # 1. Inbound IMAP Scan & Spam Rescue Cycle
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def run_imap_scan_cycle(cls, db: AsyncSession) -> Dict:
        """
        Connect to inboxes participating in the warmup pool via IMAP,
        scan INBOX and SPAM folders for warmup tokens, rescue emails from spam,
        mark them as read/important, and schedule contextual replies.
        """
        # Fetch active, verified senders with IMAP configured (scan all for replies/bounces; rescue/reply for warmup-enabled)
        result = await db.execute(
            select(SenderIdentity).where(
                SenderIdentity.is_active == True,
                SenderIdentity.is_verified == True,
                SenderIdentity.imap_enabled == True,
            )
        )
        senders = result.scalars().all()
        rescued_total = 0
        opened_total = 0
        replied_total = 0

        for sender in senders:
            try:
                rescued, opened, replied = await cls._scan_sender_inbox(db, sender)
                await db.commit()
                rescued_total += rescued
                opened_total += opened
                replied_total += replied
            except Exception as e:
                await db.rollback()
                logger.warning(f"IMAP scan failed for {sender.email}: {e}")

        if rescued_total > 0 or opened_total > 0:
            logger.info(
                f"🛡️  Warmup IMAP Cycle complete: {opened_total} opened, "
                f"{rescued_total} rescued from SPAM, {replied_total} replied"
            )
        return {
            "rescued_count": rescued_total,
            "opened_count": opened_total,
            "replied_count": replied_total,
        }

    @classmethod
    async def _scan_sender_inbox(cls, db: AsyncSession, sender: SenderIdentity) -> Tuple[int, int, int]:
        """Scan a single sender's IMAP mailbox for warmup emails."""
        from app.api.senders import _decrypt_password
        if not sender.imap_host:
            return 0, 0, 0

        password = _decrypt_password(sender.imap_password_encrypted or sender.smtp_password_encrypted)
        rescued_count = 0
        opened_count = 0
        replied_count = 0
        detected_dsns: List[Dict[str, str]] = []
        detected_replies: List[Dict[str, Any]] = []

        def _do_imap_sync():
            nonlocal rescued_count, opened_count, replied_count
            is_warmup_active = bool(
                sender.is_warmup_pool_enabled
                and sender.warm_up_status in ("active", "warming", "warm")
            )
            conn = None
            try:
                conn = imaplib.IMAP4_SSL(sender.imap_host, sender.imap_port or 993, timeout=30)
                conn.login(sender.imap_username or sender.smtp_username, password)

                # Identify available folders
                typ, folder_list = conn.list()
                available_folders = [f.decode("utf-8", errors="ignore") for f in folder_list] if typ == "OK" else []

                # Find spam folder names (provider specific)
                spam_folder_candidates = ["[Gmail]/Spam", "Spam", "Junk", "Junk Email", "INBOX.Spam", "INBOX.Junk"]
                target_spam_folder = None
                for candidate in spam_folder_candidates:
                    if any(f'"{candidate}"' in f or f"/{candidate}" in f or candidate in f for f in available_folders):
                        target_spam_folder = candidate
                        break

                # ── 1. Check Spam Folder (Rescue Operation — warmup pool only) ──
                if is_warmup_active and target_spam_folder:
                    try:
                        res, _ = conn.select(f'"{target_spam_folder}"')
                        if res == "OK":
                            # Search for warmup header or identifier
                            s_res, msg_nums = conn.search(None, 'HEADER X-GTMR-Warmup ""')
                            if s_res != "OK" or not msg_nums[0]:
                                s_res, msg_nums = conn.search(None, 'SUBJECT "GTMR-WU"')

                            if s_res == "OK" and msg_nums[0]:
                                for num in msg_nums[0].split():
                                    f_res, data = conn.fetch(num, "(RFC822.HEADER)")
                                    if f_res == "OK":
                                        # Move message from Spam to INBOX
                                        copy_res, _ = conn.copy(num, "INBOX")
                                        if copy_res == "OK":
                                            conn.store(num, "+FLAGS", "\\Deleted")
                                            rescued_count += 1
                                conn.expunge()
                    except Exception as spam_e:
                        logger.debug(f"Spam check note for {sender.email}: {spam_e}")

                # ── 2. Check INBOX (Mark Read, Star, and Reply) ──
                res, _ = conn.select("INBOX")
                if res == "OK":
                    if is_warmup_active:
                        s_res, msg_nums = conn.search(None, 'HEADER X-GTMR-Warmup "" UNSEEN')
                        if s_res != "OK" or not msg_nums[0]:
                            s_res, msg_nums = conn.search(None, 'SUBJECT "GTMR-WU" UNSEEN')

                        if s_res == "OK" and msg_nums[0]:
                            for num in msg_nums[0].split()[:15]:  # Limit batch
                                f_res, data = conn.fetch(num, "(RFC822)")
                                if f_res == "OK" and data and len(data) > 0 and isinstance(data[0], tuple):
                                    raw_email = data[0][1]
                                    msg = email.message_from_bytes(raw_email)

                                    token = msg.get("X-GTMR-Warmup", "")
                                    msg_id = msg.get("Message-ID", "")
                                    from_addr = msg.get("From", "")
                                    subject = msg.get("Subject", "")

                                    # Mark as Read (\Seen) and Flagged (Important)
                                    conn.store(num, "+FLAGS", "(\\Seen \\Flagged)")
                                    opened_count += 1

                                    # Check reply probability
                                    reply_prob = sender.warmup_reply_rate or 40
                                    if random.randint(1, 100) <= reply_prob and token:
                                        # Queue immediate or synchronous reply
                                        success = cls._send_warmup_reply_sync(sender, from_addr, subject, msg_id, token)
                                        if success:
                                            replied_count += 1

                    # Phase 5: Scan INBOX for unread or recent async MAILER-DAEMON / postmaster bounce DSNs
                    # (Include SINCE 2d ago so already-opened bounce notices are still synced cleanly)
                    _months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
                    _since_dt = datetime.now(timezone.utc) - timedelta(days=2)
                    _since_str = f"{_since_dt.day:02d}-{_months[_since_dt.month - 1]}-{_since_dt.year}"
                    seen_dsn_nums = set()
                    for dsn_query in (
                        'FROM "MAILER-DAEMON" UNSEEN',
                        'FROM "postmaster" UNSEEN',
                        f'FROM "MAILER-DAEMON" SINCE {_since_str}',
                        f'FROM "postmaster" SINCE {_since_str}',
                    ):
                        try:
                            d_res, d_nums = conn.search(None, dsn_query)
                            if d_res == "OK" and d_nums[0]:
                                for d_num in d_nums[0].split()[-20:]:
                                    if d_num in seen_dsn_nums:
                                        continue
                                    seen_dsn_nums.add(d_num)
                                    f_res, d_data = conn.fetch(d_num, "(BODY.PEEK[])")
                                    if f_res == "OK" and d_data and isinstance(d_data[0], tuple):
                                        parsed_dsn = cls._parse_dsn_bounce(d_data[0][1])
                                        if parsed_dsn:
                                            detected_dsns.append(parsed_dsn)
                                            conn.store(d_num, "+FLAGS", "(\\Seen)")
                        except Exception as dsn_err:
                            logger.debug(f"DSN scan note for {sender.email}: {dsn_err}")

                    # Standalone Reply Detection: PEEK headers for In-Reply-To / References without altering \Unseen flags
                    # Scan both UNSEEN and recent (SINCE 2d ago) so already-opened replies in Gmail are never missed
                    seen_reply_nums = set()
                    for rep_query in (
                        'HEADER In-Reply-To "" UNSEEN',
                        f'HEADER In-Reply-To "" SINCE {_since_str}',
                    ):
                        try:
                            r_res, r_nums = conn.search(None, rep_query)
                            if r_res == "OK" and r_nums[0]:
                                for r_num in r_nums[0].split()[-25:]:
                                    if r_num in seen_reply_nums:
                                        continue
                                    seen_reply_nums.add(r_num)
                                    fp_res, rp_data = conn.fetch(
                                        r_num,
                                        "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES AUTO-SUBMITTED X-GTMR-WARMUP)])",
                                    )
                                    if fp_res == "OK" and rp_data and isinstance(rp_data[0], tuple):
                                        parsed_reply = cls._parse_inbound_reply_headers(rp_data[0][1], sender.email)
                                        if parsed_reply:
                                            try:
                                                b_res, b_data = conn.fetch(r_num, "(BODY.PEEK[TEXT]<0.2500>)")
                                                if b_res == "OK" and b_data and isinstance(b_data[0], tuple):
                                                    top_txt = cls._extract_reply_top_text(b_data[0][1])
                                                    parsed_reply["reply_snippet"] = top_txt[:180]
                                                    is_hard = cls._is_hard_opt_out_reply_text(top_txt)
                                                    is_neg = is_hard or cls._is_opt_out_reply_text(top_txt)
                                                    if not is_neg and top_txt:
                                                        is_neg = cls._classify_negative_reply_sync(top_txt)
                                                    parsed_reply["is_opt_out"] = is_neg
                                                    parsed_reply["is_hard_opt_out"] = is_hard
                                            except Exception:
                                                pass
                                            detected_replies.append(parsed_reply)
                        except Exception as rep_err:
                            logger.debug(f"Reply scan note for {sender.email}: {rep_err}")
            finally:
                if conn:
                    try:
                        conn.logout()
                    except Exception:
                        pass

        # Run blocking IMAP socket operations in async thread executor
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _do_imap_sync)

        for dsn_info in detected_dsns:
            try:
                await cls.process_bounce_dsn(db, sender, dsn_info)
            except Exception as dsn_proc_err:
                logger.warning(f"Failed to process async DSN bounce for {sender.email}: {dsn_proc_err}")

        for reply_info in detected_replies:
            try:
                await cls.process_inbound_reply(db, sender, reply_info)
            except Exception as rep_proc_err:
                logger.warning(f"Failed to process inbound reply for {sender.email}: {rep_proc_err}")

        if rescued_count > 0:
            sender.spam_rescued_count = (sender.spam_rescued_count or 0) + rescued_count
            await db.flush()

        return rescued_count, opened_count, replied_count

    @staticmethod
    def _parse_dsn_bounce(raw_bytes: bytes) -> Optional[Dict[str, str]]:
        """Parse an RFC 3464 bounce DSN email and return bounced recipient + diagnostic info."""
        try:
            msg = email.message_from_bytes(raw_bytes)
        except Exception:
            return None

        content_type = (msg.get_content_type() or "").lower()
        from_hdr = (msg.get("From") or "").lower()
        subj_hdr = (msg.get("Subject") or "").lower()
        is_dsn = (
            content_type == "multipart/report"
            or "mailer-daemon" in from_hdr
            or "postmaster" in from_hdr
            or "delivery status notification" in subj_hdr
            or "undelivered" in subj_hdr
            or "returned mail" in subj_hdr
        )
        if not is_dsn:
            return None

        bounced_email = ""
        diagnostic = ""
        orig_msg_id = (msg.get("In-Reply-To") or "").strip()
        text_chunks: List[str] = []

        for part in msg.walk():
            ptype = (part.get_content_type() or "").lower()
            try:
                if ptype in ("message/delivery-status", "message/rfc822", "text/rfc822-headers"):
                    part_text = part.as_string()
                else:
                    payload = part.get_payload(decode=True)
                    part_text = payload.decode("utf-8", errors="ignore") if payload else str(part.get_payload() or "")
            except Exception:
                part_text = ""

            if ptype == "message/delivery-status" or "final-recipient:" in part_text.lower():
                m_recip = re.search(
                    r"(?:Final-Recipient|Original-Recipient)\s*:\s*(?:rfc822\s*;)?\s*([^\s<>\"';\r\n]+@[^\s<>\"';\r\n]+)",
                    part_text,
                    re.IGNORECASE,
                )
                if m_recip:
                    bounced_email = m_recip.group(1).strip().lower()
                m_diag = re.search(r"Diagnostic-Code\s*:\s*([^\r\n]+(?:\r?\n[ \t]+[^\r\n]+)*)", part_text, re.IGNORECASE)
                if m_diag:
                    diagnostic = re.sub(r"\s+", " ", m_diag.group(1)).strip()
            if not orig_msg_id and ptype in ("message/rfc822", "text/rfc822-headers"):
                m_mid = re.search(r"Message-ID\s*:\s*(<[^>]+>)", part_text, re.IGNORECASE)
                if m_mid:
                    orig_msg_id = m_mid.group(1).strip()
            if part_text and not part.is_multipart():
                text_chunks.append(part_text)

        if not bounced_email:
            combined = "\n".join(text_chunks)
            m_fallback = re.search(
                r"(?:failed|undeliverable|rejected|bounced|wasn't delivered|not delivered|couldn't be delivered).*?([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
                combined,
                re.IGNORECASE | re.DOTALL,
            )
            if m_fallback:
                bounced_email = m_fallback.group(1).strip().lower()

        if not bounced_email:
            return None

        return {
            "bounced_email": bounced_email,
            "diagnostic_code": (diagnostic or "Async IMAP DSN bounce detected")[:500],
            "original_message_id": orig_msg_id,
        }

    @classmethod
    async def process_bounce_dsn(
        cls, db: AsyncSession, sender: SenderIdentity, dsn_info: Dict[str, str]
    ) -> bool:
        """Mark matching EmailSendJob + EmailDraft as bounced and add EmailSuppression."""
        from app.models.email_draft import EmailDraft
        from app.models.email_suppression import EmailSuppression
        from app.models.email_tracking_event import EmailTrackingEvent

        bounced_email = (dsn_info.get("bounced_email") or "").strip().lower()
        if not bounced_email:
            return False

        job = (await db.execute(
            select(EmailSendJob)
            .where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.recipient_email == bounced_email,
                EmailSendJob.status == "sent",
            )
            .order_by(EmailSendJob.sent_at.desc())
            .limit(1)
        )).scalar_one_or_none()

        diag = dsn_info.get("diagnostic_code", "Async IMAP DSN bounce")
        diag_low = diag.lower()
        is_soft_bounce = any(
            tok in diag_low
            for tok in ("452", "450", "451", "421", "4.2.2", "overquotatemp", "out of storage", "mailbox full", "try again later", "temporarily")
        )
        if job:
            job.status = "bounced"
            job.error_message = diag[:500]

            draft = (await db.execute(
                select(EmailDraft).where(EmailDraft.id == job.email_draft_id)
            )).scalar_one_or_none()
            if draft:
                draft.status = "bounced"

            db.add(EmailTrackingEvent(
                client_id=job.client_id,
                send_job_id=job.id,
                email_draft_id=job.email_draft_id,
                record_id=job.record_id,
                event_type="bounce",
                event_data={"source": "imap_dsn", "soft_bounce": is_soft_bounce, "diagnostic_code": diag[:300]},
            ))

        if is_soft_bounce:
            await db.flush()
            logger.warning(f"📛 Async IMAP transient soft bounce recorded (not permanently suppressed) for {bounced_email}")
            return bool(job)

        existing_sup = (await db.execute(
            select(EmailSuppression).where(
                EmailSuppression.client_id == sender.client_id,
                EmailSuppression.email == bounced_email,
            ).limit(1)
        )).scalar_one_or_none()

        if not job and existing_sup:
            return False

        # If this bounce was already recorded on a prior bounced job and the user
        # manually removed the EmailSuppression row in the UI, do not re-suppress from old DSN scans.
        if not job and not existing_sup:
            prior_bounced = (await db.execute(
                select(EmailSendJob.id).where(
                    EmailSendJob.sender_id == sender.id,
                    EmailSendJob.recipient_email == bounced_email,
                    EmailSendJob.status == "bounced",
                ).limit(1)
            )).scalar_one_or_none()
            if prior_bounced is not None:
                return False

        if not existing_sup:
            db.add(EmailSuppression(
                client_id=sender.client_id,
                email=bounced_email,
                reason="bounce",
                source="imap_dsn",
                notes=diag[:300],
            ))

        await db.flush()
        logger.warning(f"📛 Async IMAP DSN bounce recorded for {bounced_email} (sender={sender.email})")
        return True

    @staticmethod
    def _parse_inbound_reply_headers(raw_header_bytes: bytes, sender_email: str) -> Optional[Dict[str, Any]]:
        """Parse email headers for genuine human replies matching In-Reply-To/References."""
        from email.utils import parseaddr, parsedate_to_datetime
        msg = email.message_from_bytes(raw_header_bytes)
        if msg.get("X-GTMR-Warmup"):
            return None
        auto_sub = (msg.get("Auto-Submitted") or "").strip().lower()
        if auto_sub and auto_sub != "no":
            return None

        _, from_addr = parseaddr(msg.get("From") or "")
        from_email = (from_addr or "").strip().lower()
        if not from_email or "@" not in from_email:
            return None
        if from_email == (sender_email or "").strip().lower():
            return None
        if any(x in from_email for x in ("mailer-daemon", "postmaster", "no-reply", "noreply")):
            return None

        in_reply_to = (msg.get("In-Reply-To") or "").strip()
        references = (msg.get("References") or "").strip()
        ref_ids = set(re.findall(r"<[^>]+>", f"{in_reply_to} {references}"))
        if not ref_ids:
            return None

        date_iso = ""
        raw_date = (msg.get("Date") or "").strip()
        if raw_date:
            try:
                dt = parsedate_to_datetime(raw_date)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                date_iso = dt.astimezone(timezone.utc).isoformat()
            except Exception:
                date_iso = ""

        return {
            "from_email": from_email,
            "subject": (msg.get("Subject") or "").strip(),
            "message_id": (msg.get("Message-ID") or "").strip(),
            "date_iso": date_iso,
            "ref_ids": list(ref_ids),
        }

    @staticmethod
    def _extract_reply_top_text(raw_body_bytes: bytes) -> str:
        """Extract only the recipient's top reply text, stripping MIME noise and quoted footer blocks."""
        import base64 as _b64
        import html as _html
        import quopri

        if not raw_body_bytes:
            return ""

        raw_text = raw_body_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

        # Split CRLF-normalized MIME multipart chunks
        parts = re.split(r"(?m)^--[^\n]+$\n?", raw_text)
        chosen_body = ""
        is_qp = True
        is_b64 = False
        for chunk in parts[:4]:
            c = chunk.strip()
            if not c:
                continue
            hdr_block = ""
            if re.match(
                r"^(?:content-type|content-transfer-encoding|content-disposition|mime-version)\s*:",
                c,
                flags=re.IGNORECASE,
            ):
                split_hdr = re.split(r"\n\s*\n", c, maxsplit=1)
                hdr_block = split_hdr[0].lower()
                c = split_hdr[1].strip() if len(split_hdr) > 1 else ""
            if not c:
                continue
            if hdr_block:
                if "content-type: text/html" in hdr_block and chosen_body:
                    continue
                is_qp = "quoted-printable" in hdr_block or not ("7bit" in hdr_block or "8bit" in hdr_block or "base64" in hdr_block)
                is_b64 = "base64" in hdr_block
            chosen_body = c
            if not hdr_block or "text/plain" in hdr_block:
                break

        body_str = chosen_body or raw_text
        if is_b64:
            try:
                body_str = _b64.b64decode(body_str, validate=False).decode("utf-8", errors="replace")
            except Exception:
                pass
        elif is_qp:
            try:
                body_str = quopri.decodestring(body_str.encode("utf-8", errors="replace")).decode("utf-8", errors="replace")
            except Exception:
                pass

        body_str = body_str.replace("\r\n", "\n").replace("\r", "\n")

        # Strip HTML tags when only HTML body part was returned
        if "<div" in body_str.lower() or "<p" in body_str.lower() or "<br" in body_str.lower():
            body_str = re.split(r'<div[^>]*class=["\'][^"\']*gmail_quote', body_str, maxsplit=1, flags=re.IGNORECASE)[0]
            body_str = re.sub(r"<br\s*/?>|</p>|</div>", "\n", body_str, flags=re.IGNORECASE)
            body_str = re.sub(r"<[^>]+>", " ", body_str)
            body_str = _html.unescape(body_str)

        # Cut multi-line wrapped Gmail/Outlook attribution headers ("On Sun, 20 Dec... <\nemail> wrote:")
        body_str = re.split(
            r"(?im)^\s*on\s+(?:mon|tue|wed|thu|fri|sat|sun|\d{1,2}\s+\w+|\w+\s+\d{1,2},?\s+\d{4})[^\n]*(?:\n[^\n]{0,160})?\bwrote:\s*$",
            body_str,
            maxsplit=1,
        )[0]

        kept_lines = []
        for line in body_str.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(">"):
                break
            if re.match(r"^on .+wrote:\s*$", s, re.IGNORECASE):
                break
            if re.match(r"^-{3,}\s*original message\s*-{3,}", s, re.IGNORECASE):
                break
            if re.match(r"^from:\s+.+@.+", s, re.IGNORECASE):
                break
            kept_lines.append(s)
        return re.sub(r"\s+", " ", " ".join(kept_lines)).strip()

    @staticmethod
    def _is_hard_opt_out_reply_text(top_text: str) -> bool:
        """Detect explicit hard opt-out/unsubscribe/abuse requests that must stop immediately with zero closure mail."""
        if not top_text:
            return False
        low = re.sub(r"\s+", " ", top_text.lower()).strip()
        return bool(re.search(
            r"\b(?:"
            r"unsubscribe|remove me|take me off|opt[\s-]?out|delete my|"
            r"stop emailing|stop sending|stop contacting|stop reaching|stop messaging|please stop|"
            r"do not contact|dont contact|don't contact|do not email|dont email|don't email|"
            r"do not reach|dont reach|don't reach|never contact|leave me alone|"
            r"wrong person|wrong contact|spam|junk|no more emails"
            r")\b",
            low,
        ))

    @staticmethod
    def _is_opt_out_reply_text(top_text: str) -> bool:
        """Detect opt-out or negative/rejection intent inside the prospect's actual reply."""
        if not top_text:
            return False
        if WarmupService._is_hard_opt_out_reply_text(top_text):
            return True
        low = re.sub(r"\s+", " ", top_text.lower()).strip()
        return bool(re.search(
            r"\b(?:"
            r"no thanks|no thank you|thanks,?\s*no|nope|pass|decline|declining|"
            r"(?:no|not|dont|don't|never)\s+(?:interest\w*|intrest\w*|need\w*|relevant|requir\w*|looking|want\w*|fit|necessary|useful|applicable)|"
            r"already\s+(?:have|using|use|work\w*\s+with|handled|covered)|in[\s-]?house|"
            r"not\s+(?:at all|really|for us|right now|this time|a priority|looking)|"
            r"no\s+(?:budget|need|interest|requirement\w*)"
            r")\b",
            low,
        ))

    @staticmethod
    def _classify_negative_reply_sync(top_text: str) -> bool:
        """Best-effort AI fallback inside sync IMAP thread to catch subtle negative comments."""
        try:
            from app.config import settings
            if not settings.BEDROCK_API_URL or not settings.BEDROCK_API_KEY:
                return False
            import httpx
            payload = {
                "model": settings.BEDROCK_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Classify the cold-email reply as NEGATIVE or NOT_NEGATIVE. "
                            "NEGATIVE means rejecting, declining, uninterested, annoyed, complaining, "
                            "saying they already use another solution, wrong person, or asking to stop. "
                            "NOT_NEGATIVE means interested, asking for info/call, neutral question, or auto-OOO. "
                            "Reply with ONE WORD only: NEGATIVE or NOT_NEGATIVE."
                        ),
                    },
                    {"role": "user", "content": top_text[:400]},
                ],
                "temperature": 0.0,
                "max_tokens": 10,
            }
            resp = httpx.post(
                settings.BEDROCK_API_URL,
                headers={"Authorization": f"Bearer {settings.BEDROCK_API_KEY}", "Content-Type": "application/json"},
                json=payload,
                timeout=8.0,
            )
            if resp.status_code == 200:
                ans = (resp.json()["choices"][0]["message"]["content"] or "").strip().upper()
                return ans.startswith("NEGATIVE")
        except Exception:
            pass
        return False

    @classmethod
    async def process_inbound_reply(
        cls, db: AsyncSession, sender: SenderIdentity, reply_info: Dict[str, Any]
    ) -> bool:
        """Mark matching sent job + LocalLead as replied (and suppress if 'No Thanks' opt-out)."""
        from app.models.local_lead import LocalLead
        from app.models.email_tracking_event import EmailTrackingEvent
        from app.models.email_suppression import EmailSuppression

        from_email = (reply_info.get("from_email") or "").strip().lower()
        ref_ids = set(reply_info.get("ref_ids") or [])
        if not from_email or not ref_ids:
            return False

        jobs = (await db.execute(
            select(EmailSendJob)
            .where(
                EmailSendJob.client_id == sender.client_id,
                EmailSendJob.recipient_email == from_email,
                EmailSendJob.status == "sent",
            )
            .order_by(EmailSendJob.sent_at.desc())
            .limit(10)
        )).scalars().all()

        matched_job = None
        for job in jobs:
            smtp_mid = ((job.smtp_response or {}).get("message_id") or "").strip()
            if smtp_mid and smtp_mid in ref_ids:
                matched_job = job
                break
        if not matched_job and jobs and (reply_info.get("subject") or "").lower().startswith("re:"):
            matched_job = jobs[0]

        if not matched_job:
            return False

        now = datetime.now(timezone.utc)
        meta = dict(matched_job.metadata_ or {})
        reply_msg_id = (reply_info.get("message_id") or "").strip()
        seen_msg_ids = list(meta.get("replied_message_ids") or [])

        is_legacy_first_without_ids = bool(meta.get("replied")) and ("replied_message_ids" not in meta)
        is_legacy_prior_reply = False
        if is_legacy_first_without_ids and reply_msg_id and meta.get("replied_at") and reply_info.get("date_iso"):
            try:
                rep_at = datetime.fromisoformat(str(meta["replied_at"]).replace("Z", "+00:00"))
                msg_dt = datetime.fromisoformat(str(reply_info["date_iso"]).replace("Z", "+00:00"))
                is_legacy_prior_reply = msg_dt <= rep_at
            except Exception:
                is_legacy_prior_reply = False

        if reply_msg_id:
            already_recorded = (reply_msg_id in seen_msg_ids) or is_legacy_prior_reply
            if reply_msg_id not in seen_msg_ids:
                seen_msg_ids.append(reply_msg_id)
                meta["replied_message_ids"] = seen_msg_ids[-50:]
        else:
            already_recorded = bool(meta.get("replied"))

        is_opt_out = bool(reply_info.get("is_opt_out"))
        snippet = str(reply_info.get("reply_snippet") or ("Replied No Thanks" if is_opt_out else "")).strip()[:200]
        is_hard_opt_out = bool(reply_info.get("is_hard_opt_out")) or (
            is_opt_out and cls._is_hard_opt_out_reply_text(snippet)
        )
        meta["replied"] = True
        meta["replied_at"] = now.isoformat()
        if is_opt_out:
            meta["opt_out"] = True
        else:
            meta.pop("opt_out", None)
        matched_job.metadata_ = meta
        flag_modified(matched_job, "metadata_")

        leads = (await db.execute(
            select(LocalLead).where(
                LocalLead.client_id == sender.client_id,
                LocalLead.email == from_email,
            )
        )).scalars().all()

        neg_action = None  # "hard_stop" | "closure_pending" | "reengage"
        prior_neg_stages = {
            (ld.custom_fields or {}).get("_neg_followup_state", {}).get("stage")
            for ld in leads
            if isinstance(ld.custom_fields, dict)
        }
        existing_neg_sup = (await db.execute(
            select(EmailSuppression).where(
                EmailSuppression.client_id == matched_job.client_id,
                EmailSuppression.email == from_email,
            )
        )).scalars().all()
        had_reply_sup = any(s.source in ("reply_opt_out", "negative_closure_sent") for s in existing_neg_sup)

        fua = {}
        try:
            from app.api.policy import get_effective_policy
            eff_pol = await get_effective_policy(
                str(matched_job.client_id),
                str(matched_job.project_id) if matched_job.project_id else None,
                db=db,
            )
            fua = (eff_pol or {}).get("follow_up_automation") or {}
        except Exception:
            fua = {}

        if not already_recorded:
            if is_opt_out:
                if (
                    not fua.get("negative_closure_enabled", True)
                    or is_hard_opt_out
                    or bool(prior_neg_stages & {
                        "closure_drafted", "stopped", "reengaged_pending", "reengaged_drafted", "reengaged_sent", "hard_stopped"
                    })
                ):
                    neg_action = "hard_stop"
                else:
                    neg_action = "closure_pending"
            elif (
                fua.get("reengage_on_positive_reply", True)
                and (
                    had_reply_sup
                    or bool(prior_neg_stages & {
                        "closure_pending", "closure_drafted", "stopped", "hard_stopped"
                    })
                )
            ):
                neg_action = "reengage"

        for ld in leads:
            ld.replied = True
            ld.replied_at = ld.replied_at or now
            if neg_action in ("hard_stop", "closure_pending", "reengage"):
                cf = dict(ld.custom_fields or {})
                if neg_action == "hard_stop":
                    cf["_neg_followup_state"] = {
                        "stage": "hard_stopped",
                        "snippet": snippet,
                        "detected_at": now.isoformat(),
                    }
                elif neg_action == "closure_pending":
                    cf["_neg_followup_state"] = {
                        "stage": "closure_pending",
                        "snippet": snippet,
                        "detected_at": now.isoformat(),
                    }
                elif neg_action == "reengage":
                    cf["_neg_followup_state"] = {
                        "stage": "reengaged_pending",
                        "trigger": "reply",
                        "reply_snippet": snippet,
                        "triggered_at": now.isoformat(),
                    }
                ld.custom_fields = cf
                flag_modified(ld, "custom_fields")

        if neg_action == "hard_stop":
            if not existing_neg_sup:
                db.add(EmailSuppression(
                    client_id=matched_job.client_id,
                    email=from_email,
                    reason="unsubscribe",
                    source="reply_opt_out",
                    notes=snippet or "Hard opt-out reply",
                ))
        elif neg_action == "reengage":
            for sup_row in existing_neg_sup:
                if sup_row.source in ("negative_closure_sent", "reply_opt_out"):
                    await db.delete(sup_row)

        if not already_recorded:
            ev_data = {"source": "reply_opt_out" if is_opt_out else "imap_reply", "from_email": from_email}
            if is_opt_out:
                ev_data["negative_kind"] = "hard" if neg_action == "hard_stop" else "soft"
            elif neg_action == "reengage":
                ev_data["reengaged_from_negative"] = True
            if reply_msg_id:
                ev_data["message_id"] = reply_msg_id
            if reply_info.get("reply_snippet"):
                ev_data["reply_snippet"] = str(reply_info["reply_snippet"]).strip()[:300]
            if reply_info.get("subject"):
                ev_data["subject"] = str(reply_info["subject"]).strip()[:250]
            db.add(EmailTrackingEvent(
                client_id=matched_job.client_id,
                send_job_id=matched_job.id,
                email_draft_id=matched_job.email_draft_id,
                record_id=matched_job.record_id,
                event_type="unsubscribe" if is_opt_out else "reply",
                event_data=ev_data,
            ))

        await db.flush()

        if neg_action in ("closure_pending", "reengage"):
            try:
                from app.services.email_queue_service import EmailQueueService
                target_leads = leads or []
                for ld in target_leads:
                    await EmailQueueService.enqueue_if_idle(
                        record_id=str(ld.id),
                        project_id=str(ld.project_id or matched_job.project_id),
                        client_id=str(matched_job.client_id),
                        email_type="follow_up",
                        priority=18 if neg_action == "reengage" else 12,
                    )
            except Exception as eq_err:
                logger.debug(f"Deferred follow-up enqueue to periodic scanner ({eq_err})")

        logger.info(
            f"{'🚫 Opt-out reply' if is_opt_out else '💬 Inbound reply'} recorded from {from_email} "
            f"(action={neg_action or 'stopped'})"
        )
        return True

    @classmethod
    def _send_warmup_reply_sync(cls, recipient: SenderIdentity, original_from: str, orig_subject: str, orig_msg_id: str, token: str) -> bool:
        """Send a natural warmup reply via SMTP."""
        from app.api.senders import _decrypt_password
        try:
            smtp_pw = _decrypt_password(recipient.smtp_password_encrypted)
            from_name = recipient.display_name or "Alex"

            # Parse original sender name
            orig_name = "there"
            if "<" in original_from:
                orig_name = original_from.split("<")[0].strip().replace('"', '')

            template = random.choice(WARMUP_REPLIES)
            body = template.format(name=orig_name or "there", sender_name=from_name)

            reply_subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"

            msg = MIMEMultipart()
            msg["From"] = f"{recipient.display_name} <{recipient.email}>" if recipient.display_name else recipient.email
            msg["To"] = original_from
            msg["Subject"] = reply_subject
            msg["Message-ID"] = f"<gtmr-wu-reply-{secrets.token_hex(8)}@{recipient.domain}>"
            if orig_msg_id:
                msg["In-Reply-To"] = orig_msg_id
                msg["References"] = orig_msg_id
            msg["X-GTMR-Warmup"] = token

            msg.attach(MIMEText(body, "plain", "utf-8"))

            port = recipient.smtp_port or 587
            enc = (recipient.smtp_encryption or "tls").lower()

            if enc == "ssl" or port == 465:
                server = smtplib.SMTP_SSL(recipient.smtp_host, port, timeout=15)
            else:
                server = smtplib.SMTP(recipient.smtp_host, port, timeout=15)
                server.ehlo()
                if enc == "tls" or server.has_extn("STARTTLS"):
                    server.starttls()
                    server.ehlo()

            server.login(recipient.smtp_username, smtp_pw)
            server.sendmail(recipient.email, [original_from], msg.as_string())
            server.quit()
            logger.info(f"💬 Warmup Reply sent from {recipient.email} to {original_from}")
            return True
        except Exception as e:
            logger.warning(f"Failed to send warmup reply from {recipient.email}: {e}")
            return False

    # ──────────────────────────────────────────────────────────────────────────
    # 2. P2P Synthetic Warmup Dispatch Cycle
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def run_dispatch_cycle(cls, db: AsyncSession) -> int:
        """
        Select participating senders, pair them across different domains,
        and dispatch natural AI warmup conversations.
        """
        # Find active pool senders
        result = await db.execute(
            select(SenderIdentity).where(
                SenderIdentity.is_active == True,
                SenderIdentity.is_verified == True,
                SenderIdentity.smtp_status != "disconnected",
                SenderIdentity.is_warmup_pool_enabled == True,
                SenderIdentity.warm_up_status.in_(["active", "warming"]),
            )
        )
        pool = result.scalars().all()
        if len(pool) < 2:
            # Need at least 2 senders in the pool to exchange emails
            return 0

        dispatched_count = 0
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

        for sender in pool:
            # Check today's allowance
            target_today = sender.daily_limit or 10

            # Count warmup emails sent today by this sender
            sent_today_res = await db.execute(
                select(func.count()).where(
                    WarmupPoolMessage.sender_id == sender.id,
                    WarmupPoolMessage.sent_at >= today_start,
                )
            )
            warmup_sent_today = sent_today_res.scalar() or 0

            # If quota available for this hour
            if warmup_sent_today < target_today:
                # Select a recipient from pool (preferring a different domain)
                other_candidates = [s for s in pool if s.id != sender.id]
                diff_domain = [s for s in other_candidates if s.domain != sender.domain]
                recipient = random.choice(diff_domain) if diff_domain else random.choice(other_candidates)

                success = await cls._dispatch_single_warmup(db, sender, recipient)
                if success:
                    dispatched_count += 1

        if dispatched_count > 0:
            logger.info(f"✨ P2P Warmup Dispatch Cycle complete: {dispatched_count} synthetic emails sent")
        return dispatched_count

    @classmethod
    async def _dispatch_single_warmup(cls, db: AsyncSession, sender: SenderIdentity, recipient: SenderIdentity) -> bool:
        """Generate and dispatch an individual synthetic warmup email."""
        from app.api.senders import _decrypt_password
        try:
            token = f"wu_{secrets.token_urlsafe(16)}"
            sender_name = sender.display_name or sender.email.split("@")[0].capitalize()
            recip_name = recipient.display_name or recipient.email.split("@")[0].capitalize()

            template_subj, template_body = random.choice(WARMUP_CONVERSATION_STARTERS)
            subject = f"{template_subj.format(name=recip_name, sender_name=sender_name)} [GTMR-WU]"
            body = template_body.format(name=recip_name, sender_name=sender_name)

            smtp_pw = _decrypt_password(sender.smtp_password_encrypted)

            msg = MIMEMultipart()
            msg["From"] = f"{sender.display_name} <{sender.email}>" if sender.display_name else sender.email
            msg["To"] = recipient.email
            msg["Subject"] = subject
            msg["Message-ID"] = f"<gtmr-wu-{secrets.token_hex(8)}@{sender.domain}>"
            msg["X-GTMR-Warmup"] = token

            msg.attach(MIMEText(body, "plain", "utf-8"))

            def _send_smtp():
                port = sender.smtp_port or 587
                enc = (sender.smtp_encryption or "tls").lower()
                if enc == "ssl" or port == 465:
                    srv = smtplib.SMTP_SSL(sender.smtp_host, port, timeout=15)
                else:
                    srv = smtplib.SMTP(sender.smtp_host, port, timeout=15)
                    srv.ehlo()
                    if enc == "tls" or srv.has_extn("STARTTLS"):
                        srv.starttls()
                        srv.ehlo()
                srv.login(sender.smtp_username, smtp_pw)
                srv.sendmail(sender.email, [recipient.email], msg.as_string())
                srv.quit()

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, _send_smtp)

            # Record message
            wp_msg = WarmupPoolMessage(
                client_id=sender.client_id,
                sender_id=sender.id,
                recipient_id=recipient.id,
                thread_token=token,
                subject=subject,
                body=body,
                status="sent",
                sent_at=datetime.now(timezone.utc),
            )
            db.add(wp_msg)
            sender.last_used_at = datetime.now(timezone.utc)
            await db.flush()

            logger.info(f"📤 P2P Warmup sent: {sender.email} → {recipient.email} (token={token[:10]}…)")
            return True
        except Exception as e:
            logger.warning(f"Failed P2P warmup dispatch {sender.email} → {recipient.email}: {e}")
            return False

    # ──────────────────────────────────────────────────────────────────────────
    # 3. Autonomous Daily Midnight Progression
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def advance_daily_warmup(cls, db: AsyncSession) -> List[Dict]:
        """
        Evaluate yesterday's deliverability for all active warming senders,
        advance warm_up_day if healthy, log snapshots to warm_up_logs,
        and mark completed senders as warm.
        """
        result = await db.execute(
            select(SenderIdentity).where(
                SenderIdentity.is_active == True,
                SenderIdentity.is_verified == True,
                SenderIdentity.warm_up_status.in_(["active", "warming"]),
            )
        )
        senders = result.scalars().all()
        decisions = []
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()

        for sender in senders:
            try:
                dec = await cls._evaluate_sender_day(db, sender, yesterday)
                decisions.append(dec)
            except Exception as e:
                logger.error(f"Error evaluating warmup progression for {sender.email}: {e}", exc_info=True)

        await db.flush()
        return decisions

    @classmethod
    async def _evaluate_sender_day(cls, db: AsyncSession, sender: SenderIdentity, target_date: date_type) -> Dict:
        """Evaluate a single sender's daily deliverability and update warm_up_day."""
        provider = (sender.stats or {}).get("sending_config", {}).get("provider", "custom")
        strategy = sender.warmup_strategy or (sender.stats or {}).get("warmup_strategy", "conservative")
        schedule = get_warmup_schedule(provider, strategy)
        if not schedule:
            schedule = WARMUP_SCHEDULES.get(strategy, WARMUP_SCHEDULES["conservative"])
        total_days = max(schedule.keys())

        current_day = sender.warm_up_day or 1

        # Query yesterday's metrics
        start_dt = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=timezone.utc)
        end_dt = start_dt + timedelta(days=1)

        # Real campaign sends
        sent_jobs_q = select(func.count()).where(
            EmailSendJob.sender_id == sender.id,
            EmailSendJob.status == "sent",
            EmailSendJob.sent_at >= start_dt,
            EmailSendJob.sent_at < end_dt,
        )
        real_sent = (await db.execute(sent_jobs_q)).scalar() or 0

        # Synthetic warmup sends
        wu_sent_q = select(func.count()).where(
            WarmupPoolMessage.sender_id == sender.id,
            WarmupPoolMessage.sent_at >= start_dt,
            WarmupPoolMessage.sent_at < end_dt,
        )
        wu_sent = (await db.execute(wu_sent_q)).scalar() or 0
        total_sent = real_sent + wu_sent

        # Bounces
        bounced_q = select(func.count()).where(
            EmailSendJob.sender_id == sender.id,
            EmailSendJob.status == "bounced",
            EmailSendJob.sent_at >= start_dt,
            EmailSendJob.sent_at < end_dt,
        )
        bounces = (await db.execute(bounced_q)).scalar() or 0

        # Opens & Rescues
        wu_rescued_q = select(func.count()).where(
            WarmupPoolMessage.recipient_id == sender.id,
            WarmupPoolMessage.status == "rescued",
            WarmupPoolMessage.sent_at >= start_dt,
            WarmupPoolMessage.sent_at < end_dt,
        )
        rescues = (await db.execute(wu_rescued_q)).scalar() or 0

        wu_replies_q = select(func.count()).where(
            WarmupPoolMessage.sender_id == sender.id,
            WarmupPoolMessage.status == "replied",
            WarmupPoolMessage.sent_at >= start_dt,
            WarmupPoolMessage.sent_at < end_dt,
        )
        replies = (await db.execute(wu_replies_q)).scalar() or 0

        bounce_rate = (bounces / total_sent * 100) if total_sent > 0 else 0.0

        # ── Decision Logic ──
        target_limit = sender.warmup_target_limit or 50
        decision = "advance"

        if sender.smtp_status == "disconnected" or bounce_rate > 5.0:
            # High risk — step back / cooldown
            decision = "cooldown"
            sender.daily_limit = max(2, int((sender.daily_limit or 10) * 0.7))
            sender.health_score = max(30, (sender.health_score or 100) - 15)
            logger.warning(f"⚠️  Warmup Cooldown for {sender.email}: Bounce rate={bounce_rate:.1f}%")
        elif bounce_rate > 2.5:
            # Moderate risk — hold at current level
            decision = "hold"
            logger.info(f"⏸️  Warmup Hold for {sender.email}: Day {current_day} (Stabilizing bounce rate {bounce_rate:.1f}%)")
        else:
            # Healthy — advance day!
            if current_day >= total_days or sender.daily_limit >= target_limit:
                sender.warm_up_status = "warm"
                sender.daily_limit = target_limit
                decision = "completed"
                logger.info(f"🏆 Sender {sender.email} has FULLY WARMED! Target reached: {target_limit}/day")
            else:
                next_day = current_day + 1
                sender.warm_up_day = next_day
                new_limit = schedule.get(next_day, schedule.get(str(next_day), sender.daily_limit + 3))
                sender.daily_limit = min(new_limit, target_limit)
                decision = "advance"
                logger.info(f"📈 Warmup Advanced for {sender.email}: Day {next_day}/{total_days} — limit={sender.daily_limit}/day")

        inbox_placement_rate = round(
            max(0.0, (total_sent - rescues) / total_sent * 100), 1
        ) if total_sent > 0 else 100.0
        sender.stats = {
            **(sender.stats or {}),
            "inbox_placement_rate": inbox_placement_rate,
        }

        # Record WarmUpLog row
        w_log = WarmUpLog(
            client_id=sender.client_id,
            sender_id=sender.id,
            date=target_date,
            day_number=current_day,
            emails_sent=total_sent,
            emails_allowed=sender.daily_limit,
            bounces=bounces,
            opens=total_sent - bounces,
            spam_rescued_count=rescues,
            replies_sent=replies,
            replies_received=replies,
            health_score=sender.health_score or 100,
            decision=decision,
            status="completed",
        )
        db.add(w_log)
        await db.flush()

        return {
            "sender_id": str(sender.id),
            "email": sender.email,
            "day": sender.warm_up_day,
            "decision": decision,
            "daily_limit": sender.daily_limit,
            "bounces": bounces,
            "total_sent": total_sent,
            "inbox_placement_rate": inbox_placement_rate,
        }
