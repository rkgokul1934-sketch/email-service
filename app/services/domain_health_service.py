"""
GTMR Email Service - Domain Health & DNSBL Blacklist Scanner
Checks SPF, DKIM, DMARC, MX records, queries domain/IP DNSBL blacklists,
aggregates 24h bounce/complaint rates, and persists DomainHealthSnapshot rows.
"""
import asyncio
import ipaddress
import logging
import re
import socket
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

import dns.resolver
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionFactory
from app.models.domain_health import DomainHealthSnapshot
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.sender_identity import SenderIdentity

logger = logging.getLogger(__name__)

DKIM_SELECTORS = ["google", "default", "selector1", "selector2", "k1", "s1", "s2", "mail"]

# Domain-based DNSBL zones
DOMAIN_DNSBLS = [
    "dbl.spamhaus.org",
    "multi.surbl.org",
]

# IPv4-based DNSBL zones (queried with reversed IP)
IP_DNSBLS = [
    "zen.spamhaus.org",
    "b.barracudacentral.org",
]

# Spamhaus public-resolver block return codes (mean query was rate-limited/blocked by open DNS, NOT listed)
_SPAMHAUS_RESOLVER_ERROR_CODES = {
    "127.255.255.252",
    "127.255.255.254",
    "127.255.255.255",
}


def _new_resolver(timeout: float = 3.0) -> dns.resolver.Resolver:
    resolver = dns.resolver.Resolver()
    resolver.timeout = timeout
    resolver.lifetime = timeout
    return resolver


def _is_public_ipv4(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return ip_obj.version == 4 and not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_reserved
            or ip_obj.is_link_local
            or ip_obj.is_multicast
        )
    except ValueError:
        return False


