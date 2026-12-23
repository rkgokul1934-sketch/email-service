"""
GTMR Email Service - AI Provider
Bedrock AI client for email generation.
"""
from datetime import datetime, timezone
import json
import re
from typing import Dict, Any, List, Optional

import httpx
import logging

from app.config import settings

logger = logging.getLogger(__name__)

# ── AI block token helpers ────────────────────────────────────
_AI_BLOCK_RE = re.compile(r'\{\[ai:\s*(.*?)\]\}', re.DOTALL)
_VAR_SUBST_RE = re.compile(r'\{\{([a-z_][a-z0-9_]*)\}\}')


def _parse_ai_blocks(text: str) -> list:
    """Extract {[ai: desc || instr1 | instr2]} tokens and assign numbered placeholders."""
    blocks = []
    for i, m in enumerate(_AI_BLOCK_RE.finditer(text)):
        raw = m.group(1).strip()
        sep = raw.find(' || ')
        if sep == -1:
            desc, instructions = raw, []
        else:
            desc = raw[:sep].strip()
            instructions = [s.strip() for s in raw[sep + 4:].split(' | ') if s.strip()]
        blocks.append({
            'original': m.group(0),
            'desc': desc,
            'instructions': instructions,
            'placeholder': f'[AI_BLOCK_{i + 1}]',
        })
    return blocks


def _substitute_vars(text: str, data: dict) -> str:
    """Replace {{var}} tokens with actual record values; leave unresolved tokens as-is."""
    def replacer(m):
        val = data.get(m.group(1))
        return str(val) if val is not None else m.group(0)
    return _VAR_SUBST_RE.sub(replacer, text)


def _sanitize_subject(subject: str) -> str:
    """
    Clean up a generated or substituted email subject line.
    - Strips non-breaking spaces (\\xa0) that editors sometimes insert
    - Collapses runs of whitespace to a single space
    - Strips leading/trailing punctuation artifacts
    - Caps length at 90 chars to avoid display truncation
    """
    if not subject:
        return subject
    # Replace all Unicode whitespace variants (including \xa0 non-breaking space) with a regular space
    import unicodedata
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Zs", "Cc", "Cf") or ch == "\xa0" else ch
        for ch in subject
    )
    # Strip Unicode em/en dashes and spaced punctuation dashes from subjects (keep hyphenated words like 15-minute)
    cleaned = re.sub(r"\s*[—–]\s*|\s+-\s+", ", ", cleaned)
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    cleaned = re.sub(r" {2,}", " ", cleaned).strip()
    # Strip stray leading/trailing punctuation (pipes, dashes, etc.) but not alphanumeric
    cleaned = cleaned.strip("| -–—,.")
    # Cap length
    if len(cleaned) > 90:
        cleaned = cleaned[:87].rstrip() + "…"
    return cleaned


def _scrub_artifacts(text: str) -> str:
    """
    Final safety net: remove LLM-generated artifacts that must never appear in a sent email.
      - <<<FILL_N>>> delimiter markers (LLM echoed the output format)
      - <<<>>> empty delimiter artifacts
      - Bare FILL_N placeholder tokens (block parsing failed)
      - '(write the actual content for FILL_N here)' hint echoes
    Collapses resulting blank lines so the email still reads cleanly.
    """
    if not text:
        return text
    # Remove <<<TAG>>> delimiter markers (any content inside angle-brackets triple)
    text = re.sub(r'<<<[A-Z0-9_]*>>>', '', text)
    # Remove standalone FILL_N placeholder tokens
    text = re.sub(r'\bFILL_\d+\b', '', text)
    # Remove the hint text the LLM sometimes echoes verbatim
    text = re.sub(r'\(write the actual content for FILL_\d+ here\)', '', text, flags=re.IGNORECASE)
    # Remove Unicode em-dashes / en-dashes and spaced punctuation dashes while keeping hyphenated words & URLs
    text = re.sub(r'\s*[—–]\s*', ', ', text)
    text = re.sub(r'(?m)(?<!^)\s+-\s+', ', ', text)
    text = re.sub(r',\s*,+', ', ', text)
    text = re.sub(r'([.!?])\s*,', r'\1', text)
    # Collapse triple+ blank lines → max one blank line (preserve paragraph spacing)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _clean_block_content(content: str, sender_first_name: str, sender_name: str, sender_company: str) -> str:
    """Strip trailing lines that look like sign-offs if they contain the sender name or company."""
    lines = content.strip().split("\n")
    if not lines:
        return ""
    changed = False
    first_name_lower = sender_first_name.lower().strip() if sender_first_name else ""
    full_name_lower = sender_name.lower().strip() if sender_name else ""
    company_lower = sender_company.lower().strip() if sender_company else ""

    # Common sign-off words and greeting fragments
    sign_off_starters = ("best", "regards", "thanks", "cheers", "warmly", "sincerely",
                         "happy to share", "talk soon", "hi", "hello")

    while lines:
        last_line = lines[-1].strip().strip(",.-!/| ")
        if not last_line:
            lines.pop()
            changed = True
            continue
        last_line_lower = last_line.lower()
        # If the line contains the sender's name or company name
        is_name_or_company = (
            (first_name_lower and last_line_lower == first_name_lower) or
            (full_name_lower and last_line_lower == full_name_lower) or
            (company_lower and last_line_lower == company_lower) or
            (first_name_lower and first_name_lower in last_line_lower and len(last_line_lower) < 20) or
            (company_lower and company_lower in last_line_lower and len(last_line_lower) < 25)
        )
        # If it's a common sign-off prefix with no real body content
        is_sign_off_prefix = any(last_line_lower.startswith(prefix) for prefix in sign_off_starters) and len(last_line_lower) < 20

        if is_name_or_company or is_sign_off_prefix:
            lines.pop()
            changed = True
        else:
            break

    return "\n".join(lines).strip()


