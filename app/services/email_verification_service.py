"""
GTMR Email Service - Pre-Send Recipient Email Verification
Prevents hard bounces before AI generation or SMTP dispatch by validating:
  1. Email syntax (RFC-style local + domain format)
  2. Disposable email domain blocklist
  3. System/no-reply and optional role-address filters
  4. Cached DNS MX (with A-record fallback) lookup via dnspython + Redis
"""
import asyncio
import json
import logging
import re
from typing import Dict, Any, List, Optional

import dns.exception
import dns.resolver

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
)

DISPOSABLE_DOMAINS = {
    "mailinator.com",
    "tempmail.com",
    "temp-mail.org",
    "guerrillamail.com",
    "guerrillamail.info",
    "sharklasers.com",
    "yopmail.com",
    "10minutemail.com",
    "throwawaymail.com",
    "trashmail.com",
    "getnada.com",
    "maildrop.cc",
    "dispostable.com",
    "fakeinbox.com",
    "mintemail.com",
    "mohmal.com",
    "burnermail.io",
}

NOREPLY_PREFIXES = {
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "do_not_reply",
    "mailer-daemon",
    "postmaster",
    "bounce",
    "bounces",
}

ROLE_PREFIXES = {
    "info",
    "support",
    "sales",
    "contact",
    "admin",
    "administrator",
    "billing",
    "help",
    "hello",
    "team",
    "office",
    "marketing",
    "hr",
    "jobs",
    "careers",
    "abuse",
}

PLACEHOLDER_EMAILS = {
    "you@company.com",
    "your@email.com",
    "name@company.com",
    "yourname@company.com",
    "info@company.com",
    "user@domain.com",
    "email@domain.com",
    "test@test.com",
}

MX_CACHE_TTL_SECONDS = 86400  # 24 hours


def _new_resolver(timeout: float = 3.0) -> dns.resolver.Resolver:
    r = dns.resolver.Resolver()
    r.timeout = timeout
    r.lifetime = timeout
    return r


