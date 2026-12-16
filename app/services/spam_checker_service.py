"""
GTMR Email Service - Pre-Send Spam Linter & Content Guardrail Service
Deterministic, zero-latency spam risk scoring and policy enforcement
evaluated before auto-approval and before SMTP dispatch.
"""
import re
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse


# Common spam / high-pressure sales phrases (case-insensitive)
SPAM_TRIGGER_PHRASES = [
    ("act now", 18),
    ("limited time", 15),
    ("urgent", 15),
    ("100% free", 18),
    ("click here", 12),
    ("risk-free", 14),
    ("risk free", 14),
    ("guaranteed", 12),
    ("no obligation", 12),
    ("buy now", 18),
    ("order now", 16),
    ("winner", 18),
    ("congratulations", 12),
    ("cash bonus", 20),
    ("make money fast", 25),
    ("earn extra cash", 20),
    ("double your", 14),
    ("once in a lifetime", 18),
    ("this isn't spam", 25),
    ("not spam", 18),
    ("dear friend", 16),
    ("special promotion", 12),
    ("exclusive deal", 12),
]

URL_SHORTENER_DOMAINS = {
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "goo.gl",
    "ow.ly",
    "is.gd",
    "buff.ly",
    "rb.gy",
    "cutt.ly",
    "shorturl.at",
    "tiny.cc",
}

_HTML_LINK_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_HTML_IMG_RE = re.compile(r"<img\b([^>]*)>", re.IGNORECASE)
_RAW_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_ALL_CAPS_WORD_RE = re.compile(r"\b[A-Z]{4,}\b")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_LINK_STRIP_RE = re.compile(r"\[[^\]]+\]\(https?://[^\)]+\)")
_UNRESOLVED_PLACEHOLDER_RE = re.compile(
    r"(\{\{[^}]+\}\}|\{\[ai:.*?\]\}|\[(?:your|first|last|full|company|lead|sender|insert|write)[^\]]*\])",
    re.IGNORECASE | re.DOTALL,
)


def _strip_html(html: str) -> str:
    text = _HTML_TAG_RE.sub(" ", html or "")
    return re.sub(r"\s+", " ", text).strip()


def _extract_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