def _build_signature_lines(sender_name: str, sender_company: str) -> list[str]:
    """Build deduplicated closing lines for email sign-offs."""
    lines = ["Best regards,"]
    name_clean = (sender_name or "").strip()
    comp_clean = (sender_company or "").strip()
    if name_clean:
        lines.append(name_clean)
    if comp_clean and comp_clean.lower() != name_clean.lower():
        lines.append(comp_clean)
    return lines


def _post_process_body(
    body: str,
    lead_first_name: str,
    sender_first_name: str,
    sender_company: str,
    greeting_line: str = "",
) -> str:
    """
    Safety-net post-processor applied to the fully assembled email body.
    - Ensures a greeting is present at the top.
    - Ensures the sender sign-off is present at the bottom.
    - Normalises excessive blank lines (3+ newlines → 2).
    """
    # Normalise whitespace: collapse 3+ blank lines into exactly one blank line
    body = re.sub(r'\n{3,}', '\n\n', body.strip())

    # Check for greeting (any line starting with Hi/Hello/Dear near the top)
    first_500 = body[:500].lower()
    has_greeting = any(first_500.lstrip().startswith(g) for g in ("hi ", "hello ", "dear "))
    if not has_greeting and (greeting_line or lead_first_name):
        body = f"{greeting_line or f'Hi {lead_first_name},'}\n\n{body}"

    # Check for sign-off block near the end (last 200 chars)
    last_200 = body[-200:].lower()
    sender_first_lower = sender_first_name.lower().strip() if sender_first_name else ""
    company_lower = sender_company.lower().strip() if sender_company else ""
    has_closing_line = bool(
        re.search(
            r"(?im)^\s*(?:best|regards|warm regards|kind regards|thanks|thank you|cheers|warmly|sincerely|best regards)\b[,!]?\s*$",
            last_200,
        )
    )
    has_signoff = has_closing_line or \
                  (sender_first_lower and sender_first_lower in last_200) or \
                  (company_lower and company_lower in last_200) or \
                  any(last_200.rstrip().endswith(w) for w in ("best", "regards", "thanks", "cheers", "warmly"))
    if not has_signoff:
        parts = ["", *_build_signature_lines(sender_first_name, sender_company)]
        body = body + "\n" + "\n".join(parts)

    return body


_ARTICLES = {'the', 'a', 'an', 'our', 'my', 'your', 'their', 'this', 'that'}


_GENERIC_CONTACT_LABELS = {
    "there", "unknown", "none", "n/a", "na", "team", "staff", "admin",
    "support", "info", "sales", "marketing", "hr", "management",
    "leadership", "executive leadership", "senior leadership",
    "owner", "founder", "director", "manager", "ceo", "cto", "cfo", "coo",
}
_HONORIFIC_PREFIXES = {"dr", "mr", "mrs", "ms", "miss", "prof"}


def extract_person_name(raw_value: Any) -> str:
    """Clean a candidate person name (strips '(Role)' suffixes, ignores generic titles)."""
    text = re.sub(r"\s*\([^)]*\)\s*$", "", str(raw_value or "")).strip()
    if not text or "@" in text:
        return ""
    if text.lower() in _GENERIC_CONTACT_LABELS:
        return ""
    return text


def build_recipient_greeting(lead_data: Optional[Dict[str, Any]]) -> tuple[str, str]:
    """Return (lead_first, greeting) preferring person first name, then company team, else 'there'."""
    data = lead_data or {}
    raw_name = ""
    person_keys = (
        "name",
        "contact_name",
        "first_name",
        "contact_person",
        "contact_decision_maker",
        "decision_maker",
        "decision_maker_ceo_md_founder",
        "ceo_name",
        "founder_name",
        "owner_name",
        "director_name",
    )
    for key in person_keys:
        candidate = extract_person_name(data.get(key))
        if candidate:
            raw_name = candidate
            break

    if not raw_name:
        for key, val in data.items():
            kl = str(key).lower()
            if "decision_maker" in kl or "contact_person" in kl:
                candidate = extract_person_name(val)
                if candidate:
                    raw_name = candidate
                    break

    if raw_name:
        tokens = raw_name.split()
        first = f"{tokens[0]} {tokens[1]}" if len(tokens) > 1 and tokens[0].rstrip(".").lower() in _HONORIFIC_PREFIXES else tokens[0]
        return first, f"Hi {first},"

    raw_company = (
        data.get("company_name")
        or data.get("company")
        or data.get("column00")
        or ""
    ).strip()
    if raw_company:
        clean_company = raw_company.split(" | ")[0].strip()
        if clean_company:
            return "there", f"Hi {clean_company} team,"


    return "team", "Hi team,"


def _split_sender_name(full_name: str) -> tuple:
    """Split sender name into (first, last).
    Avoids returning English articles as 'first name' (e.g. 'The Team' → first='The Team', last='').
    For a real personal name like 'Sarah Connor', returns ('Sarah', 'Connor').
    """
    if not full_name or not full_name.strip():
        return '', ''
    parts = full_name.strip().split()
    if len(parts) == 1:
        return parts[0], ''
    # If the first word is an article/pronoun, treat the whole thing as the first name
    if parts[0].lower() in _ARTICLES:
        return full_name.strip(), ''
    return parts[0], ' '.join(parts[1:])