class EmailVerificationService:
    """Validates recipient addresses before AI generation or SMTP sending."""

    @staticmethod
    def _lookup_mx_sync(domain: str) -> Dict[str, Any]:
        """
        Resolve MX records (or A record fallback per RFC 5321).
        Fails closed on NXDOMAIN / NoAnswer (no MX and no A),
        and fails open on transient network timeouts so valid leads aren't dropped offline.
        """
        resolver = _new_resolver(timeout=3.0)
        try:
            answers = resolver.resolve(domain, "MX")
            hosts = sorted(
                (str(r.exchange).rstrip(".") for r in answers),
                key=lambda h: h,
            )
            hosts = [h for h in hosts if h]
            if hosts:
                return {"has_mx": True, "mx_hosts": hosts[:5], "dns_error": False}
            # RFC 7505 Null MX (e.g. "0 ."): explicit declaration that domain accepts no email;
            # must NOT fall back to A record (prevents false positives on wildcard-A domains like .cm).
            return {"has_mx": False, "mx_hosts": [], "dns_error": False}
        except dns.resolver.NXDOMAIN:
            return {"has_mx": False, "mx_hosts": [], "dns_error": False}
        except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
            pass
        except dns.exception.Timeout:
            return {"has_mx": True, "mx_hosts": [], "dns_error": True}
        except Exception:
            pass

        # RFC 5321 fallback: check A record if no explicit MX
        try:
            a_answers = resolver.resolve(domain, "A")
            if a_answers:
                return {"has_mx": True, "mx_hosts": [domain], "dns_error": False}
        except dns.resolver.NXDOMAIN:
            return {"has_mx": False, "mx_hosts": [], "dns_error": False}
        except dns.resolver.NoAnswer:
            return {"has_mx": False, "mx_hosts": [], "dns_error": False}
        except dns.exception.Timeout:
            return {"has_mx": True, "mx_hosts": [], "dns_error": True}
        except Exception:
            return {"has_mx": True, "mx_hosts": [], "dns_error": True}

        return {"has_mx": False, "mx_hosts": [], "dns_error": False}

    @classmethod
    async def verify_email(
        cls,
        email: str,
        policy: Optional[Dict[str, Any]] = None,
        redis_client=None,
    ) -> Dict[str, Any]:
        """
        Validate a recipient email address.
        Returns:
          {
            "email": str,
            "valid": bool,
            "reason": str,
            "domain": str,
            "mx_hosts": list[str],
            "is_disposable": bool,
            "is_role": bool,
            "cached": bool,
          }
        """
        normalized = (email or "").strip().lower()
        guardrails = (policy or {}).get("deliverability_guardrails") or {}

        # 1. Syntax check
        if (
            not normalized
            or len(normalized) > 254
            or ".." in normalized
            or not _EMAIL_RE.match(normalized)
        ):
            return {
                "email": normalized,
                "valid": False,
                "reason": "invalid_syntax",
                "domain": "",
                "mx_hosts": [],
                "is_disposable": False,
                "is_role": False,
                "cached": False,
            }

        if normalized in PLACEHOLDER_EMAILS:
            return {
                "email": normalized,
                "valid": False,
                "reason": "placeholder_address",
                "domain": normalized.rsplit("@", 1)[1],
                "mx_hosts": [],
                "is_disposable": False,
                "is_role": False,
                "cached": False,
            }

        local_part, domain = normalized.rsplit("@", 1)
        is_disposable = domain in DISPOSABLE_DOMAINS
        is_noreply = local_part in NOREPLY_PREFIXES
        is_role = local_part in ROLE_PREFIXES

        # 2. Disposable domain check
        if guardrails.get("block_disposable_emails", True) and is_disposable:
            return {
                "email": normalized,
                "valid": False,
                "reason": "disposable_domain",
                "domain": domain,
                "mx_hosts": [],
                "is_disposable": True,
                "is_role": is_role,
                "cached": False,
            }

        # 3. No-reply / system trap addresses
        if is_noreply:
            return {
                "email": normalized,
                "valid": False,
                "reason": "noreply_address",
                "domain": domain,
                "mx_hosts": [],
                "is_disposable": is_disposable,
                "is_role": True,
                "cached": False,
            }

        # 4. Optional role-account check
        if guardrails.get("block_role_emails", False) and is_role:
            return {
                "email": normalized,
                "valid": False,
                "reason": "role_address",
                "domain": domain,
                "mx_hosts": [],
                "is_disposable": is_disposable,
                "is_role": True,
                "cached": False,
            }

        # 5. Cached MX lookup
        mx_hosts: List[str] = []
        cached = False
        if guardrails.get("verify_recipient_mx", True):
            cache_key = f"gtmr:mx_cache:{domain}"
            mx_res = None

            if redis_client is not None:
                try:
                    raw = await redis_client.get(cache_key)
                    if raw:
                        mx_res = json.loads(raw)
                        cached = True
                except Exception:
                    mx_res = None

            if mx_res is None:
                loop = asyncio.get_running_loop()
                mx_res = await loop.run_in_executor(None, cls._lookup_mx_sync, domain)
                if redis_client is not None and not mx_res.get("dns_error"):
                    try:
                        await redis_client.setex(
                            cache_key,
                            MX_CACHE_TTL_SECONDS,
                            json.dumps({"has_mx": mx_res["has_mx"], "mx_hosts": mx_res["mx_hosts"]}),
                        )
                    except Exception:
                        pass

            mx_hosts = mx_res.get("mx_hosts", [])
            if not mx_res.get("has_mx", True):
                return {
                    "email": normalized,
                    "valid": False,
                    "reason": "no_mx_record",
                    "domain": domain,
                    "mx_hosts": [],
                    "is_disposable": is_disposable,
                    "is_role": is_role,
                    "cached": cached,
                }

        return {
            "email": normalized,
            "valid": True,
            "reason": "ok",
            "domain": domain,
            "mx_hosts": mx_hosts,
            "is_disposable": is_disposable,
            "is_role": is_role,
            "cached": cached,
        }
