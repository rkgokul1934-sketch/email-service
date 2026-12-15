"""
GTMR Email Service - Provider Presets
Auto-detects SMTP provider from host and returns safe, industry-standard
rate limits and warm-up schedules.
"""
from typing import Dict, Any, Optional


# ── Provider Detection Rules ──────────────────────────
# Matched against smtp_host (case-insensitive)

PROVIDER_RULES = [
    # Gmail
    {"match": ["smtp.gmail.com", "smtp-relay.gmail.com"], "provider": "gmail"},
    # Google Workspace (same hosts, differentiated by domain at application level)
    # — we treat smtp.gmail.com with custom domain as workspace
    # Outlook / Office 365
    {"match": ["smtp.office365.com", "smtp-mail.outlook.com", "smtp.outlook.com"], "provider": "outlook"},
    # Amazon SES
    {"match": ["email-smtp."], "provider": "ses", "partial": True},
    # SendGrid
    {"match": ["smtp.sendgrid.net"], "provider": "sendgrid"},
    # Mailgun
    {"match": ["smtp.mailgun.org"], "provider": "mailgun"},
    # Zoho
    {"match": ["smtp.zoho.com", "smtppro.zoho.com", "smtp.zoho.in", "smtppro.zoho.in"], "provider": "zoho"},
    # Yahoo
    {"match": ["smtp.mail.yahoo.com"], "provider": "yahoo"},
    # Postmark
    {"match": ["smtp.postmarkapp.com"], "provider": "postmark"},
    # Brevo (Sendinblue)
    {"match": ["smtp-relay.brevo.com", "smtp-relay.sendinblue.com"], "provider": "brevo"},
    # Mailtrap
    {"match": ["smtp.mailtrap.io", "live.smtp.mailtrap.io"], "provider": "mailtrap"},
    # GoDaddy / cPanel (common hosting)
    {"match": ["smtpout.secureserver.net"], "provider": "godaddy"},
    # Namecheap
    {"match": ["mail.privateemail.com"], "provider": "namecheap"},
    # Yandex
    {"match": ["smtp.yandex.com"], "provider": "yandex"},
]


# ── Provider Presets ──────────────────────────────────

PROVIDER_PRESETS: Dict[str, Dict[str, Any]] = {
    "gmail": {
        "display_name": "Gmail",
        "daily_limit": 450,           # Gmail free: 500/day (buffer 10%)
        "hourly_limit": 20,           # Gmail throttles at ~20/hr
        "min_delay_seconds": 5,       # 5s between sends (safe for Gmail)
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 100,         # Don't push Gmail past 100/day
        "notes": "Gmail free accounts. Limit 500/day, ~20/hr. Use app passwords.",
    },
    "gmail_workspace": {
        "display_name": "Google Workspace",
        "daily_limit": 1800,          # Workspace: 2000/day (buffer 10%)
        "hourly_limit": 100,
        "min_delay_seconds": 3,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "moderate",
        "warmup_target": 500,
        "notes": "Google Workspace accounts. Limit 2000/day, ~100/hr.",
    },
    "outlook": {
        "display_name": "Outlook / Office 365",
        "daily_limit": 5000,          # O365: 10,000/day (conservative)
        "hourly_limit": 30,           # O365 rate-limits at ~30/min burst
        "min_delay_seconds": 4,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "moderate",
        "warmup_target": 300,
        "notes": "Microsoft 365 / Outlook. 10K/day limit, but throttles aggressively on bursts.",
    },
    "ses": {
        "display_name": "Amazon SES",
        "daily_limit": 50000,
        "hourly_limit": 5000,
        "min_delay_seconds": 0.1,     # SES handles high throughput
        "max_bounce_rate_percent": 5,  # SES suspends at 5% bounce
        "recommended_warmup": "aggressive",
        "warmup_target": 10000,
        "notes": "Amazon SES. Very high limits but strict on bounce/complaint rates.",
    },
    "sendgrid": {
        "display_name": "SendGrid",
        "daily_limit": 10000,         # Depends on plan
        "hourly_limit": 1000,
        "min_delay_seconds": 0.5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "moderate",
        "warmup_target": 5000,
        "notes": "SendGrid. Limits depend on plan. Free tier: 100/day.",
    },
    "mailgun": {
        "display_name": "Mailgun",
        "daily_limit": 10000,
        "hourly_limit": 1000,
        "min_delay_seconds": 0.5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "moderate",
        "warmup_target": 5000,
        "notes": "Mailgun. Limits depend on plan.",
    },
    "zoho": {
        "display_name": "Zoho Mail",
        "daily_limit": 200,           # Zoho free: 200/day
        "hourly_limit": 40,
        "min_delay_seconds": 5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 150,
        "notes": "Zoho Mail. Free: 200/day, paid plans higher.",
    },
    "yahoo": {
        "display_name": "Yahoo Mail",
        "daily_limit": 400,           # Yahoo: 500/day
        "hourly_limit": 20,
        "min_delay_seconds": 5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 80,
        "notes": "Yahoo Mail. ~500/day limit.",
    },
    "postmark": {
        "display_name": "Postmark",
        "daily_limit": 10000,
        "hourly_limit": 2000,
        "min_delay_seconds": 0.2,
        "max_bounce_rate_percent": 3,  # Postmark is strict
        "recommended_warmup": "moderate",
        "warmup_target": 5000,
        "notes": "Postmark. Very strict on bounce rates. Transactional focus.",
    },
    "brevo": {
        "display_name": "Brevo (Sendinblue)",
        "daily_limit": 300,           # Free plan: 300/day
        "hourly_limit": 50,
        "min_delay_seconds": 2,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 250,
        "notes": "Brevo free: 300/day. Paid plans higher.",
    },
    "mailtrap": {
        "display_name": "Mailtrap",
        "daily_limit": 1000,
        "hourly_limit": 100,
        "min_delay_seconds": 1,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "moderate",
        "warmup_target": 500,
        "notes": "Mailtrap sending. Limits depend on plan.",
    },
    "godaddy": {
        "display_name": "GoDaddy",
        "daily_limit": 250,
        "hourly_limit": 50,
        "min_delay_seconds": 5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 200,
        "notes": "GoDaddy / cPanel hosting. Usually 250-500/day.",
    },
    "namecheap": {
        "display_name": "Namecheap (Private Email)",
        "daily_limit": 300,
        "hourly_limit": 60,
        "min_delay_seconds": 5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 250,
        "notes": "Namecheap Private Email. ~300/day.",
    },
    "yandex": {
        "display_name": "Yandex Mail",
        "daily_limit": 300,
        "hourly_limit": 50,
        "min_delay_seconds": 5,
        "max_bounce_rate_percent": 5,
        "recommended_warmup": "conservative",
        "warmup_target": 200,
        "notes": "Yandex Mail. ~300/day for business.",
    },
}