# ── Shared prompt constants ───────────────────────────────────────────────────
_FORMATTING_RULES = """
FORMATTING & QUALITY RULES (apply to every email, always):
F1. Separate paragraphs with a blank line (double newline \\n\\n). Never write a wall of text.
F2. For any listable content (product features, pain points, key benefits, steps), use a clean bulleted list — one item per line, each starting with `•`. Minimum 2 items to make a list.
F3. Use **bold** (double-asterisk markdown) to highlight key numbers, stats, product names, or specific metrics. E.g. `**15-minute**`, `**Q2 metrics**`, `**2x faster**`. Use sparingly — 1-3 highlights per email maximum.
F4. Subject line: under 60 characters, specific to the lead/company, curiosity-driving but NOT clickbait. No generic phrases like "Quick question" or "Following up", and NEVER start a cold outreach subject with fake "Re:" or "Fwd:" prefixes.
F5. Opening hook: The first sentence after the greeting must immediately hook the reader — reference something specific about their company, a real pain point, or a surprising stat. Never start with "I hope this email finds you well" or "My name is...".
F6. CTA: Every email MUST end with exactly ONE clear, low-friction call-to-action. A single question is ideal (e.g., "Would a 15-minute call make sense this week?"). Never include multiple asks.
F7. Anti-spam: NEVER use ALL-CAPS words, excessive exclamation marks, deceptive promises, or spam trigger phrases ("100% free", "free trial", "URGENT", "LIMITED TIME", "ACT NOW", "GUARANTEED", "CLICK HERE", "RISK-FREE"). Write like a thoughtful human, not a promotional blast.
F8. Natural personalisation: Every email must reference at least one specific, concrete detail about the lead's company (from their website, CRM data, or context) and use their real name when known. Generic or placeholder text is unacceptable.
F9. Length: 3-5 short paragraphs maximum. Each paragraph 1-3 sentences. Concise always wins.
F10. Never start the body with your company name or who you are. Lead with VALUE or RELEVANCE to the recipient.
F11. Links & URLs: When including a link, ONLY use genuine HTTPS company domain links (`https://...`). NEVER use URL shorteners (bit.ly, tinyurl.com, t.co, etc.), plain `http://` links, or misleading anchor text.
F12. Dates & Years: NEVER mention outdated years like 2023 or 2024. Write timeless phrasing or use only verified dates from data.
F13. Punctuation: NEVER use em-dashes (`—`), en-dashes (`–`), or spaced hyphens (` - `) anywhere in subject or body. Use commas or periods instead.""".strip()



from dataclasses import dataclass
@dataclass
class ChatResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    model: str = ""
    latency_ms: int = 0

def _format_website_audit_section(website_audit: Optional[Dict[str, Any]], our_company: str) -> str:
    """Format two-path website audit guidance shared by template & free-form prompts."""
    if not website_audit or not isinstance(website_audit, dict):
        return ""

    status = str(website_audit.get("quality_status") or "").strip().lower()
    score = website_audit.get("score", "")
    perf_score = website_audit.get("performance_score")
    load_ms = website_audit.get("load_ms")
    url = website_audit.get("url", "")
    reachable = website_audit.get("reachable", True)
    issues = website_audit.get("issues_found") or []
    design_issues = website_audit.get("design_issues") or []
    speed_summary = str(website_audit.get("speed_summary") or "").strip()
    page_matches = website_audit.get("page_matches") or []
    improvements = website_audit.get("suggested_improvements") or []
    needs = website_audit.get("identified_needs") or []
    biz_summary = website_audit.get("business_summary") or ""
    angle = website_audit.get("outreach_angle") or ""
    brand = our_company or "our company"
    current_year = datetime.now(timezone.utc).year

    has_matches = bool(page_matches)
    match_hint = (
        f"lead directly with {brand}'s exact matched product/service/past-project from Matched Pages to Our Offerings below (e.g. reference past projects like Prani or products like Autonest when matched)"
        if has_matches
        else f"lead with {brand}'s most relevant services, products, or engineering capabilities from COMPANY SOUL tailored to what this lead builds/sells"
    )

    if status == "needs_improvement" and (not url or not reachable):
        branch_directive = (
            f"BRANCH A — WEBSITE MISSING OR UNREACHABLE (overall: {score}/100): "
            f"No working standalone website was found for this lead. Focus 80% on {match_hint} and what digital/software capabilities {brand} can build for them, "
            f"and 20% on launching a modern, mobile-ready online presence with clear lead capture. Do NOT invent speed metrics."
        )
    elif status == "needs_improvement":
        load_note = (
            f" Measured page load time is {round(float(load_ms) / 1000, 1)}s (use ONLY as a brief 10% supporting detail—never the main topic)."
            if load_ms and float(load_ms) >= 2500
            else ""
        )
        branch_directive = (
            f"BRANCH A — WEIGHTED OUTREACH BALANCE (70% Services/Products Match | 20% Design & UX | 10% Load Speed) "
            f"(overall: {score}/100, perf: {perf_score if perf_score is not None else 'N/A'}/100):{load_note} "
            f"Structure the email with this exact proportion: "
            f"(1) 70% MAIN FOCUS — {match_hint} and clearly explain what {brand} can deliver for their business/pages; "
            f"(2) 20% DESIGN & UX — call out 1-2 specific UI/UX, layout, mobile, CTA, navigation, or HTTPS design flaws from Design & UX Flaws / Verified Website Issues below; "
            f"(3) 10% LOAD SPEED — add at most ONE short supporting clause noting page load speed (do NOT write a whole paragraph about speed or make speed the subject line)."
        )
    else:
        branch_directive = (
            f"BRANCH B — WEBSITE IS GOOD / UP TO THE MARK (overall: {score}/100, perf: {perf_score if perf_score is not None else 'N/A'}/100): "
            f"Their website is already solid—do NOT criticize their design or speed. Focus 85%+ on pitching {brand}'s matching services, products, or past work from Matched Pages / COMPANY SOUL for their business and operational growth goals."
        )

    perf_line = ""
    if perf_score is not None or load_ms:
        perf_bits = []
        if perf_score is not None:
            perf_bits.append(f"Performance: {perf_score}/100")
        if load_ms:
            perf_bits.append(f"Load: {round(float(load_ms) / 1000, 1)}s ({load_ms}ms)")
        perf_line = f"- Performance Telemetry: {' | '.join(perf_bits)}"

    lines = [
        "\n═══ LEAD WEBSITE AUDIT & OUTREACH STRATEGY ═══",
        f"- Current Year: {current_year}",
        f"- Analyzed URL: {url or 'N/A'}",
        f"- Website Status: {status or 'unknown'} ({score}/100)",
    ]
    if perf_line:
        lines.append(perf_line)
    if biz_summary:
        lines.append(f"- What They Do: {biz_summary}")
    if page_matches:
        match_strs = []
        for m in page_matches[:3]:
            if isinstance(m, dict) and m.get("our_offering"):
                cat = m.get("our_category") or "offering"
                topic = m.get("lead_topic") or m.get("lead_page_url") or "website"
                reason = m.get("pitch_reason") or ""
                url_hint = f" [ref: {m['our_url']}]" if m.get("our_url") else ""
                match_strs.append(
                    f"Their page '{topic}' -> Our {cat}: {m['our_offering']}{url_hint}"
                    + (f" ({reason})" if reason else "")
                )
        if match_strs:
            lines.append(f"- Matched Pages to Our Offerings (70% MAIN PITCH): {' || '.join(match_strs)}")
    if design_issues:
        lines.append(f"- Design & UX Flaws (20% FOCUS): {'; '.join(str(x) for x in design_issues[:4])}")
    if speed_summary or (load_ms and float(load_ms) >= 2500):
        sp_txt = speed_summary or f"{round(float(load_ms) / 1000, 1)}s load time"
        lines.append(f"- Load Speed Note (10% BRIEF CLAUSE ONLY): {sp_txt}")
    if issues:
        lines.append(f"- Verified Website Issues: {'; '.join(str(x) for x in issues[:4])}")
    if improvements:
        lines.append(f"- Suggested Improvements: {'; '.join(str(x) for x in improvements[:3])}")
    if needs:
        lines.append(f"- Identified Business Needs: {'; '.join(str(x) for x in needs[:4])}")
    if angle:
        lines.append(f"- Winning Angle: {angle}")
    lines.append(f"- REQUIRED APPROACH: {branch_directive}\n")
    return "\n".join(lines)