class DomainHealthService:
    """Periodic and on-demand DNS, DNSBL blacklist, and sender health scanner."""

    _task: Optional[asyncio.Task] = None
    _running: bool = False
    SCAN_INTERVAL_SECONDS: int = 21600  # 6 hours

    @classmethod
    async def start(cls):
        if cls._running:
            return
        cls._running = True
        cls._task = asyncio.create_task(cls._loop())
        logger.info("DomainHealthService background scanner started (6h interval)")

    @classmethod
    async def stop(cls):
        cls._running = False
        if cls._task:
            cls._task.cancel()
            try:
                await cls._task
            except asyncio.CancelledError:
                pass
            cls._task = None
        logger.info("DomainHealthService stopped")

    @classmethod
    async def _loop(cls):
        while cls._running:
            try:
                await asyncio.sleep(cls.SCAN_INTERVAL_SECONDS)
                await cls.scan_all_senders()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"DomainHealthService loop error (non-fatal): {e}")

    @staticmethod
    def _check_dns_sync(domain: str) -> Dict[str, Any]:
        """Synchronously inspect SPF, DMARC, DKIM, and MX DNS records."""
        resolver = _new_resolver(timeout=3.0)
        records: Dict[str, Any] = {}

        # 1. SPF
        try:
            answers = resolver.resolve(domain, "TXT")
            spf = [str(r).strip('"') for r in answers if "v=spf1" in str(r).lower()]
            records["spf"] = {"found": bool(spf), "value": spf[0] if spf else None}
        except Exception:
            records["spf"] = {"found": False, "value": None}

        # 2. DMARC
        dmarc_policy = None
        try:
            answers = resolver.resolve(f"_dmarc.{domain}", "TXT")
            dmarc = [str(r).strip('"') for r in answers if "v=dmarc1" in str(r).lower()]
            if dmarc:
                m = re.search(r"\bp=([a-zA-Z]+)", dmarc[0])
                dmarc_policy = m.group(1).lower() if m else None
            records["dmarc"] = {
                "found": bool(dmarc),
                "policy": dmarc_policy,
                "value": dmarc[0] if dmarc else None,
            }
        except Exception:
            records["dmarc"] = {"found": False, "policy": None, "value": None}

        # 3. DKIM (common selectors)
        dkim_found = False
        for selector in DKIM_SELECTORS:
            try:
                answers = resolver.resolve(f"{selector}._domainkey.{domain}", "TXT")
                if answers:
                    records["dkim"] = {
                        "found": True,
                        "selector": selector,
                        "value": str(answers[0]).strip('"')[:120],
                    }
                    dkim_found = True
                    break
            except Exception:
                continue
        if not dkim_found:
            records["dkim"] = {"found": False, "selector": None, "value": None}

        # 4. MX
        try:
            answers = resolver.resolve(domain, "MX")
            mx_list = [str(r.exchange).rstrip(".") for r in answers]
            records["mx"] = {"found": bool(mx_list), "servers": mx_list[:5]}
        except Exception:
            records["mx"] = {"found": False, "servers": []}

        spf_status = "pass" if records["spf"]["found"] else "fail"
        dkim_status = "pass" if records["dkim"]["found"] else "fail"
        dmarc_status = "pass" if records["dmarc"]["found"] else "fail"

        return {
            "domain": domain,
            "records": records,
            "spf_status": spf_status,
            "dkim_status": dkim_status,
            "dmarc_status": dmarc_status,
            "dmarc_policy": dmarc_policy,
            "mx_found": records["mx"]["found"],
        }

    @staticmethod
    def _check_dnsbl_sync(domain: str, smtp_host: str = "") -> Dict[str, Any]:
        """Synchronously check domain and resolved SMTP IP against DNSBL zones."""
        resolver = _new_resolver(timeout=2.5)
        listed_on: List[Dict[str, str]] = []
        checked_zones: List[str] = []

        # 1. Domain DNSBL checks
        clean_domain = (domain or "").strip().lower().rstrip(".")
        if clean_domain and "." in clean_domain:
            for zone in DOMAIN_DNSBLS:
                query_host = f"{clean_domain}.{zone}"
                checked_zones.append(zone)
                try:
                    answers = resolver.resolve(query_host, "A")
                    ips = [str(r) for r in answers]
                    real_hits = [ip for ip in ips if ip not in _SPAMHAUS_RESOLVER_ERROR_CODES]
                    if real_hits:
                        listed_on.append({"target": clean_domain, "zone": zone, "codes": ",".join(real_hits)})
                except Exception:
                    continue

        # 2. SMTP host IPv4 DNSBL checks
        smtp_ip = None
        if smtp_host:
            try:
                smtp_ip = socket.gethostbyname(smtp_host.strip())
            except Exception:
                smtp_ip = None

        if smtp_ip and _is_public_ipv4(smtp_ip):
            reversed_ip = ".".join(reversed(smtp_ip.split(".")))
            for zone in IP_DNSBLS:
                query_host = f"{reversed_ip}.{zone}"
                checked_zones.append(zone)
                try:
                    answers = resolver.resolve(query_host, "A")
                    ips = [str(r) for r in answers]
                    real_hits = [ip for ip in ips if ip not in _SPAMHAUS_RESOLVER_ERROR_CODES]
                    if real_hits:
                        listed_on.append({"target": smtp_ip, "zone": zone, "codes": ",".join(real_hits)})
                except Exception:
                    continue

        blacklist_status = "blacklisted" if listed_on else "clean"
        return {
            "blacklist_status": blacklist_status,
            "listed_on": listed_on,
            "checked_zones": checked_zones,
            "smtp_ip": smtp_ip,
        }

    @classmethod
    async def check_dns_records(cls, domain: str) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, cls._check_dns_sync, domain)

    @classmethod
    async def check_dnsbl_blacklists(cls, domain: str, smtp_host: str = "") -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, cls._check_dnsbl_sync, domain, smtp_host)

    @classmethod
    async def check_sender_domain(
        cls,
        db: AsyncSession,
        sender: SenderIdentity,
        save_snapshot: bool = True,
    ) -> Dict[str, Any]:
        """Run DNS + DNSBL + 24h delivery health checks for a sender and persist DomainHealthSnapshot."""
        domain = sender.domain or (sender.email.split("@")[-1].lower() if "@" in sender.email else "")

        dns_res, dnsbl_res = await asyncio.gather(
            cls.check_dns_records(domain),
            cls.check_dnsbl_blacklists(domain, sender.smtp_host or ""),
        )

        # Protect already-verified domains from transient local DNS resolver failures
        all_dns_failed = (
            dns_res["spf_status"] != "pass"
            and dns_res["dkim_status"] != "pass"
            and dns_res["dmarc_status"] != "pass"
            and not dns_res["mx_found"]
        )
        prev_records = sender.dns_records if isinstance(sender.dns_records, dict) else {}
        was_verified = bool(sender.is_verified) or bool(
            (prev_records.get("spf") or {}).get("found")
            or (prev_records.get("mx") or {}).get("found")
        )
        if all_dns_failed and was_verified:
            await asyncio.sleep(1.0)
            retry_dns = await cls.check_dns_records(domain)
            retry_all_failed = (
                retry_dns["spf_status"] != "pass"
                and retry_dns["dkim_status"] != "pass"
                and retry_dns["dmarc_status"] != "pass"
                and not retry_dns["mx_found"]
            )
            if not retry_all_failed:
                dns_res = retry_dns
            else:
                logger.warning(
                    f"Transient DNS all-fail for previously verified domain '{domain}' — preserving last verified DNS state"
                )
                prev_spf = prev_records.get("spf") or {}
                prev_dkim = prev_records.get("dkim") or {}
                prev_dmarc = prev_records.get("dmarc") or {}
                prev_mx = prev_records.get("mx") or {}
                dns_res = {
                    "domain": domain,
                    "records": prev_records,
                    "spf_status": "pass" if prev_spf.get("found") else "fail",
                    "dkim_status": "pass" if prev_dkim.get("found") else "missing",
                    "dmarc_status": "pass" if prev_dmarc.get("found") else "fail",
                    "dmarc_policy": prev_dmarc.get("policy"),
                    "mx_found": bool(prev_mx.get("found")),
                }

        # Aggregate 24h delivery stats (respecting breach_reset_at after sender reactivation)
        window_start = datetime.now(timezone.utc) - timedelta(hours=24)
        stats_dict = sender.stats if isinstance(sender.stats, dict) else {}
        reset_str = stats_dict.get("breach_reset_at")
        if reset_str:
            try:
                reset_dt = datetime.fromisoformat(str(reset_str).replace("Z", "+00:00"))
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                if reset_dt > window_start:
                    window_start = reset_dt
            except Exception:
                pass
        total_sent = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "sent",
                EmailSendJob.sent_at >= window_start,
            )
        )).scalar() or 0

        total_bounced = (await db.execute(
            select(func.count()).where(
                EmailSendJob.sender_id == sender.id,
                EmailSendJob.status == "bounced",
                EmailSendJob.sent_at >= window_start,
            )
        )).scalar() or 0

        total_complaints = (await db.execute(
            select(func.count())
            .select_from(EmailTrackingEvent)
            .join(EmailSendJob, EmailTrackingEvent.send_job_id == EmailSendJob.id)
            .where(
                EmailSendJob.sender_id == sender.id,
                EmailTrackingEvent.event_type == "complaint",
                EmailTrackingEvent.created_at >= window_start,
            )
        )).scalar() or 0

        denom = total_sent + total_bounced
        bounce_rate = round((total_bounced / denom) * 100, 2) if denom > 0 else 0.0
        complaint_rate = round((total_complaints / denom) * 100, 2) if denom > 0 else 0.0

        # Compute deterministic 0-100 health score
        score = 100.0
        if dns_res["spf_status"] != "pass":
            score -= 20.0
        if dns_res["dkim_status"] != "pass":
            score -= 20.0
        if dns_res["dmarc_status"] != "pass":
            score -= 10.0
        if not dns_res["mx_found"]:
            score -= 15.0
        if dnsbl_res["blacklist_status"] == "blacklisted":
            score -= 50.0
        if bounce_rate > 5.0:
            score -= 20.0
        elif bounce_rate > 2.0:
            score -= 10.0
        if complaint_rate > 0.1:
            score -= 25.0
        health_score = max(0.0, min(100.0, round(score, 1)))

        # Update sender record
        records = dns_res["records"]
        all_verified = dns_res["spf_status"] == "pass" and dns_res["dmarc_status"] == "pass"
        sender.dns_records = records
        sender.health_score = int(round(health_score))
        if all_verified:
            sender.is_verified = True

        snapshot_id = None
        if save_snapshot:
            snapshot = DomainHealthSnapshot(
                client_id=sender.client_id,
                domain=domain,
                sender_id=sender.id,
                health_score=health_score,
                spf_status=dns_res["spf_status"],
                dkim_status=dns_res["dkim_status"],
                dmarc_status=dns_res["dmarc_status"],
                blacklist_status=dnsbl_res["blacklist_status"],
                total_sent=total_sent,
                total_bounced=total_bounced,
                total_complaints=total_complaints,
                bounce_rate=bounce_rate,
                complaint_rate=complaint_rate,
                details={
                    "records": records,
                    "dmarc_policy": dns_res.get("dmarc_policy"),
                    "listed_on": dnsbl_res["listed_on"],
                    "checked_zones": dnsbl_res["checked_zones"],
                    "smtp_ip": dnsbl_res["smtp_ip"],
                },
            )
            db.add(snapshot)
            await db.flush()
            snapshot_id = str(snapshot.id)
        else:
            await db.flush()

        summary = (
            f"{'✅' if records['spf']['found'] else '❌'} SPF | "
            f"{'✅' if records['dkim']['found'] else '⚠️'} DKIM | "
            f"{'✅' if records['dmarc']['found'] else '❌'} DMARC | "
            f"{'✅' if records['mx']['found'] else '❌'} MX | "
            f"{'✅ Clean' if dnsbl_res['blacklist_status'] == 'clean' else '🛑 Blacklisted'}"
        )

        return {
            "snapshot_id": snapshot_id,
            "sender_id": str(sender.id),
            "domain": domain,
            "records": records,
            "spf_status": dns_res["spf_status"],
            "dkim_status": dns_res["dkim_status"],
            "dmarc_status": dns_res["dmarc_status"],
            "blacklist_status": dnsbl_res["blacklist_status"],
            "listed_on": dnsbl_res["listed_on"],
            "health_score": health_score,
            "bounce_rate": bounce_rate,
            "complaint_rate": complaint_rate,
            "is_verified": all_verified,
            "summary": summary,
        }

    @classmethod
    async def scan_all_senders(cls) -> int:
        """Scan all active senders and write DomainHealthSnapshot rows."""
        scanned = 0
        try:
            async with AsyncSessionFactory() as db:
                senders = (await db.execute(
                    select(SenderIdentity).where(SenderIdentity.is_active == True)
                )).scalars().all()

                for sender in senders:
                    try:
                        await cls.check_sender_domain(db, sender, save_snapshot=True)
                        scanned += 1
                    except Exception as e:
                        logger.warning(f"Domain health scan error for {sender.email}: {e}")

                await db.commit()
        except Exception as e:
            logger.warning(f"DomainHealthService scan_all_senders error: {e}")
        return scanned