# Fallback for unknown providers
DEFAULT_PRESET: Dict[str, Any] = {
    "display_name": "Custom SMTP",
    "daily_limit": 100,               # Conservative default
    "hourly_limit": 20,
    "min_delay_seconds": 5,
    "max_bounce_rate_percent": 5,
    "recommended_warmup": "conservative",
    "warmup_target": 80,
    "notes": "Unknown SMTP provider. Using conservative defaults.",
}


# ── Provider-Aware Warm-up Schedules ──────────────────

def get_warmup_schedule(provider: str, strategy: str = "conservative") -> Dict[int, int]:
    """
    Generate a warm-up schedule based on provider and strategy.
    Returns {day_number: max_emails_for_that_day}.
    """
    preset = PROVIDER_PRESETS.get(provider, DEFAULT_PRESET)
    target = preset["warmup_target"]

    if strategy == "aggressive":
        # 7 days to target
        days = 7
        return {d: min(int(target * (d / days)), target) or 1 for d in range(1, days + 1)}

    elif strategy == "moderate":
        # 14 days to target
        days = 14
        return {d: min(int(target * (d / days)), target) or 1 for d in range(1, days + 1)}

    else:  # conservative (default)
        # 28 days to target
        days = 28
        return {d: min(int(target * (d / days)), target) or 1 for d in range(1, days + 1)}


# Standard reference curves for warmup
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


# ── Detection Functions ───────────────────────────────

def detect_provider(smtp_host: str, email: str = "") -> str:
    """
    Detect the email provider from the SMTP host.
    Returns the provider key (e.g., 'gmail', 'outlook', 'ses').
    """
    host_lower = smtp_host.lower().strip()

    for rule in PROVIDER_RULES:
        if rule.get("partial"):
            for pattern in rule["match"]:
                if pattern in host_lower:
                    return rule["provider"]
        else:
            if host_lower in [m.lower() for m in rule["match"]]:
                provider = rule["provider"]
                # Gmail special case: if email domain is not gmail.com, it's workspace
                if provider == "gmail" and email:
                    domain = email.split("@")[-1].lower()
                    if domain not in ("gmail.com", "googlemail.com"):
                        return "gmail_workspace"
                return provider

    return "custom"


def get_provider_preset(smtp_host: str, email: str = "") -> Dict[str, Any]:
    """
    Detect provider and return the full preset with provider key included.
    """
    provider = detect_provider(smtp_host, email)
    preset = PROVIDER_PRESETS.get(provider, DEFAULT_PRESET).copy()
    preset["provider"] = provider
    return preset


def get_sending_config(smtp_host: str, email: str = "") -> Dict[str, Any]:
    """
    Returns the sending configuration to store in sender_identity.stats.
    Includes provider detection and all rate limit settings.
    """
    preset = get_provider_preset(smtp_host, email)
    return {
        "provider": preset["provider"],
        "provider_name": preset["display_name"],
        "hourly_limit": preset["hourly_limit"],
        "min_delay_seconds": preset["min_delay_seconds"],
        "max_bounce_rate_percent": preset["max_bounce_rate_percent"],
        "recommended_warmup": preset["recommended_warmup"],
        "warmup_target": preset["warmup_target"],
        "notes": preset["notes"],
    }