class BedrockAIProvider:
    """Client for AWS Bedrock via OpenAI-compatible API."""

    def __init__(self):
        self.api_url = settings.BEDROCK_API_URL
        self.api_key = settings.BEDROCK_API_KEY
        self.model = settings.BEDROCK_MODEL

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    
    async def chat_with_usage(
        self, messages: List[Dict[str, str]],
        temperature: float = 0.7, max_tokens: int = 2000,
    ) -> ChatResult:
        import time
        if not self.is_configured:
            return ChatResult(text="[AI not configured — set BEDROCK_API_KEY in .env]")

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(
                    self.api_url, json=payload,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                latency = int((time.monotonic() - start) * 1000)
                
                usage = data.get("usage", {})
                content = data["choices"][0]["message"].get("content") or ""
                
                res = ChatResult(
                    text=content,
                    input_tokens=usage.get("prompt_tokens", 0),
                    output_tokens=usage.get("completion_tokens", 0),
                    total_tokens=usage.get("total_tokens", 0),
                    model=data.get("model", self.model),
                    latency_ms=latency,
                )
                
                try:
                    from app.core.aop_billing import pending_ai_usage
                    pending_ai_usage.get().append(res)
                except LookupError:
                    pass
                
                return res
        except httpx.HTTPStatusError as e:
            logger.error(f"bedrock_api_error status={e.response.status_code}")
            return ChatResult(text=f"[AI Error: {e.response.status_code}]")
        except Exception as e:
            logger.error(f"bedrock_error error={str(e)}")
            return ChatResult(text=f"[AI Error: {str(e)[:200]}]")

    async def chat(
        self, messages: List[Dict[str, str]],
        temperature: float = 0.7, max_tokens: int = 2000,
    ) -> str:
        if not self.is_configured:
            return "[AI not configured — set BEDROCK_API_KEY in .env]"

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(
                    self.api_url, json=payload,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"].get("content")
                return content if content is not None else ""
        except httpx.HTTPStatusError as e:
            logger.error(f"Bedrock API error: {e.response.status_code}")
            return f"[AI Error: {e.response.status_code}]"
        except Exception as e:
            logger.error(f"Bedrock error: {e}")
            return f"[AI Error: {str(e)[:200]}]"

    async def select_best_template(
        self,
        templates: List[Dict],
        lead_data: Dict,
        soul: Dict,
        email_type: str = "cold_outreach",
    ) -> Optional[str]:
        """Choose the best template for a given lead using each template's description."""
        if not templates:
            return None
        if len(templates) == 1:
            return str(templates[0]["id"])

        options_text = "\n".join(
            f"[{i + 1}] \"{t['name']}\" — {t.get('description') or 'No description provided.'}"
            for i, t in enumerate(templates)
        )

        company   = lead_data.get("company_name") or lead_data.get("company") or lead_data.get("column00") or ""
        industry  = lead_data.get("industry", "")
        lead_name = lead_data.get("name") or lead_data.get("contact_name") or ""
        soul_name = soul.get("company_name") or soul.get("project_name") or ""

        prompt = f"""You are selecting the most appropriate email template for a lead.

LEAD CONTEXT:
- Lead / Contact: {lead_name}
- Company: {company}
- Industry: {industry}
- Email type: {email_type}

OUR COMPANY: {soul_name}

AVAILABLE TEMPLATES:
{options_text}

Which template number best fits this lead and email type?
Reply with ONLY a single integer (e.g. 1, 2, 3). No explanation."""

        raw = await self.chat([{"role": "user", "content": prompt}], temperature=0.0, max_tokens=20)
        raw_str = (raw or "").strip()
        logger.info(f"Template selection raw response: '{raw_str}'")

        m = re.search(r'\b(\d+)\b', raw_str)
        if m:
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(templates):
                chosen = templates[idx]
                logger.info(f"Template selected: [{idx + 1}] '{chosen['name']}' (id={chosen['id']})")
                return str(chosen["id"])

        logger.warning(f"Template selection failed to parse '{raw_str}', falling back to first template")
        return str(templates[0]["id"])

    async def generate_outreach_email(
        self,
        soul: Dict,
        lead_data: Dict,
        lead_summary: Optional[Dict],
        website_content: str,
        prior_emails: List[Dict],
        activity_notes: List[str],
        email_type: str,
        tone: str,
        custom_prompt: str = "",
        body_instruction: str = "",
        pipeline_stage: str = "",
        sender_name: str = "The Team",
        sender_company: str = "",
        sender_email: str = "",
        sender_title: str = "Outreach Specialist",
        template_subject: str = "",
        template_body: str = "",
        website_audit: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate a personalized outreach email.
        If template_subject/template_body are given, fill {[ai:...]} blocks inline.
        Otherwise, free-form generation.
        """
        if template_body:
            return await self._generate_from_template(
                soul=soul, lead_data=lead_data, lead_summary=lead_summary,
                website_content=website_content,
                email_type=email_type, tone=tone, sender_name=sender_name,
                sender_company=sender_company, sender_email=sender_email, sender_title=sender_title,
                template_subject=template_subject, template_body=template_body,
                custom_prompt=custom_prompt,
                body_instruction=body_instruction,
                prior_emails=prior_emails,
                website_audit=website_audit,
            )
        # ── Free-form generation (no template) ───────────────────────────────
        thread_section = ""
        if prior_emails:
            thread_parts = []
            for e in prior_emails:
                status_note = f" [STATUS: {e.get('status', 'draft')}]" if e.get("status") != "draft" else ""
                thread_parts.append(
                    f"--- Email #{e.get('version', '?')} ({e.get('email_type', 'unknown')}){status_note} ---\n"
                    f"Subject: {e.get('subject', '')}\n"
                    f"Body:\n{e.get('body', '')}\n"
                )
            thread_section = f"""
═══ PRIOR EMAIL THREAD ({len(prior_emails)} emails sent/drafted) ═══
{chr(10).join(thread_parts)}

IMPORTANT: This is email #{len(prior_emails) + 1} in the sequence. Do NOT repeat the same angles.
Reference prior emails naturally. If prior emails were sent with no reply, acknowledge the follow-up context.
"""

        activity_section = ""
        if activity_notes:
            activity_section = f"""
═══ RECENT ACTIVITY / NOTES ═══
{chr(10).join(f'• {note}' for note in activity_notes[:10])}
"""

        pipeline_section = ""
        if pipeline_stage:
            pipeline_section = f"\n═══ CURRENT PIPELINE STAGE ═══\n{pipeline_stage}\n"

        summary_section = ""
        if lead_summary:
            summary_section = f"""
═══ LEAD GTM INTELLIGENCE ═══
{json.dumps({k: v for k, v in lead_summary.items() if not k.startswith('_') and k not in ('crucial_pages', 'pages_analyzed')}, indent=2, default=str)}
"""

        # Extract recipient greeting (person first name -> company team -> there)
        lead_first, computed_greeting = build_recipient_greeting(lead_data)

        # Sender & company for signature (avoid duplicating company when sender_name matches)
        company_name = (sender_company or soul.get("company_name") or "").strip()
        signature_block = "\n    ".join(_build_signature_lines(sender_name, company_name))
        audit_section = _format_website_audit_section(website_audit, company_name)

        # Resolve company URLs for dynamic link placement in free-form generation
        company_urls = soul.get("company_urls") or {}
        main_website = company_urls.get("website") or soul.get("website_url") or ""
        demo_url = company_urls.get("demo") or (f"{main_website.rstrip('/')}/demo" if main_website else "")
        pricing_url = company_urls.get("pricing") or (f"{main_website.rstrip('/')}/pricing" if main_website else "")
        about_url = company_urls.get("about") or (f"{main_website.rstrip('/')}/about" if main_website else "")

        # Dynamic primary URL selection based on email_type
        if email_type == "cold_outreach":
            primary_url = demo_url or main_website
            cta_url_instruction = f"Optionally include our verified HTTPS link ({primary_url}) in a soft CTA, or keep the first cold outreach email completely link-free for higher inbox placement."
        elif email_type == "follow_up":
            primary_url = pricing_url or demo_url or main_website
            cta_url_instruction = f"Incorporate our pricing/plans or demo link ({primary_url}) in your CTA."
        elif email_type in ("re_engagement", "breakup"):
            primary_url = about_url or main_website
            cta_url_instruction = f"Do NOT push hard or include pricing/demo links. If linking, invite them softly to review our overview link ({primary_url})."
        else:
            primary_url = main_website
            cta_url_instruction = f"If providing a link in the CTA, use our website link ({primary_url})."

        assets_section = ""
        if primary_url:
            assets_section = f"""
═══ OUR COMPANY LINKS ═══
- Primary Call-To-Action Link: {primary_url}
- Company Website: {main_website}
"""

        prompt = f"""You are an elite B2B sales copywriter. Using our company's identity and everything we know about this lead, write a highly personalized {email_type.replace('_', ' ')} email.

═══ SENDER IDENTITY (you are writing as this person) ═══
- Your name: {sender_name}
- Company: {company_name}

═══ OUR COMPANY / PROJECT SOUL (who we are) ═══
{json.dumps({k: v for k, v in soul.items() if not k.startswith('_')}, indent=2, default=str)}
{assets_section}
═══ LEAD'S CRM DATA ═══
{json.dumps({k: v for k, v in lead_data.items() if not k.startswith('_')}, indent=2, default=str)}
{summary_section}
═══ LEAD'S WEBSITE CONTENT (key pages) ═══
{website_content[:12000] if website_content else 'No website content available.'}
{audit_section}{thread_section}{activity_section}{pipeline_section}
═══ EMAIL PARAMETERS ═══
- Type: {email_type.replace('_', ' ')}
- Tone: {tone}
{f'- Custom instructions: {custom_prompt}' if custom_prompt else ''}
- Email number in sequence: {len(prior_emails) + 1}

═══ WRITING RULES ═══
1. Write as a real human — NO templates, NO generic phrases like "I hope this email finds you well"
2. Reference SPECIFIC details from their website/data — not just the company name
3. Keep it concise: 3-5 short paragraphs max
4. Subject line: compelling, specific, under 60 characters — NOT generic
5. Include exactly ONE clear, low-friction CTA at the end. {cta_url_instruction if primary_url else ''}
6. Match the requested tone: {tone}
7. If this is a follow-up, DO NOT re-introduce yourself from scratch
8. Personalisation must feel natural, never forced or obvious
9. ALWAYS open the email body with a personalised greeting on its own line: "{computed_greeting}"
10. ALWAYS close with a signature block in this exact format:
    {signature_block}
11. NEVER output placeholder brackets, empty template fields, or placeholder text (like [Your Name], [Principal's Name], [First Name], or [Insert Date]). If a piece of information is missing, write the email naturally and conversationally without it.
12. DO NOT link to the lead's website or random third-party domains. When linking in the email, only use our verified company link ({primary_url}).

{_FORMATTING_RULES}

Return ONLY a valid JSON object with no surrounding text or markdown:
{{
  "subject": "Subject line here",
  "body": "Full email body here (use \\n for line breaks, \\n\\n between paragraphs)",
  "tone_used": "{tone}",
  "personalization_notes": "What specific lead details were referenced",
  "suggested_send_time": "Best time to send based on recipient context",
  "confidence_score": 85
}}"""

        result = await self.chat_with_usage([{"role": "user", "content": prompt}], temperature=0.6, max_tokens=3000)
        parsed = self._parse_json(result.text)
        if isinstance(parsed, dict) and parsed.get("body"):
            body_txt = str(parsed["body"]).strip()
            if computed_greeting != "Hi there,":
                body_txt = re.sub(r"^(?:hi|hello|dear)\s+there[,!]?\s*\n+", f"{computed_greeting}\n\n", body_txt, count=1, flags=re.IGNORECASE)
            body_txt = _post_process_body(
                body=body_txt,
                lead_first_name=lead_first,
                sender_first_name=sender_name,
                sender_company=company_name,
                greeting_line=computed_greeting,
            )
            parsed["body"] = _scrub_artifacts(body_txt)
            if parsed.get("subject"):
                parsed["subject"] = _sanitize_subject(_scrub_artifacts(str(parsed["subject"])))
        return parsed

    # ── Template-aware generation ─────────────────────────────────────────────
    async def _generate_from_template(
        self,
        soul: Dict, lead_data: Dict, lead_summary: Optional[Dict],
        website_content: str,
        email_type: str, tone: str, sender_name: str,
        sender_company: str, sender_email: str, sender_title: str,
        template_subject: str, template_body: str,
        custom_prompt: str = "",
        body_instruction: str = "",
        prior_emails: Optional[List[Dict]] = None,
        website_audit: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Fill {[ai: desc || instr1 | instr2]} blocks in the template scaffold.

        Each block becomes a numbered placeholder FILL_N. The LLM receives:
          - Full lead/soul context
          - The template scaffold with placeholders visible
          - Per-block specs: description + scoped instructions
        It returns delimiter-separated content for each placeholder.
        The placeholders are then substituted back into the scaffold.
        """
        prior_emails = prior_emails or []
        subj_blocks = _parse_ai_blocks(template_subject)
        body_blocks = _parse_ai_blocks(template_body)
        all_blocks = subj_blocks + body_blocks

        # Use simple alphanumeric placeholders — avoid [ ] which LLMs confuse with JSON arrays
        for i, b in enumerate(all_blocks):
            b['placeholder'] = f'FILL_{i + 1}'

        # Build scaffold (AI tokens → numbered placeholders)
        scaffold_subject = template_subject
        for b in subj_blocks:
            scaffold_subject = scaffold_subject.replace(b['original'], b['placeholder'], 1)

        scaffold_body = template_body
        for b in body_blocks:
            scaffold_body = scaffold_body.replace(b['original'], b['placeholder'], 1)

        # No AI blocks → return template as-is
        if not all_blocks:
            return {
                "subject": template_subject,
                "body": template_body,
                "tone_used": tone,
                "personalization_notes": "Template with no AI blocks — static content returned.",
                "confidence_score": 90,
            }

        # Build per-block spec section — each block fenced strictly to prevent cross-contamination
        block_specs_lines = []
        for b in all_blocks:
            # Header line clearly scopes this block
            line = f"[{b['placeholder']} ONLY] Write: \"{b['desc']}\""
            if b['instructions']:
                instrs_list = '; '.join(b['instructions'])
                line += f"\n    ↳ Scoped rule (applies to {b['placeholder']} ONLY, NOT to any other block): {instrs_list}"
            block_specs_lines.append(line)
        block_specs_text = '\n\n'.join(block_specs_lines)

        # Context helpers
        company_name = (sender_company or soul.get("company_name") or "").strip()
        audit_section = _format_website_audit_section(website_audit, company_name)

        summary_section = ""
        if lead_summary:
            summary_section = (
                "\n═══ LEAD GTM INTELLIGENCE ═══\n"
                + json.dumps(
                    {k: v for k, v in lead_summary.items()
                     if not k.startswith('_') and k not in ('crucial_pages', 'pages_analyzed')},
                    indent=2, default=str
                ) + "\n"
            )

        # Prior email thread context (so follow-up blocks are aware of previous emails)
        thread_section = ""
        if prior_emails:
            thread_parts = []
            for e in prior_emails:
                status_note = f" [STATUS: {e.get('status', 'draft')}]" if e.get("status") != "draft" else ""
                thread_parts.append(
                    f"--- Email #{e.get('version', '?')} ({e.get('email_type', 'unknown')}){status_note} ---\n"
                    f"Subject: {e.get('subject', '')}\n"
                    f"Body:\n{e.get('body', '')}\n"
                )
            thread_section = (
                f"\n═══ PRIOR EMAIL THREAD ({len(prior_emails)} emails sent/drafted) ═══\n"
                + chr(10).join(thread_parts)
                + f"\nIMPORTANT: This is email #{len(prior_emails) + 1} in the sequence. "
                  f"Do NOT repeat the same angles or re-introduce the sender from scratch.\n"
            )

        # Lead greeting awareness (prefer person name, else company team)
        lead_first, computed_greeting = build_recipient_greeting(lead_data)

        # Delimiter markers for output format
        fill_markers = '\n'.join(
            f"<<<{b['placeholder']}>>>\n(write the actual content for {b['placeholder']} here)"
            for b in all_blocks
        )

        prompt = f"""You are an elite B2B sales copywriter. Fill in the AI placeholder sections of this email template with highly personalized, compelling content that reads like it was written by a real human expert.

═══ SENDER IDENTITY ═══
- Name: {sender_name}
- Company: {company_name}

═══ COMPANY SOUL ═══
{json.dumps({k: v for k, v in soul.items() if not k.startswith('_')}, indent=2, default=str)}

═══ LEAD CRM DATA ═══
{json.dumps({k: v for k, v in lead_data.items() if not k.startswith('_')}, indent=2, default=str)}
{summary_section}
═══ LEAD WEBSITE ═══
{website_content[:12000] if website_content else 'Not available.'}
{audit_section}{thread_section}
═══ EMAIL PARAMETERS ═══
- Tone: {tone}
- Email type: {email_type}
- Lead first name: {lead_first}
{f'- Custom instructions: {custom_prompt}' if custom_prompt else ''}
{f'- GLOBAL BODY INSTRUCTION (applies to the entire email, all blocks): {body_instruction}' if body_instruction else ''}

═══ EMAIL TEMPLATE (with placeholders to fill) ═══
SUBJECT: {scaffold_subject}

BODY:
{scaffold_body}

═══ WHAT TO WRITE IN EACH PLACEHOLDER ═══
Each placeholder is a specific section of this email. Write ACTUAL email copy, not descriptions.
The template already handles the greeting ({computed_greeting}) and the sender sign-off. Your job is the CONTENT blocks only.

CRITICAL SCOPING RULE: Each placeholder below has its own rules. These rules are STRICTLY SCOPED to that placeholder only. You MUST NOT apply the rule of FILL_1 to FILL_2, or FILL_2 to FILL_3, etc. Each block is independent.

{block_specs_text}

═══ WRITING RULES ═══
1. Write as a real human — specific, personal, not generic. No "I hope this finds you well".
2. Reference concrete details from the lead data / website — at least one specific fact per email.
3. Match tone: {tone}.
4. Keep each block concise so it flows naturally with the surrounding template text.
5. If this is a follow-up (email type: {email_type}), do NOT repeat angles already used in prior emails.
6. Subject line placeholder (if any): make it specific to this lead, under 60 chars, curiosity-driving, and NEVER start cold outreach with fake "Re:"/"Fwd:" or promotional spam words.
7. CTA block (if any): ONE question only, low-friction, specific — e.g. "Would a 15-minute walkthrough make sense this week?"
8. NEVER repeat the opening greeting or write closing sign-offs ("Best,", "Best regards,") inside content blocks — the scaffold template handles the greeting and closing signature.
9. Write in a natural human voice that follows each placeholder block's instruction (including a brief sender/company intro if that block requests one).
10. Apply the GLOBAL BODY INSTRUCTION (if given above) as an overarching tone/style guide for all blocks combined.
11. ONLY cite numbers, ratings, review counts, and capabilities explicitly present in LEAD CRM DATA, WEBSITE AUDIT, COMPANY SOUL, or instructions — NEVER invent fake statistics (such as "40% more") or alter numbers.
12. WEBSITE AUDIT & 70/20/10 BALANCE: Treat LEAD WEBSITE AUDIT & OUTREACH STRATEGY strictly as weighted copy priorities — give ~70% of the email to {company_name or 'our team'}'s matched services, products, or past projects/case studies (matching the lead's specific pages from Matched Pages to Our Offerings / COMPANY SOUL catalog_items), ~20% to concrete Design/UX/conversion flaws found on their website, and at most ~10% (one brief clause) to load speed when slow. Never make load speed the whole email.

{_FORMATTING_RULES}

═══ REQUIRED OUTPUT FORMAT ═══
Output ONLY the placeholder blocks in this exact format, one after another:

{fill_markers}

Nothing else. No explanation, no JSON, no markdown outside of **bold** for emphasis."""

        result = await self.chat_with_usage([{"role": "user", "content": prompt}], temperature=0.6, max_tokens=2000)
        raw = result.text
        logger.info(f"Template AI fill raw (first 600 chars): {(raw or '')[:600]}")

        # Parse delimiter-based response: <<<FILL_N>>>\ncontent
        filled = self._parse_delimiter_response(raw or "", all_blocks)

        sender_first, sender_last = _split_sender_name(sender_name)

        final_subject = scaffold_subject
        final_body = scaffold_body
        for b in all_blocks:
            generated = filled.get(b['placeholder'], '').strip()
            if not generated or generated == b['desc']:
                # IMPORTANT: Never write the raw AI-block description into the email body.
                # Use empty string so the template renders without the literal instruction text.
                logger.warning(f"Placeholder {b['placeholder']} not filled — leaving blank (desc was: '{b['desc'][:60]}...')")
                generated = ''
            else:
                generated = _clean_block_content(generated, sender_first, sender_name, sender_company)
            final_subject = final_subject.replace(b['placeholder'], generated, 1)
            final_body = final_body.replace(b['placeholder'], generated, 1)

        # Safety-net post-processing: ensure greeting and sign-off are present
        if computed_greeting != "Hi there,":
            final_body = re.sub(
                r"^(?:hi|hello|dear)\s+there[,!]?\s*\n+",
                f"{computed_greeting}\n\n",
                final_body.lstrip(),
                count=1,
                flags=re.IGNORECASE,
            )
        sender_signoff_name = (
            sender_name
            if company_name and sender_name.strip().lower() == company_name.lower()
            else sender_first
        )
        final_body = _post_process_body(
            body=final_body,
            lead_first_name=lead_first,
            sender_first_name=sender_signoff_name,
            sender_company=company_name,
            greeting_line=computed_greeting,
        )

        # Final scrub: remove any FILL_N / <<<>>> artifacts the LLM left behind
        final_body = _scrub_artifacts(final_body)

        # Sanitize subject — strip non-breaking spaces, extra whitespace, CRM id artifacts
        final_subject = _sanitize_subject(_scrub_artifacts(final_subject))

        return {
            "subject": final_subject,
            "body": final_body,
            "tone_used": tone,
            "personalization_notes": f"Template-based: {len(all_blocks)} AI block(s) filled.",
            "confidence_score": 85,
        }

    def _parse_delimiter_response(self, text: str, blocks: list) -> dict:
        """Parse <<<FILL_N>>>\ncontent delimiter format from LLM response."""
        result = {}
        for b in blocks:
            ph = re.escape(b['placeholder'])
            # Lookahead for any <<<TAG>>> to gracefully stop on <<<END>>> or next blocks
            pattern = re.compile(
                rf'<<<{ph}>>>\s*\n(.*?)(?=<<<[A-Z0-9_]+>>>|\Z)',
                re.DOTALL | re.IGNORECASE
            )
            m = pattern.search(text)
            if m:
                content = m.group(1).strip()
                if content and '(write the actual content' not in content.lower():
                    result[b['placeholder']] = content
                    logger.info(f"Parsed {b['placeholder']}: '{content[:80]}'")
        return result

    def _parse_json(self, text: str) -> Any:
        import re
        clean = text.strip()

        # Strip leading prose before a ``` block
        if "```" in clean:
            parts = clean.split("```")
            for part in parts:
                candidate = part.strip()
                if candidate.lower().startswith("json"):
                    candidate = candidate[4:].strip()
                if candidate.startswith("{"):
                    clean = candidate
                    break

        # If still not starting with {, find the first JSON object
        if not clean.startswith("{"):
            start = clean.find("{")
            if start != -1:
                clean = clean[start:]

        try:
            return json.loads(clean)
        except json.JSONDecodeError:
            # Last resort: regex-extract individual fields from partial/truncated JSON
            result = {}
            for field in ("subject", "body", "tone_used", "personalization_notes", "suggested_send_time"):
                m = re.search(rf'"{field}"\s*:\s*"(.*?)"(?=\s*[,}}])', clean, re.DOTALL)
                if m:
                    result[field] = m.group(1).replace("\\n", "\n").replace('\\"', '"')
            score_m = re.search(r'"confidence_score"\s*:\s*(\d+)', clean)
            if score_m:
                result["confidence_score"] = int(score_m.group(1))
            if result.get("subject") or result.get("body"):
                logger.warning(f"JSON parse used regex fallback — partial recovery succeeded")
                return result
            logger.error(f"JSON parse failed entirely. Raw snippet: {text[:300]}")
            return {"raw_text": text}


bedrock_ai = BedrockAIProvider()