class SpamCheckerService:
    """Evaluates email subject/body/HTML for spam triggers and policy violations."""

    @classmethod
    def analyze_email(
        cls,
        subject: str,
        body: str,
        html_body: Optional[str] = None,
        policy: Optional[Dict[str, Any]] = None,
        email_type: str = "cold_outreach",
    ) -> Dict[str, Any]:
        """
        Analyze an email draft for spam signals and content_rules compliance.

        Returns:
          {
            "spam_score": int (0-100),
            "risk_level": "low" | "medium" | "high",
            "passed": bool,
            "max_score": int,
            "warnings": [str, ...],
            "blocking_reasons": [str, ...],
            "metrics": {...},
          }
        """
        subject = subject or ""
        body = body or ""
        policy = policy or {}
        content_rules = policy.get("content_rules") or {}

        score = 0
        warnings: List[str] = []
        blocking_reasons: List[str] = []

        # ── 1. Subject checks ────────────────────────────────────────
        subj_trimmed = subject.strip()
        if len(subj_trimmed) > 90:
            score += 8
            warnings.append(f"Subject is long ({len(subj_trimmed)} chars; keep under 60–90)")

        subj_letters = [ch for ch in subj_trimmed if ch.isalpha()]
        if len(subj_letters) >= 6:
            upper_ratio = sum(1 for ch in subj_letters if ch.isupper()) / len(subj_letters)
            if upper_ratio > 0.45:
                score += 20
                warnings.append(f"Subject has excessive uppercase letters ({int(upper_ratio * 100)}%)")

        subj_excl = subj_trimmed.count("!")
        if subj_excl >= 2:
            score += 15
            warnings.append(f"Subject contains {subj_excl} exclamation marks")
        elif subj_excl == 1 and email_type == "cold_outreach":
            score += 5
            warnings.append("Subject contains an exclamation mark on cold outreach")

        if email_type == "cold_outreach" and re.match(r"^(re|fwd?)\s*:", subj_trimmed, re.IGNORECASE):
            score += 18
            warnings.append("Cold outreach subject starts with deceptive 'Re:'/'Fwd:' prefix")

        # ── 2. Body punctuation & ALL-CAPS checks ────────────────────
        plain_text = _strip_html(html_body) if html_body else body
        caps_words = _ALL_CAPS_WORD_RE.findall(f"{subj_trimmed} {plain_text}")
        # Ignore common legitimate acronyms (CRM, SaaS, B2B, API, ERP, ROI, CEO, CTO, PDF, USA, UTC, AI)
        allowed_acronyms = {
            "SAAS", "PAAS", "IAAS", "CRM", "ERP", "HTTP", "HTTPS", "HTML",
            "SMTP", "IMAP", "DMARC", "DKIM", "UUID", "JSON", "REST", "FREE",
        } - {"FREE"}
        noisy_caps = [w for w in caps_words if w not in allowed_acronyms]
        if len(noisy_caps) >= 3:
            score += 15
            warnings.append(f"Multiple ALL-CAPS words detected ({', '.join(noisy_caps[:4])})")

        body_excl = plain_text.count("!")
        if body_excl >= 3:
            score += 14
            warnings.append(f"Excessive exclamation marks in body ({body_excl})")

        # ── 3. Spam trigger phrases & policy forbidden words ─────────
        combined_lower = f"{subj_trimmed} {plain_text}".lower()

        matched_triggers = []
        for phrase, weight in SPAM_TRIGGER_PHRASES:
            if re.search(rf"\b{re.escape(phrase)}\b", combined_lower):
                score += weight
                matched_triggers.append(phrase)
        if matched_triggers:
            warnings.append(f"Spam trigger phrase(s): {', '.join(matched_triggers[:5])}")

        forbidden = content_rules.get("forbidden_words") or []
        if isinstance(forbidden, str):
            forbidden = [w.strip() for w in forbidden.split(",") if w.strip()]
        for word in forbidden:
            if word and word.lower() in combined_lower:
                score += 25
                blocking_reasons.append(f"Content rule: forbidden word detected — '{word}'")

        # ── 4. Links & URLs (evaluated on rendered HTML when available) ─
        rendered = html_body if html_body is not None else body
        anchor_matches = _HTML_LINK_RE.findall(rendered)

        trackable_urls: List[str] = []
        shortener_hits: List[str] = []
        mismatched_anchors: List[str] = []
        insecure_http_urls: List[str] = []

        if anchor_matches:
            for href, anchor_inner in anchor_matches:
                href_clean = (href or "").strip()
                if not href_clean or href_clean.startswith(("mailto:", "tel:", "#")):
                    continue
                if "/t/o/" in href_clean or "/t/u/" in href_clean:
                    continue
                trackable_urls.append(href_clean)

                host = _extract_host(href_clean)
                if host in URL_SHORTENER_DOMAINS:
                    shortener_hits.append(host)
                if href_clean.lower().startswith("http://") and host not in ("localhost", "127.0.0.1"):
                    insecure_http_urls.append(href_clean)

                # Detect deceptive anchor text where visible text is another URL
                anchor_text = _strip_html(anchor_inner).strip()
                if anchor_text.lower().startswith(("http://", "https://")):
                    anchor_host = _extract_host(anchor_text)
                    if anchor_host and host and anchor_host != host:
                        mismatched_anchors.append(f"{anchor_host} -> {host}")
        else:
            # Fallback if raw markdown/plain text was supplied without html_body
            for raw_u in _RAW_URL_RE.findall(rendered):
                if "/t/o/" in raw_u or "/t/u/" in raw_u:
                    continue
                trackable_urls.append(raw_u)
                host = _extract_host(raw_u)
                if host in URL_SHORTENER_DOMAINS:
                    shortener_hits.append(host)
                if raw_u.lower().startswith("http://") and host not in ("localhost", "127.0.0.1"):
                    insecure_http_urls.append(raw_u)

        link_count = len(trackable_urls)
        max_links = int(content_rules.get("max_links_per_email") or 0)
        if max_links > 0 and link_count > max_links:
            score += 20
            blocking_reasons.append(f"Content rule: too many links ({link_count} > {max_links})")
        elif link_count > 4:
            score += 12
            warnings.append(f"High link count ({link_count} links) may trigger promotions/spam filters")

        if shortener_hits:
            score += 22
            warnings.append(f"URL shortener detected ({', '.join(sorted(set(shortener_hits)))}) — high spam signal")

        if insecure_http_urls:
            score += 10
            warnings.append("Insecure http:// link detected — use genuine https:// company links")

        if mismatched_anchors:
            score += 25
            warnings.append(f"Mismatched URL anchor text detected ({mismatched_anchors[0]})")

        # ── 5. Images & HTML-to-text ratio ───────────────────────────
        img_count = 0
        for attrs in _HTML_IMG_RE.findall(rendered):
            attrs_l = attrs.lower()
            # Exclude 1x1 tracking pixels
            if "/t/o/" in attrs_l or ('width="1"' in attrs_l and 'height="1"' in attrs_l):
                continue
            img_count += 1

        max_imgs = int(content_rules.get("max_image_count") or 0)
        if max_imgs > 0 and img_count > max_imgs:
            score += 18
            blocking_reasons.append(f"Content rule: too many images ({img_count} > {max_imgs})")
        elif img_count >= 3:
            score += 10
            warnings.append(f"Multiple images ({img_count}) in outreach email")

        word_count = len(plain_text.split())
        if word_count > 0 and word_count < 25 and (link_count >= 2 or img_count >= 1):
            score += 15
            warnings.append("Very short body with multiple links/images (low text-to-link ratio)")

        # ── 6. Unsubscribe requirement ───────────────────────────────
        if content_rules.get("require_unsubscribe") and "unsubscribe" not in combined_lower:
            score += 15
            blocking_reasons.append("Content rule: email must contain an unsubscribe link")

        # ── 6b. Unresolved personalization placeholders ─────────────
        placeholder_text = _MD_LINK_STRIP_RE.sub("", f"{subj_trimmed}\n{plain_text}")
        ph_match = _UNRESOLVED_PLACEHOLDER_RE.search(placeholder_text)
        if ph_match:
            score += 25
            blocking_reasons.append(
                f"Unresolved personalization placeholder detected: '{ph_match.group(0)}'"
            )

        # ── 7. Final score, risk level & gate decision ───────────────
        spam_score = min(100, score)
        if spam_score >= 60:
            risk_level = "high"
        elif spam_score >= 30:
            risk_level = "medium"
        else:
            risk_level = "low"

        max_spam_score = int(content_rules.get("max_spam_score", 60) or 60)
        spam_check_enabled = content_rules.get("spam_check_enabled", True)

        if spam_check_enabled and spam_score >= max_spam_score:
            blocking_reasons.append(
                f"Spam score {spam_score} >= max allowed {max_spam_score} ({'; '.join(warnings[:2]) or 'high spam risk'})"
            )

        passed = len(blocking_reasons) == 0

        return {
            "spam_score": spam_score,
            "risk_level": risk_level,
            "passed": passed,
            "max_score": max_spam_score,
            "warnings": warnings,
            "blocking_reasons": blocking_reasons,
            "metrics": {
                "subject_length": len(subj_trimmed),
                "word_count": word_count,
                "link_count": link_count,
                "image_count": img_count,
                "caps_words_count": len(noisy_caps),
                "trigger_phrases_count": len(matched_triggers),
            },
        }
