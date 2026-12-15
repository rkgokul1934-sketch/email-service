"""
Email Service - Sender Identity Management API
"""
import smtplib
import logging
from uuid import UUID
from typing import Optional, List, Dict, Any
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.core.auth import get_current_user, ServiceUser
from app.models.sender_identity import SenderIdentity
from app.models.campaign_sender import CampaignSender
from app.core.provider_presets import (
    detect_provider, get_provider_preset, get_sending_config,
    get_warmup_schedule, PROVIDER_PRESETS, DEFAULT_PRESET,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/senders", tags=["Senders"])


class SenderCreateRequest(BaseModel):
    email: str
    display_name: Optional[str] = None
    smtp_host: str
    smtp_port: int = 587
    smtp_username: str
    smtp_password: str
    smtp_encryption: str = "tls"
    daily_limit: int = 50
    imap_host: Optional[str] = None
    imap_port: int = 993
    imap_username: Optional[str] = None
    imap_password: Optional[str] = None
    imap_enabled: bool = False


class WarmupStartRequest(BaseModel):
    strategy: str = "conservative"  # conservative, moderate, aggressive
    target_limit: int = 50
    reply_rate: int = 40
    mode: str = "peer_pool"

class WarmupSettingsUpdateRequest(BaseModel):
    target_limit: Optional[int] = None
    strategy: Optional[str] = None
    reply_rate: Optional[int] = None
    is_warmup_pool_enabled: Optional[bool] = None
    mode: Optional[str] = None


# ── Helpers ──

def _decrypt_password(encrypted: str) -> str:
    """Decrypt the stored SMTP password."""
    from cryptography.fernet import Fernet
    from app.config import settings
    key = settings.SMTP_ENCRYPTION_KEY or ""
    if not key:
        raise ValueError("SMTP_ENCRYPTION_KEY not configured")
    f = Fernet(key.encode() if isinstance(key, str) else key)
    return f.decrypt(encrypted.encode()).decode()


async def _get_sender(db: AsyncSession, sender_id: UUID, client_id: UUID) -> SenderIdentity:
    """Get a sender by ID and client_id or raise 404."""
    result = await db.execute(
        select(SenderIdentity).where(
            SenderIdentity.id == sender_id, SenderIdentity.client_id == client_id
        )
    )
    sender = result.scalar_one_or_none()
    if not sender:
        raise HTTPException(404, "Sender not found")
    return sender


# ── CRUD ──

@router.get("/")
async def list_senders(
    request: Request,
    project_id: Optional[str] = None,
    strict: Optional[bool] = False,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List senders. If project_id given, returns only senders assigned to that campaign.
    Adapt-on-request: if NO senders are explicitly assigned to this campaign yet
    (old data), fall back to showing ALL client senders. Once any sender is
    assigned to the campaign, only assigned senders are shown (strict mode).
    """
    if project_id:
        import uuid as _uuid
        pid = _uuid.UUID(project_id)

        # Check if this campaign has ANY explicit sender assignments
        count_result = await db.execute(
            select(func.count(CampaignSender.id)).where(
                CampaignSender.project_id == pid,
                CampaignSender.client_id == user.client_id,
            )
        )
        assignment_count = count_result.scalar() or 0

        strict_header = request.headers.get("x-strict-mode") == "true"
        if assignment_count > 0 or strict or strict_header:
            # Strict mode: campaign has explicit assignments → show only those
            result = await db.execute(
                select(SenderIdentity)
                .join(CampaignSender, CampaignSender.sender_id == SenderIdentity.id)
                .where(
                    CampaignSender.project_id == pid,
                    CampaignSender.client_id == user.client_id,
                )
            )
        else:
            # Adapt mode: no assignments yet (old data) → show all client senders
            result = await db.execute(
                select(SenderIdentity).where(SenderIdentity.client_id == user.client_id)
            )
    else:
        result = await db.execute(
            select(SenderIdentity).where(SenderIdentity.client_id == user.client_id)
        )
    senders = result.scalars().all()
    return {"senders": [_to_dict(s) for s in senders]}


@router.post("/")
async def create_sender(
    req: SenderCreateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from cryptography.fernet import Fernet
    from app.config import settings
    key = settings.SMTP_ENCRYPTION_KEY
    if not key:
        raise HTTPException(status_code=500, detail="SMTP_ENCRYPTION_KEY not configured. Contact admin.")
    f = Fernet(key.encode() if isinstance(key, str) else key)
    encrypted = f.encrypt(req.smtp_password.encode()).decode()

    imap_encrypted = None
    if req.imap_password:
        imap_encrypted = f.encrypt(req.imap_password.encode()).decode()

    # Auto-detect provider and apply smart defaults
    preset = get_provider_preset(req.smtp_host, req.email)
    sending_config = get_sending_config(req.smtp_host, req.email)

    # Use provider daily_limit if user didn't explicitly set one (kept default 50)
    daily_limit = req.daily_limit if req.daily_limit != 50 else preset["daily_limit"]

    domain = req.email.split("@")[1] if "@" in req.email else req.email

    sender = SenderIdentity(
        client_id=user.client_id,
        email=req.email,
        display_name=req.display_name or "",
        domain=domain,
        smtp_host=req.smtp_host,
        smtp_port=req.smtp_port,
        smtp_username=req.smtp_username,
        smtp_password_encrypted=encrypted,
        smtp_encryption=req.smtp_encryption,
        daily_limit=daily_limit,
        stats={"sending_config": sending_config},
        imap_host=req.imap_host,
        imap_port=req.imap_port,
        imap_username=req.imap_username or req.smtp_username,
        imap_password_encrypted=imap_encrypted or encrypted,  # fallback to SMTP password
        imap_enabled=req.imap_enabled,
        created_by=user.id,
    )
    db.add(sender)
    await db.flush()

    logger.info(f"Created sender {req.email}: provider={preset['provider']}, daily_limit={daily_limit}")
    return _to_dict(sender)


@router.delete("/{sender_id}")
async def delete_sender(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    sender = await _get_sender(db, sender_id, user.client_id)
    await db.delete(sender)
    return {"status": "deleted"}


class SenderUpdateRequest(BaseModel):
    """Update SMTP credentials for an existing sender."""
    display_name: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_encryption: Optional[str] = None
    daily_limit: Optional[int] = None
    is_active: Optional[bool] = None


@router.patch("/{sender_id}")
async def update_sender(
    sender_id: UUID,
    req: SenderUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update sender credentials and settings."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if req.display_name is not None:
        sender.display_name = req.display_name
    if req.smtp_host is not None:
        sender.smtp_host = req.smtp_host
    if req.smtp_port is not None:
        sender.smtp_port = req.smtp_port
    if req.smtp_username is not None:
        sender.smtp_username = req.smtp_username
    if req.smtp_encryption is not None:
        sender.smtp_encryption = req.smtp_encryption
    if req.daily_limit is not None:
        sender.daily_limit = req.daily_limit
    if req.is_active is not None:
        sender.is_active = req.is_active

    # Re-encrypt password with current key
    if req.smtp_password is not None:
        from cryptography.fernet import Fernet
        from app.config import settings
        key = settings.SMTP_ENCRYPTION_KEY
        if not key:
            raise HTTPException(status_code=500, detail="SMTP_ENCRYPTION_KEY not configured")
        f = Fernet(key.encode() if isinstance(key, str) else key)
        sender.smtp_password_encrypted = f.encrypt(req.smtp_password.encode()).decode()
        sender.smtp_status = "connected"  # Assume connected after password update
        logger.info(f"Re-encrypted SMTP password for {sender.email}")

    await db.flush()
    logger.info(f"Updated sender {sender.email}: host={sender.smtp_host}, port={sender.smtp_port}")
    return _to_dict(sender)


@router.patch("/{sender_id}/reactivate")
async def reactivate_sender(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Re-activate a sender that was auto-disabled due to an SMTP auth failure."""
    sender = await _get_sender(db, sender_id, user.client_id)
    sender.is_active = True
    await db.flush()
    logger.info(f"Sender {sender.email} reactivated by client {str(user.client_id)[:8]}")
    return {"status": "reactivated", "sender_id": str(sender_id), "email": sender.email}


@router.post("/{sender_id}/verify-credentials")
async def verify_credentials(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test SMTP connection and update smtp_status."""
    import smtplib
    sender = await _get_sender(db, sender_id, user.client_id)

    try:
        password = _decrypt_password(sender.smtp_password_encrypted)
    except Exception as e:
        sender.smtp_status = "disconnected"
        await db.flush()
        return {"success": False, "status": "disconnected", "message": f"Cannot decrypt password: {e}"}

    try:
        host = sender.smtp_host
        port = sender.smtp_port or 587
        username = sender.smtp_username
        encryption = sender.smtp_encryption or "tls"

        if encryption == "ssl":
            srv = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            srv = smtplib.SMTP(host, port, timeout=15)
            if encryption == "tls":
                srv.starttls()

        srv.login(username, password)
        srv.quit()

        sender.smtp_status = "connected"
        await db.flush()
        logger.info(f"SMTP verification passed for {sender.email}")
        return {"success": True, "status": "connected", "message": "SMTP connection verified!"}

    except smtplib.SMTPAuthenticationError as e:
        sender.smtp_status = "disconnected"
        await db.flush()
        return {"success": False, "status": "disconnected", "message": f"Authentication failed: {e}"}
    except Exception as e:
        sender.smtp_status = "disconnected"
        await db.flush()
        logger.warning(f"SMTP verification failed for {sender.email}: {e}")
        return {"success": False, "status": "disconnected", "message": str(e)}


class ImapUpdateRequest(BaseModel):
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    imap_username: Optional[str] = None
    imap_password: Optional[str] = None
    imap_enabled: Optional[bool] = None

@router.patch("/{sender_id}/imap")
async def update_imap_config(
    sender_id: UUID,
    req: ImapUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update IMAP inbound configuration for a sender."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if req.imap_host is not None:
        sender.imap_host = req.imap_host
    if req.imap_port is not None:
        sender.imap_port = req.imap_port
    if req.imap_username is not None:
        sender.imap_username = req.imap_username
    if req.imap_password is not None:
        from cryptography.fernet import Fernet
        from app.config import settings
        key = settings.SMTP_ENCRYPTION_KEY or ""
        f_obj = Fernet(key.encode() if isinstance(key, str) else key)
        sender.imap_password_encrypted = f_obj.encrypt(req.imap_password.encode()).decode()
    if req.imap_enabled is not None:
        sender.imap_enabled = req.imap_enabled

    await db.flush()
    logger.info(f"Updated IMAP config for {sender.email}: host={sender.imap_host}, enabled={sender.imap_enabled}")
    return _to_dict(sender)


@router.post("/{sender_id}/test-imap")
async def test_imap(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test IMAP connection for a sender."""
    import imaplib
    sender = await _get_sender(db, sender_id, user.client_id)

    if not sender.imap_host:
        return {"success": False, "message": "IMAP host not configured"}

    try:
        password = _decrypt_password(sender.imap_password_encrypted or sender.smtp_password_encrypted)
    except Exception as e:
        return {"success": False, "message": f"Cannot decrypt password: {e}"}

    try:
        conn = imaplib.IMAP4_SSL(sender.imap_host, sender.imap_port or 993, timeout=15)
        conn.login(sender.imap_username or sender.smtp_username, password)
        status, mailbox_list = conn.list()
        conn.select('INBOX')
        status, messages = conn.search(None, 'ALL')
        total = len(messages[0].split()) if messages[0] else 0
        conn.logout()

        logger.info(f"IMAP test passed for {sender.email}: {total} messages in inbox")
        return {
            "success": True,
            "message": f"IMAP connected! Found {total} messages in inbox.",
            "total_messages": total,
        }
    except imaplib.IMAP4.error as e:
        return {"success": False, "message": f"IMAP authentication failed: {e}"}
    except Exception as e:
        logger.warning(f"IMAP test error for {sender.email}: {e}")
        return {"success": False, "message": str(e)}


# ── Test SMTP ──

@router.post("/{sender_id}/test-smtp")
async def test_smtp(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test SMTP connection and send a test email to the sender's own address."""
    sender = await _get_sender(db, sender_id, user.client_id)

    try:
        password = _decrypt_password(sender.smtp_password_encrypted)
    except Exception as e:
        return {"success": False, "message": f"Cannot decrypt password: {e}"}

    try:
        # Connect to SMTP
        if sender.smtp_encryption == "ssl":
            server = smtplib.SMTP_SSL(sender.smtp_host, sender.smtp_port, timeout=15)
        else:
            server = smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=15)
            server.ehlo()
            if sender.smtp_encryption == "tls":
                server.starttls()
                server.ehlo()

        # Login
        server.login(sender.smtp_username, password)

        # Send test email
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "✅ GTMR — SMTP Test Successful"
        msg["From"] = f"{sender.display_name or 'GTMR'} <{sender.email}>"
        msg["To"] = sender.email

        html = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 520px; margin: 0 auto; padding: 32px;">
          <div style="background: linear-gradient(135deg, #6366f1, #8b5cf6); border-radius: 12px; padding: 32px; color: white; text-align: center; margin-bottom: 24px;">
            <h1 style="margin: 0 0 8px; font-size: 24px;">✅ SMTP Connected</h1>
            <p style="margin: 0; opacity: 0.9; font-size: 14px;">Your email is configured correctly</p>
          </div>
          <div style="background: #f8fafc; border-radius: 10px; padding: 20px; font-size: 13px; color: #475569;">
            <p><strong>Sender:</strong> {sender.email}</p>
            <p><strong>SMTP Host:</strong> {sender.smtp_host}:{sender.smtp_port}</p>
            <p><strong>Encryption:</strong> {sender.smtp_encryption.upper()}</p>
            <p><strong>Tested at:</strong> {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</p>
          </div>
          <p style="text-align: center; color: #94a3b8; font-size: 11px; margin-top: 20px;">Sent by GTMR Email Platform</p>
        </div>
        """
        msg.attach(MIMEText(html, "html"))
        server.send_message(msg)
        server.quit()

        # Mark as verified
        sender.is_verified = True
        await db.flush()

        logger.info(f"SMTP test passed for {sender.email}")
        return {"success": True, "message": f"Test email sent to {sender.email}"}

    except smtplib.SMTPAuthenticationError as e:
        logger.warning(f"SMTP auth failed for {sender.email}: {e}")
        return {"success": False, "message": f"Authentication failed — check username and password. {e.smtp_error.decode() if hasattr(e, 'smtp_error') else str(e)}"}
    except smtplib.SMTPConnectError as e:
        return {"success": False, "message": f"Cannot connect to {sender.smtp_host}:{sender.smtp_port} — {e}"}
    except Exception as e:
        logger.warning(f"SMTP test error for {sender.email}: {e}")
        return {"success": False, "message": str(e)}


# ── Send Test Email to Custom Recipient ──

class SendTestRequest(BaseModel):
    to: str
    subject: str = "🧪 GTMR — Test Email"
    body: str = ""

@router.post("/{sender_id}/send-test")
async def send_test_email(
    sender_id: UUID,
    payload: SendTestRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Send a test email to a custom recipient address."""
    sender = await _get_sender(db, sender_id, user.client_id)

    try:
        password = _decrypt_password(sender.smtp_password_encrypted)
    except Exception as e:
        return {"success": False, "message": f"Cannot decrypt password: {e}"}

    try:
        # Connect to SMTP
        if sender.smtp_encryption == "ssl":
            server = smtplib.SMTP_SSL(sender.smtp_host, sender.smtp_port, timeout=15)
        else:
            server = smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=15)
            server.ehlo()
            if sender.smtp_encryption == "tls":
                server.starttls()
                server.ehlo()

        server.login(sender.smtp_username, password)

        # Build email
        msg = MIMEMultipart("alternative")
        msg["Subject"] = payload.subject
        msg["From"] = f"{sender.display_name or 'GTMR'} <{sender.email}>"
        msg["To"] = payload.to

        custom_body = payload.body.strip() if payload.body else ""
        html = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 520px; margin: 0 auto; padding: 32px;">
          <div style="background: linear-gradient(135deg, #0f172a, #1e293b); border-radius: 12px; padding: 32px; color: white; text-align: center; margin-bottom: 24px;">
            <h1 style="margin: 0 0 8px; font-size: 24px;">🧪 Test Email</h1>
            <p style="margin: 0; opacity: 0.85; font-size: 14px;">This is a test email from GTMR</p>
          </div>
          {"<div style='background: #f8fafc; border-radius: 10px; padding: 20px; font-size: 14px; color: #334155; line-height: 1.6; margin-bottom: 20px; white-space: pre-wrap;'>" + custom_body + "</div>" if custom_body else ""}
          <div style="background: #f8fafc; border-radius: 10px; padding: 20px; font-size: 13px; color: #475569;">
            <p><strong>From:</strong> {sender.email}</p>
            <p><strong>To:</strong> {payload.to}</p>
            <p><strong>SMTP Host:</strong> {sender.smtp_host}:{sender.smtp_port}</p>
            <p><strong>Sent at:</strong> {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</p>
          </div>
          <p style="text-align: center; color: #94a3b8; font-size: 11px; margin-top: 20px;">Sent by GTMR Email Platform</p>
        </div>
        """
        msg.attach(MIMEText(html, "html"))
        server.send_message(msg)
        server.quit()

        logger.info(f"Test email sent from {sender.email} to {payload.to}")
        return {"success": True, "message": f"Test email sent to {payload.to}"}

    except smtplib.SMTPAuthenticationError as e:
        return {"success": False, "message": f"Authentication failed — {e.smtp_error.decode() if hasattr(e, 'smtp_error') else str(e)}"}
    except smtplib.SMTPRecipientsRefused as e:
        return {"success": False, "message": f"Recipient refused — {payload.to}"}
    except Exception as e:
        logger.warning(f"Send test error from {sender.email} to {payload.to}: {e}")
        return {"success": False, "message": str(e)}


# ── DNS Verification ──

@router.post("/{sender_id}/verify-dns")
async def verify_dns(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Check SPF, DKIM, and DMARC DNS records for the sender's domain."""
    import dns.resolver
    sender = await _get_sender(db, sender_id, user.client_id)
    domain = sender.email.split("@")[-1]
    records = {}

    # SPF
    try:
        answers = dns.resolver.resolve(domain, "TXT")
        spf = [str(r) for r in answers if "v=spf1" in str(r)]
        records["spf"] = {"found": bool(spf), "value": spf[0] if spf else None}
    except Exception:
        records["spf"] = {"found": False, "value": None}

    # DMARC
    try:
        answers = dns.resolver.resolve(f"_dmarc.{domain}", "TXT")
        dmarc = [str(r) for r in answers if "v=DMARC1" in str(r)]
        records["dmarc"] = {"found": bool(dmarc), "value": dmarc[0] if dmarc else None}
    except Exception:
        records["dmarc"] = {"found": False, "value": None}

    # DKIM (check common selectors)
    dkim_found = False
    for selector in ["google", "default", "selector1", "selector2", "k1"]:
        try:
            answers = dns.resolver.resolve(f"{selector}._domainkey.{domain}", "TXT")
            if answers:
                records["dkim"] = {"found": True, "selector": selector, "value": str(answers[0])[:100]}
                dkim_found = True
                break
        except Exception:
            continue
    if not dkim_found:
        records["dkim"] = {"found": False, "selector": None, "value": None}

    # MX
    try:
        answers = dns.resolver.resolve(domain, "MX")
        mx_list = [str(r.exchange).rstrip('.') for r in answers]
        records["mx"] = {"found": bool(mx_list), "servers": mx_list[:5]}
    except Exception:
        records["mx"] = {"found": False, "servers": []}

    # Update sender
    all_passed = records["spf"]["found"] and records["dmarc"]["found"]
    sender.dns_records = records
    if all_passed:
        sender.is_verified = True
    await db.flush()

    return {
        "domain": domain,
        "records": records,
        "is_verified": all_passed,
        "summary": f"{'✅' if records['spf']['found'] else '❌'} SPF | {'✅' if records['dkim']['found'] else '⚠️'} DKIM | {'✅' if records['dmarc']['found'] else '❌'} DMARC | {'✅' if records['mx']['found'] else '❌'} MX",
    }


# ── Warmup ──

# Legacy warmup schedules (kept as fallback)
# New senders use provider-aware schedules from provider_presets.py
WARMUP_SCHEDULES = {
    "conservative": {
        1: 2, 2: 2, 3: 3, 4: 3, 5: 5, 6: 5, 7: 7,
        8: 7, 9: 10, 10: 10, 11: 12, 12: 12, 13: 15, 14: 15,
        15: 18, 16: 18, 17: 22, 18: 22, 19: 25, 20: 25,
        21: 30, 22: 30, 23: 35, 24: 35, 25: 40, 26: 40, 27: 45, 28: 50,
    },
    "moderate": {
        1: 5, 2: 5, 3: 8, 4: 8, 5: 12, 6: 12, 7: 16,
        8: 20, 9: 25, 10: 30, 11: 35, 12: 40, 13: 45, 14: 50,
    },
    "aggressive": {
        1: 10, 2: 15, 3: 20, 4: 25, 5: 30, 6: 40, 7: 50,
    },
}


@router.post("/{sender_id}/warmup/start")
async def start_warmup(
    sender_id: UUID,
    req: WarmupStartRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Start the autonomous email warmup process for a sender."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if sender.warm_up_status in ("active", "warming"):
        raise HTTPException(400, "Warmup is already active")

    # Use provider-aware warm-up schedule if provider is known
    provider = (sender.stats or {}).get("sending_config", {}).get("provider", "custom")
    schedule = get_warmup_schedule(provider, req.strategy)
    if not schedule:
        schedule = WARMUP_SCHEDULES.get(req.strategy, WARMUP_SCHEDULES["conservative"])
    total_days = max(schedule.keys())

    sender.warm_up_status = "active"
    sender.warm_up_day = 1
    sender.warmup_mode = req.mode or "peer_pool"
    sender.warmup_strategy = req.strategy or "conservative"
    sender.warmup_target_limit = max(10, req.target_limit or 50)
    sender.warmup_reply_rate = min(100, max(10, req.reply_rate or 40))
    sender.is_warmup_pool_enabled = True
    sender.daily_limit = schedule.get(1, 2)
    sender.stats = {
        **(sender.stats or {}),
        "warmup_strategy": req.strategy,
        "warmup_started_at": datetime.now(timezone.utc).isoformat(),
        "warmup_total_days": total_days,
        "warmup_schedule": schedule,
    }
    await db.flush()

    logger.info(f"Warmup started for {sender.email}: {req.strategy} mode={req.mode} ({total_days} days)")
    return {
        "status": "active",
        "mode": sender.warmup_mode,
        "strategy": req.strategy,
        "day": 1,
        "total_days": total_days,
        "target_limit": sender.warmup_target_limit,
        "today_limit": schedule.get(1, 2),
        "message": f"Warmup started! Day 1/{total_days} — limit: {schedule.get(1, 2)} emails/day. Will gradually increase to {sender.warmup_target_limit} emails/day.",
    }


@router.post("/{sender_id}/warmup/pause")
async def pause_warmup(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Pause the warmup process."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if sender.warm_up_status not in ("active", "warming"):
        raise HTTPException(400, "Warmup is not active")

    sender.warm_up_status = "paused"
    sender.stats = {
        **(sender.stats or {}),
        "warmup_paused_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.flush()

    return {"status": "paused", "day": sender.warm_up_day, "message": "Warmup paused. Resume to continue."}


@router.post("/{sender_id}/warmup/resume")
async def resume_warmup(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resume a paused warmup."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if sender.warm_up_status != "paused":
        raise HTTPException(400, "Warmup is not paused")

    schedule = (sender.stats or {}).get("warmup_schedule", WARMUP_SCHEDULES["conservative"])
    day = sender.warm_up_day or 1
    daily_limit = schedule.get(str(day), schedule.get(day, 2))

    sender.warm_up_status = "active"
    sender.daily_limit = daily_limit
    await db.flush()

    return {"status": "active", "day": day, "today_limit": daily_limit}


@router.get("/{sender_id}/warmup/stats")
async def get_warmup_stats(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get live warmup statistics, ramp curve, and delivery metrics."""
    sender = await _get_sender(db, sender_id, user.client_id)
    provider = (sender.stats or {}).get("sending_config", {}).get("provider", "custom")
    strategy = sender.warmup_strategy or (sender.stats or {}).get("warmup_strategy", "conservative")
    schedule = get_warmup_schedule(provider, strategy)
    if not schedule:
        schedule = WARMUP_SCHEDULES.get(strategy, WARMUP_SCHEDULES["conservative"])

    total_days = max(schedule.keys()) if schedule else 28
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    # Count synthetic and real sends today
    from app.models.warmup_pool_message import WarmupPoolMessage
    wu_sent_res = await db.execute(
        select(func.count()).where(
            WarmupPoolMessage.sender_id == sender.id,
            WarmupPoolMessage.sent_at >= today_start,
        )
    )
    warmup_sent_today = wu_sent_res.scalar() or 0

    # Count total warmup emails ever sent
    wu_total_res = await db.execute(
        select(func.count()).where(WarmupPoolMessage.sender_id == sender.id)
    )
    total_warmup_sent = wu_total_res.scalar() or 0

    # Count replies received
    replies_res = await db.execute(
        select(func.count()).where(
            WarmupPoolMessage.sender_id == sender.id,
            WarmupPoolMessage.status == "replied",
        )
    )
    total_replies = replies_res.scalar() or 0

    return {
        "sender_id": str(sender.id),
        "email": sender.email,
        "warm_up_status": sender.warm_up_status,
        "warm_up_day": sender.warm_up_day or 0,
        "total_days": total_days,
        "warmup_mode": getattr(sender, "warmup_mode", "peer_pool"),
        "warmup_strategy": strategy,
        "warmup_target_limit": getattr(sender, "warmup_target_limit", 50),
        "warmup_reply_rate": getattr(sender, "warmup_reply_rate", 40),
        "is_warmup_pool_enabled": getattr(sender, "is_warmup_pool_enabled", True),
        "spam_rescued_count": getattr(sender, "spam_rescued_count", 0),
        "daily_limit": sender.daily_limit,
        "warmup_sent_today": warmup_sent_today,
        "total_warmup_sent": total_warmup_sent,
        "total_replies": total_replies,
        "health_score": getattr(sender, "health_score", 100),
        "schedule": schedule,
    }


@router.get("/{sender_id}/warmup/logs")
async def get_warmup_logs(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return historical daily progression logs for charts and reports."""
    sender = await _get_sender(db, sender_id, user.client_id)
    result = await db.execute(
        select(WarmUpLog)
        .where(WarmUpLog.sender_id == sender.id, WarmUpLog.client_id == user.client_id)
        .order_by(WarmUpLog.date.desc().nullslast(), WarmUpLog.day_number.desc())
        .limit(30)
    )
    logs = []
    for l in result.scalars().all():
        logs.append({
            "id": str(l.id),
            "date": l.date.isoformat() if l.date else None,
            "day_number": l.day_number,
            "emails_sent": l.emails_sent,
            "emails_allowed": l.emails_allowed,
            "bounces": l.bounces,
            "opens": l.opens,
            "spam_rescued_count": getattr(l, "spam_rescued_count", 0),
            "replies_sent": getattr(l, "replies_sent", 0),
            "health_score": getattr(l, "health_score", 100),
            "decision": getattr(l, "decision", "advance"),
            "status": l.status,
        })
    return {"logs": logs, "sender_id": str(sender.id)}


@router.patch("/{sender_id}/warmup/settings")
async def update_warmup_settings(
    sender_id: UUID,
    req: WarmupSettingsUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update sender warmup settings (target limit, strategy, reply rate, pool toggle)."""
    sender = await _get_sender(db, sender_id, user.client_id)

    if req.target_limit is not None:
        sender.warmup_target_limit = max(10, req.target_limit)
    if req.strategy is not None:
        sender.warmup_strategy = req.strategy
        provider = (sender.stats or {}).get("sending_config", {}).get("provider", "custom")
        schedule = get_warmup_schedule(provider, req.strategy)
        sender.stats = {**(sender.stats or {}), "warmup_schedule": schedule, "warmup_strategy": req.strategy}
    if req.reply_rate is not None:
        sender.warmup_reply_rate = min(100, max(10, req.reply_rate))
    if req.is_warmup_pool_enabled is not None:
        sender.is_warmup_pool_enabled = req.is_warmup_pool_enabled
    if req.mode is not None:
        sender.warmup_mode = req.mode

    await db.flush()
    return {
        "status": "updated",
        "sender_id": str(sender.id),
        "target_limit": sender.warmup_target_limit,
        "strategy": sender.warmup_strategy,
        "reply_rate": sender.warmup_reply_rate,
        "is_warmup_pool_enabled": sender.is_warmup_pool_enabled,
        "mode": sender.warmup_mode,
    }


@router.post("/{sender_id}/warmup/advance-test")
async def advance_warmup_test(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test trigger: manually evaluate deliverability and advance day progression."""
    sender = await _get_sender(db, sender_id, user.client_id)
    from app.services.warmup_service import WarmupService
    today = datetime.now(timezone.utc).date()
    res = await WarmupService._evaluate_sender_day(db, sender, today)
    await db.commit()
    return {"status": "evaluated", "result": res}


@router.post("/{sender_id}/warmup/dispatch-test")
async def dispatch_warmup_test(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test trigger: manually dispatch a single synthetic P2P warmup email."""
    sender = await _get_sender(db, sender_id, user.client_id)
    from app.services.warmup_service import WarmupService
    # Find another sender
    other = (await db.execute(
        select(SenderIdentity).where(
            SenderIdentity.id != sender.id,
            SenderIdentity.is_active == True,
            SenderIdentity.is_verified == True,
        ).limit(1)
    )).scalar_one_or_none()
    if not other:
        raise HTTPException(400, "Need at least 2 active senders in system to test P2P warmup dispatch")

    success = await WarmupService._dispatch_single_warmup(db, sender, other)
    await db.commit()
    return {"status": "sent" if success else "failed", "from": sender.email, "to": other.email}


@router.post("/{sender_id}/warmup/imap-scan-test")
async def imap_scan_test(
    sender_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test trigger: manually execute IMAP scan, spam rescue, and auto-reply for this sender."""
    sender = await _get_sender(db, sender_id, user.client_id)
    from app.services.warmup_service import WarmupService
    rescued, opened, replied = await WarmupService._scan_sender_inbox(db, sender)
    await db.commit()
    return {
        "status": "completed",
        "sender": sender.email,
        "opened_count": opened,
        "rescued_count": rescued,
        "replied_count": replied,
    }


# ── Provider Presets & Backfill ──

@router.get("/presets")
async def list_presets():
    """List all known provider presets and their default rate limits."""
    presets = []
    for key, preset in PROVIDER_PRESETS.items():
        presets.append({"provider": key, **preset})
    presets.append({"provider": "custom", **DEFAULT_PRESET})
    return {"presets": presets}


@router.get("/detect-provider")
async def detect_provider_endpoint(smtp_host: str, email: str = ""):
    """Detect provider from SMTP host and return recommended settings."""
    preset = get_provider_preset(smtp_host, email)
    return preset


@router.post("/backfill-provider-defaults")
async def backfill_provider_defaults(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Backfill provider defaults for all existing senders that don't have
    sending_config set. Updates daily_limit and stores provider config.
    """
    result = await db.execute(
        select(SenderIdentity).where(SenderIdentity.client_id == user.client_id)
    )
    senders = result.scalars().all()
    updated = []

    for sender in senders:
        stats = sender.stats or {}
        # Skip if already has sending_config
        if stats.get("sending_config", {}).get("provider"):
            continue

        preset = get_provider_preset(sender.smtp_host, sender.email)
        sending_config = get_sending_config(sender.smtp_host, sender.email)

        # Update daily_limit only if it's still the old default (50)
        if sender.daily_limit == 50:
            sender.daily_limit = preset["daily_limit"]

        sender.stats = {**stats, "sending_config": sending_config}
        updated.append({
            "email": sender.email,
            "provider": preset["provider"],
            "daily_limit": sender.daily_limit,
            "hourly_limit": preset["hourly_limit"],
            "min_delay_seconds": preset["min_delay_seconds"],
        })

    if updated:
        await db.flush()

    return {
        "updated": len(updated),
        "senders": updated,
        "message": f"Updated {len(updated)} senders with provider-aware defaults",
    }


def _to_dict(s: SenderIdentity) -> dict:
    stats = s.stats or {}
    sending_config = stats.get("sending_config", {})
    return {
        "id": str(s.id),
        "email": s.email,
        "display_name": s.display_name,
        "domain": s.domain or (s.email.split("@")[1].lower() if "@" in s.email else ""),
        "smtp_host": s.smtp_host,
        "smtp_port": s.smtp_port,
        "smtp_username": s.smtp_username,
        "smtp_encryption": s.smtp_encryption,
        "smtp_status": getattr(s, 'smtp_status', 'unknown'),
        "is_verified": s.is_verified,
        "is_active": s.is_active,
        "daily_limit": s.daily_limit,
        "health_score": getattr(s, 'health_score', 100),
        "last_used_at": s.last_used_at.isoformat() if getattr(s, 'last_used_at', None) else None,
        "hourly_limit": sending_config.get("hourly_limit"),
        "min_delay_seconds": sending_config.get("min_delay_seconds"),
        "provider": sending_config.get("provider"),
        "provider_name": sending_config.get("provider_name"),
        "warm_up_status": s.warm_up_status,
        "warm_up_day": s.warm_up_day,
        "warmup_mode": getattr(s, "warmup_mode", "peer_pool"),
        "warmup_target_limit": getattr(s, "warmup_target_limit", 50),
        "warmup_strategy": getattr(s, "warmup_strategy", "conservative"),
        "warmup_reply_rate": getattr(s, "warmup_reply_rate", 40),
        "is_warmup_pool_enabled": getattr(s, "is_warmup_pool_enabled", True),
        "spam_rescued_count": getattr(s, "spam_rescued_count", 0),
        "dns_records": s.dns_records,
        "stats": s.stats,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "created_by": str(s.created_by) if s.created_by else None,
        "imap_host": s.imap_host,
        "imap_port": s.imap_port,
        "imap_enabled": s.imap_enabled,
    }


# ── Campaign Sender Assignment ────────────────────────────────────────────────

class AssignSenderRequest(BaseModel):
    project_id: str
    sender_id: str
    is_primary: bool = False
    is_active: bool = True
    rotation_weight: int = 1

class AssignBatchRequest(BaseModel):
    project_id: str
    sender_ids: List[str]

class UpdateCampaignSenderRequest(BaseModel):
    is_primary: Optional[bool] = None
    is_active: Optional[bool] = None
    rotation_weight: Optional[int] = None

class UnassignSenderRequest(BaseModel):
    project_id: str
    sender_id: str


@router.post("/assign")
async def assign_sender_to_campaign(
    req: AssignSenderRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Assign an existing sender identity to a campaign."""
    import uuid as _uuid
    pid = _uuid.UUID(req.project_id)
    sid = _uuid.UUID(req.sender_id)

    # Verify sender belongs to this client
    await _get_sender(db, sid, user.client_id)

    # Check if already assigned
    existing = (await db.execute(
        select(CampaignSender).where(
            CampaignSender.project_id == pid,
            CampaignSender.sender_id == sid,
            CampaignSender.client_id == user.client_id,
        )
    )).scalar_one_or_none()

    if existing:
        existing.is_active = req.is_active
        existing.rotation_weight = req.rotation_weight
        if req.is_primary:
            # Unset existing primary
            p_res = await db.execute(
                select(CampaignSender).where(
                    CampaignSender.project_id == pid,
                    CampaignSender.client_id == user.client_id,
                    CampaignSender.is_primary == True,
                )
            )
            for cs in p_res.scalars().all():
                cs.is_primary = False
            existing.is_primary = True
        await db.flush()
        return {"status": "updated", "project_id": req.project_id, "sender_id": req.sender_id, "is_active": existing.is_active, "is_primary": existing.is_primary}

    # If marking as primary, unset existing primary for this campaign
    if req.is_primary:
        result = await db.execute(
            select(CampaignSender).where(
                CampaignSender.project_id == pid,
                CampaignSender.client_id == user.client_id,
                CampaignSender.is_primary == True,
            )
        )
        for cs in result.scalars().all():
            cs.is_primary = False

    cs = CampaignSender(
        project_id=pid,
        sender_id=sid,
        client_id=user.client_id,
        is_primary=req.is_primary,
        is_active=req.is_active,
        rotation_weight=req.rotation_weight,
    )
    db.add(cs)
    await db.flush()
    return {"status": "assigned", "project_id": req.project_id, "sender_id": req.sender_id, "is_primary": req.is_primary, "is_active": req.is_active}


@router.post("/assign-batch")
async def assign_batch_senders(
    req: AssignBatchRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Assign multiple senders to a campaign at once for rotation."""
    import uuid as _uuid
    pid = _uuid.UUID(req.project_id)
    assigned_count = 0

    for sid_str in req.sender_ids:
        try:
            sid = _uuid.UUID(sid_str)
            # Check ownership
            sender = (await db.execute(
                select(SenderIdentity).where(
                    SenderIdentity.id == sid,
                    SenderIdentity.client_id == user.client_id,
                )
            )).scalar_one_or_none()
            if not sender:
                continue

            existing = (await db.execute(
                select(CampaignSender).where(
                    CampaignSender.project_id == pid,
                    CampaignSender.sender_id == sid,
                    CampaignSender.client_id == user.client_id,
                )
            )).scalar_one_or_none()
            if not existing:
                cs = CampaignSender(
                    project_id=pid,
                    sender_id=sid,
                    client_id=user.client_id,
                    is_primary=(assigned_count == 0),
                    is_active=True,
                    rotation_weight=1,
                )
                db.add(cs)
                assigned_count += 1
            else:
                existing.is_active = True
                assigned_count += 1
        except Exception as e:
            logger.warning(f"Failed to assign sender {sid_str}: {e}")

    await db.flush()
    return {"status": "ok", "assigned_count": assigned_count, "project_id": req.project_id}


@router.patch("/campaign/{project_id}/senders/{sender_id}")
async def update_campaign_sender(
    project_id: UUID,
    sender_id: UUID,
    req: UpdateCampaignSenderRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update campaign sender settings (toggle rotation active, weight, primary)."""
    cs = (await db.execute(
        select(CampaignSender).where(
            CampaignSender.project_id == project_id,
            CampaignSender.sender_id == sender_id,
            CampaignSender.client_id == user.client_id,
        )
    )).scalar_one_or_none()

    if not cs:
        raise HTTPException(404, "Assignment not found")

    if req.is_active is not None:
        cs.is_active = req.is_active
    if req.rotation_weight is not None:
        cs.rotation_weight = max(1, req.rotation_weight)
    if req.is_primary is True:
        # Unset others
        all_p = await db.execute(
            select(CampaignSender).where(
                CampaignSender.project_id == project_id,
                CampaignSender.client_id == user.client_id,
            )
        )
        for other in all_p.scalars().all():
            other.is_primary = False
        cs.is_primary = True

    await db.flush()
    return {
        "status": "updated",
        "project_id": str(project_id),
        "sender_id": str(sender_id),
        "is_active": cs.is_active,
        "is_primary": cs.is_primary,
        "rotation_weight": cs.rotation_weight,
    }


@router.post("/unassign")
async def unassign_sender_from_campaign(
    req: UnassignSenderRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Remove a sender assignment from a campaign."""
    import uuid as _uuid
    result = await db.execute(
        select(CampaignSender).where(
            CampaignSender.project_id == _uuid.UUID(req.project_id),
            CampaignSender.sender_id == _uuid.UUID(req.sender_id),
            CampaignSender.client_id == user.client_id,
        )
    )
    cs = result.scalar_one_or_none()
    if not cs:
        raise HTTPException(404, "Assignment not found")
    await db.delete(cs)
    return {"status": "unassigned", "project_id": req.project_id, "sender_id": req.sender_id}


@router.get("/campaign/{project_id}")
async def list_campaign_senders(
    project_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all senders assigned to a specific campaign, including assignment metadata and rotation status."""
    result = await db.execute(
        select(SenderIdentity, CampaignSender.is_primary, CampaignSender.is_active, CampaignSender.rotation_weight, CampaignSender.last_assigned_at)
        .join(CampaignSender, CampaignSender.sender_id == SenderIdentity.id)
        .where(
            CampaignSender.project_id == project_id,
            CampaignSender.client_id == user.client_id,
        )
    )
    senders = []
    for sender, is_primary, is_active, rot_weight, last_assigned in result.all():
        d = _to_dict(sender)
        d["is_primary"] = is_primary
        d["is_active_in_campaign"] = is_active
        d["rotation_weight"] = rot_weight or 1
        d["last_assigned_at"] = last_assigned.isoformat() if last_assigned else None
        d["assigned_to_campaign"] = True
        senders.append(d)
    return {"senders": senders, "project_id": project_id}


@router.get("/campaign/{project_id}/rotation-stats")
async def get_campaign_rotation_stats(
    project_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return live domain-balanced rotation statistics and capacity metrics for a campaign."""
    from app.services.email_rotation_service import EmailRotationService
    return await EmailRotationService.get_campaign_rotation_stats(db, project_id, user.client_id)
