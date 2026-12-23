"""
Email Service - Email Templates API
CRUD, preview, variable discovery, and copy-across-campaigns for templates.
"""
import re
import asyncio
import uuid
from datetime import datetime
from typing import Any, Dict, Optional, List
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
import json
from app.services.email_queue_service import EmailQueueService
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.core.aop_billing import auto_bill_ai_tokens
from app.core.auth import get_current_user, ServiceUser
from app.models.email_template import EmailTemplate
from app.gtmr_client import gtmr_client

router = APIRouter(prefix="/api/templates", tags=["Email Templates"])

# ── Preview Strategy ──────────────────────────────────────────
# Set to "sync" for direct response, "async" for background job + polling.
# Toggle this single flag to switch between strategies.
PREVIEW_STRATEGY = "sync"  # "sync" | "async"


# ── Schemas ──────────────────────────────────────────────────

class TemplateCreateRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    email_type: str = "cold_outreach"
    subject: str
    body: str
    tone: str = "professional"
    project_id: Optional[str] = None   # None = org-wide template
    body_instruction: Optional[str] = ""  # Global instruction applied to all AI blocks in this template
    company_name: Optional[str] = ""  # Optional per-template sender company override (e.g. Tech / Automation)
    sender_name: Optional[str] = ""  # Optional per-template sender person name override (e.g. Gokul)
    document_config: Optional[Dict[str, Any]] = None


class TemplateUpdateRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    email_type: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    tone: Optional[str] = None
    is_active: Optional[bool] = None
    body_instruction: Optional[str] = None  # Global instruction applied to all AI blocks
    company_name: Optional[str] = None  # Optional per-template sender company override
    sender_name: Optional[str] = None  # Optional per-template sender person name override
    document_config: Optional[Dict[str, Any]] = None


class TemplateResponse(BaseModel):
    id: UUID
    client_id: UUID
    project_id: Optional[UUID]
    name: str
    description: Optional[str]
    email_type: str
    subject: str
    body: str
    tone: str
    variables: List[str]
    document_config: Optional[Dict[str, Any]] = {}
    is_active: bool
    is_preset: bool
    created_by: Optional[UUID]
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class TemplatePreviewRequest(BaseModel):
    record_id: str
    project_id: str


class CopyTemplatesRequest(BaseModel):
    source_project_id: Optional[str] = None   # None = copy from org-wide templates
    target_project_id: str
    template_ids: Optional[List[str]] = None   # None = copy all active templates


# ── Helpers ──────────────────────────────────────────────────

_VAR_RE = re.compile(r"\{\{(\w+)\}\}")


def _extract_variables(subject: str, body: str) -> List[str]:
    """Extract all {{variable}} names from subject + body."""
    found = set(_VAR_RE.findall(subject)) | set(_VAR_RE.findall(body))
    return sorted(found)


def _build_substitution_context(lead_data: dict, sender_name: str = "") -> dict:
    """
    Build the full variable substitution context for a template render.
    Merges (in priority order):
      1. Lead / CRM record fields  (e.g. company_name, website, phone)
      2. Sender-derived fields     (sender_first_name, sender_last_name, sender_name)
      3. Computed / convenience    (recipient_first_name, greeting)

    Any new variable type should be added here — all substitution paths
    call this function so the fix only ever needs to happen once.
    """
    ctx: dict = {k: v for k, v in lead_data.items() if not k.startswith("_") and v is not None}

    # ── Sender variables ───────────────────────────────────────────────
    from app.core.ai_provider import _split_sender_name
    sender_first, sender_last = _split_sender_name(sender_name)
    ctx.setdefault("sender_name",       sender_name or "")
    ctx.setdefault("sender_full_name",  sender_name or "")   # alias: {{sender_full_name}} → same as sender_name
    ctx.setdefault("sender_first_name", sender_first)
    ctx.setdefault("sender_last_name",  sender_last)

    # ── Recipient / lead name helpers ─────────────────────────────────
    from app.core.ai_provider import build_recipient_greeting
    lead_name = (
        lead_data.get("name") or
        lead_data.get("contact_name") or
        lead_data.get("first_name") or ""
    ).strip()
    if lead_name.lower() == "there":
        lead_name = ""
    lead_first, computed_greeting = build_recipient_greeting(ctx)
    lead_last  = lead_name.split()[-1] if len(lead_name.split()) > 1 else ""

    ctx.setdefault("recipient_first_name", lead_first)
    ctx.setdefault("recipient_last_name",  lead_last)
    ctx.setdefault("recipient_name",       lead_name or "there")
    ctx["greeting"] = computed_greeting   # prefer person name, else company team, else Hi there,

    # ── Company URL variables ──────────────────────────────────────────
    company_website = ctx.get("website") or ""
    ctx.setdefault("demo_url",        f"{company_website.rstrip('/')}/demo" if company_website else "https://example.com/demo")
    ctx.setdefault("pricing_url",     f"{company_website.rstrip('/')}/pricing" if company_website else "https://example.com/pricing")
    ctx.setdefault("about_url",       f"{company_website.rstrip('/')}/about" if company_website else "https://example.com/about")
    ctx.setdefault("website_url",     company_website or "https://example.com")
    ctx.setdefault("company_website", company_website or "https://example.com")
    ctx.setdefault("booking_url",     "https://cal.com/meeting")

    return ctx


def apply_template_company_override(
    soul: Optional[dict],
    default_sender_company: str,
    template_company_name: str,
) -> tuple[dict, str, str]:
    """Apply an optional per-template sender company override to soul and AI instructions."""
    override = (template_company_name or "").strip()
    base_soul = dict(soul or {})
    if not override:
        eff_company = (default_sender_company or base_soul.get("company_name") or "").strip()
        return base_soul, eff_company, ""

    old_company = (base_soul.get("company_name") or default_sender_company or "").strip()
    base_soul["company_name"] = override
    if old_company and old_company.lower() != override.lower():
        pattern = re.compile(re.escape(old_company), re.IGNORECASE)
        for key in ("tagline", "summary", "value_proposition"):
            val = base_soul.get(key)
            if isinstance(val, str) and val:
                base_soul[key] = pattern.sub(override, val)

    never_clause = (
        f' (never "{old_company}")'
        if old_company and old_company.lower() != override.lower()
        else ""
    )
    company_instr = (
        f'Represent our company strictly as "{override}" throughout this email and signature. '
        f'Always refer to our company as "{override}"{never_clause}.'
    )
    return base_soul, override, company_instr


def apply_template_sender_override(
    default_sender_name: str,
    template_sender_name: str,
    template_body: str = "",
    effective_company: str = "",
) -> tuple[str, str, str]:
    """Apply an optional per-template sender person name override (e.g. 'Gokul')."""
    override = (template_sender_name or "").strip()
    if not override:
        return default_sender_name, template_body, ""

    first_name = override.split()[0]
    updated_body = template_body or ""
    if updated_body:
        # Update hardcoded intro patterns like `"Rex from {{sender_company}}"` -> `"Gokul from {{sender_company}}"`
        updated_body = re.sub(
            r'(["\'])\s*[A-Za-z][A-Za-z.\'-]{0,30}(\s+from\s+\{\{sender_company\}\})',
            rf"\1{first_name}\2",
            updated_body,
        )
        # Update static trailing sign-off name like `Best regards,\nRex` -> `Best regards,\nGokul`
        updated_body = re.sub(
            r"(?im)(^(?:best regards|best|regards|warm regards|kind regards|thanks|thank you|sincerely|cheers),?\s*\r?\n)([^\r\n\{\[]+?)(?=\s*\Z)",
            rf"\1{override}",
            updated_body,
        )

    from_phrase = f'"{first_name} from {effective_company}"' if effective_company else f'"{first_name}"'
    sender_instr = (
        f'CRITICAL OVERRIDE: The sender person name is strictly "{override}" (first name "{first_name}"). '
        f'Always introduce yourself as {from_phrase} and sign off strictly as "{override}". '
        f'Ignore and override any other sender person name mentioned in earlier instructions or examples.'
    )
    return override, updated_body, sender_instr


def _render_template(subject: str, body: str, data: dict) -> tuple[str, list]:
    """
    Substitute {{field_key}} placeholders with actual record values.
    Returns (rendered_subject, rendered_body, unresolved_variables).
    """
    rendered_subject = subject
    rendered_body = body
    unresolved = []

    all_vars = _extract_variables(subject, body)
    for var in all_vars:
        value = data.get(var)
        if value is not None:
            rendered_subject = rendered_subject.replace(f"{{{{{var}}}}}", str(value))
            rendered_body = rendered_body.replace(f"{{{{{var}}}}}", str(value))
        else:
            unresolved.append(var)

    return rendered_subject, rendered_body, unresolved


async def _get_template(db: AsyncSession, template_id: UUID, client_id: UUID) -> EmailTemplate:
    result = await db.execute(
        select(EmailTemplate).where(
            EmailTemplate.id == template_id,
            EmailTemplate.client_id == client_id,
        )
    )
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Template not found")
    return t




# ── Endpoints ────────────────────────────────────────────────

@router.get("/")
async def list_templates(
    project_id: Optional[str] = Query(None, description="Filter by campaign. Returns campaign-specific + org-wide templates."),
    email_type: Optional[str] = Query(None),
    include_inactive: bool = False,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    List templates. If project_id is given, returns:
      - Campaign-specific templates for that project
      - Org-wide templates (project_id IS NULL) as shared library
    """
    query = select(EmailTemplate).where(EmailTemplate.client_id == user.client_id)

    if project_id:
        # Campaign templates + org-wide shared
        query = query.where(
            or_(
                EmailTemplate.project_id == uuid.UUID(project_id),
                EmailTemplate.project_id == None,
            )
        )
    # No project_id → return all (org-wide + all campaigns)

    if email_type:
        query = query.where(EmailTemplate.email_type == email_type)
    if not include_inactive:
        query = query.where(EmailTemplate.is_active == True)

    query = query.order_by(EmailTemplate.created_at.desc())
    result = await db.execute(query)
    templates = result.scalars().all()
    return {"templates": templates, "total": len(templates)}


@router.post("/")
async def create_template(
    req: TemplateCreateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new email template (org-wide if no project_id, campaign-specific if project_id given)."""
    variables = _extract_variables(req.subject, req.body)
    # Store body_instruction + company_name + attachment config in document_config (no migration needed — JSONB field)
    doc_cfg = dict(req.document_config or {})
    if req.body_instruction is not None:
        doc_cfg["body_instruction"] = req.body_instruction or ""
    else:
        doc_cfg.setdefault("body_instruction", "")
    if req.company_name is not None:
        doc_cfg["company_name"] = req.company_name.strip()
    else:
        doc_cfg.setdefault("company_name", "")
    if req.sender_name is not None:
        doc_cfg["sender_name"] = req.sender_name.strip()
    else:
        doc_cfg.setdefault("sender_name", "")
    t = EmailTemplate(
        client_id=user.client_id,
        project_id=uuid.UUID(req.project_id) if req.project_id else None,
        name=req.name,
        description=req.description or "",
        email_type=req.email_type,
        subject=req.subject,
        body=req.body,
        tone=req.tone,
        variables=variables,
        document_config=doc_cfg,
        is_active=True,
        is_preset=False,
        created_by=user.id,
    )
    db.add(t)
    await db.flush()
    await db.refresh(t)
    return t


@router.get("/variables")
async def get_template_variables(
    project_id: Optional[str] = Query(None, description="Campaign (project) ID to fetch field list for"),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return available {{variable}} names for a campaign.
    Fetches FieldDefinition list from gtmer-core-api, or falls back to local lead fields.
    """
    token = await gtmr_client.get_service_token(str(user.client_id)) if project_id else None
    if token and project_id:
        try:
            api_url = await gtmr_client._get_api_url()
            import httpx
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                resp = await client.get(
                    f"{api_url}/fields/?project_id={project_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                data = resp.json()
            fields = data.get("fields", []) if isinstance(data, dict) else data
            return {
                "project_id": project_id,
                "variables": [
                    {
                        "key": f.get("field_key"),
                        "label": f.get("display_name", f.get("field_key")),
                        "type": f.get("field_type", "text"),
                        "placeholder": f"{{{{{f.get('field_key')}}}}}",
                    }
                    for f in fields
                    if f.get("field_key")
                ],
            }
        except Exception:
            pass

    # Standalone local variable fallback
    from app.models.local_lead import LocalLead
    base_vars = [
        ("first_name", "First Name", "text"),
        ("name", "Full Name", "text"),
        ("email", "Email", "email"),
        ("company_name", "Company Name", "text"),
        ("country", "Country", "text"),
        ("timezone", "Timezone", "text"),
        ("sender_name", "Sender Name", "text"),
        ("sender_company", "Sender Company", "text"),
        ("greeting", "Greeting", "text"),
        ("website_status", "Website Quality Status", "text"),
        ("website_score", "Website Audit Score", "text"),
        ("website_issues", "Website Issues Found", "text"),
        ("website_improvements", "Website Improvements", "text"),
        ("business_needs", "Identified Business Needs", "text"),
        ("outreach_angle", "Outreach Angle", "text"),
    ]
    seen_keys = {k for k, _, _ in base_vars}
    q = select(LocalLead).where(LocalLead.client_id == user.client_id).limit(50)
    for lead in (await db.execute(q)).scalars().all():
        for ck in (lead.custom_fields or {}).keys():
            if not str(ck).startswith("_") and ck not in seen_keys:
                seen_keys.add(ck)
                base_vars.append((ck, ck.replace("_", " ").title(), "text"))

    return {
        "project_id": project_id or "",
        "variables": [
            {"key": k, "label": lbl, "type": typ, "placeholder": f"{{{{{k}}}}}"}
            for k, lbl, typ in base_vars
        ],
    }


@router.get("/{template_id}")
async def get_template(
    template_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _get_template(db, template_id, user.client_id)


@router.put("/{template_id}")
async def update_template(
    template_id: UUID,
    req: TemplateUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await _get_template(db, template_id, user.client_id)
    update_data = req.model_dump(exclude_unset=True)
    # Merge document_config, body_instruction, company_name, and sender_name without dropping existing keys
    incoming_doc_cfg = update_data.pop("document_config", None)
    body_instruction = update_data.pop("body_instruction", None)
    company_name = update_data.pop("company_name", None)
    sender_name = update_data.pop("sender_name", None)
    for field, value in update_data.items():
        setattr(t, field, value)
    if incoming_doc_cfg is not None or body_instruction is not None or company_name is not None or sender_name is not None:
        current_cfg = dict(t.document_config or {})
        if isinstance(incoming_doc_cfg, dict):
            current_cfg.update(incoming_doc_cfg)
        if body_instruction is not None:
            current_cfg["body_instruction"] = body_instruction
        if company_name is not None:
            current_cfg["company_name"] = company_name.strip()
        if sender_name is not None:
            current_cfg["sender_name"] = sender_name.strip()
        t.document_config = current_cfg
    # Re-extract variables if subject or body changed
    if req.subject is not None or req.body is not None:
        t.variables = _extract_variables(t.subject, t.body)
    await db.flush()
    await db.refresh(t)
    return t


@router.patch("/{template_id}/toggle")
async def toggle_template(
    template_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Toggle active/inactive state of a template."""
    t = await _get_template(db, template_id, user.client_id)
    t.is_active = not t.is_active
    await db.flush()
    return {"id": str(t.id), "is_active": t.is_active}


@router.delete("/{template_id}")
async def delete_template(
    template_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await _get_template(db, template_id, user.client_id)
    await db.delete(t)
    return {"status": "deleted", "id": str(template_id)}


async def _resolve_preview_context(
    db: AsyncSession, client_id: UUID, project_id: str, record_id: str
) -> tuple[dict, Optional[dict], str]:
    """Resolve (lead_data, soul, sender_name) from LocalLead first, else gtmer-core-api."""
    from app.models.local_lead import LocalLead
    from app.models.sender_identity import SenderIdentity

    local_lead = None
    try:
        rid_uuid = UUID(str(record_id))
        local_lead = (await db.execute(
            select(LocalLead).where(LocalLead.id == rid_uuid, LocalLead.client_id == client_id).limit(1)
        )).scalar_one_or_none()
    except Exception:
        local_lead = None

    token = await gtmr_client.get_service_token(str(client_id))
    lead_data: Optional[dict] = None
    soul: Optional[dict] = None
    sender_name = ""

    if local_lead:
        full_name = (local_lead.name or "").strip()
        first_name = full_name.split()[0] if full_name else ""
        lead_data = {
            "name": full_name,
            "first_name": first_name,
            "email": local_lead.email,
            "company_name": local_lead.company_name,
            "country": local_lead.country,
            "timezone": local_lead.timezone,
            **(local_lead.custom_fields or {}),
        }
    elif token:
        record_data = await gtmr_client.get_record(project_id, record_id, token)
        if record_data:
            if isinstance(record_data, dict) and "record" in record_data:
                record_data = record_data["record"]
            lead_data = record_data.get("data", record_data)

    if token:
        try:
            soul = await gtmr_client.get_soul(project_id, token)
        except Exception:
            soul = None
        try:
            sender_name = await gtmr_client.get_sender_name(token)
        except Exception:
            sender_name = ""

    if not sender_name:
        snd = (await db.execute(
            select(SenderIdentity)
            .where(SenderIdentity.client_id == client_id, SenderIdentity.is_active == True)
            .limit(1)
        )).scalar_one_or_none()
        sender_name = (snd.display_name or snd.email.split("@")[0]) if snd else "Alex"

    if not soul:
        from app.services.soul_service import SoulService
        soul = await SoulService.resolve_standalone_soul(db, client_id, fallback_company_name=sender_name)

    return lead_data or {}, soul, sender_name


@router.post("/{template_id}/preview")
@auto_bill_ai_tokens("email_ai")
async def preview_template(
    template_id: UUID,
    req: TemplatePreviewRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Render a template with lead data from LocalLead or gtmer-core-api."""
    t = await _get_template(db, template_id, user.client_id)
    data_fields, soul, sender_name = await _resolve_preview_context(
        db, user.client_id, req.project_id, req.record_id
    )
    if not data_fields:
        raise HTTPException(404, "Record not found in local leads or gtmer-core-api")

    tpl_company_name = ((t.document_config or {}).get("company_name") or "").strip()
    tpl_sender_name = ((t.document_config or {}).get("sender_name") or "").strip()
    effective_company = tpl_company_name or ((soul or {}).get("company_name") or "").strip()
    effective_sender_name, preview_body, _ = apply_template_sender_override(
        sender_name, tpl_sender_name, t.body or "", effective_company=effective_company
    )
    subst_ctx = _build_substitution_context(data_fields, sender_name=effective_sender_name)
    subst_ctx["sender_company"] = effective_company
    rendered_subject, rendered_body, unresolved = _render_template(t.subject, preview_body, subst_ctx)

    return {
        "template_id": str(template_id),
        "record_id": req.record_id,
        "rendered_subject": rendered_subject,
        "rendered_body": rendered_body,
        "unresolved_variables": unresolved,
        "resolved_count": len(t.variables) - len(unresolved),
    }


async def _get_redis():
    """Reuse the singleton Redis connection from EmailQueueService."""
    return await EmailQueueService.get_redis()

async def _generate_preview_result(
    template_id: UUID,
    req: TemplatePreviewRequest,
    client_id: UUID,
    email_type: str,
    tone: str,
    template_subject: str = "",
    template_body: str = "",
    body_instruction: str = "",
    template_company_name: str = "",
    template_sender_name: str = "",
):
    """
    Core preview logic — shared by both sync and async strategies.
    Returns the result dict on success, raises Exception on failure.
    """
    from app.core.ai_provider import bedrock_ai
    from app.database import AsyncSessionFactory

    async with AsyncSessionFactory() as db:
        lead_data, soul, sender_name = await _resolve_preview_context(
            db, client_id, req.project_id, req.record_id
        )
        if not lead_data:
            raise Exception("The selected record could not be found in local leads or gtmer-core-api.")
        if not soul:
            from app.services.soul_service import SoulService
            soul = await SoulService.resolve_standalone_soul(db, client_id, fallback_company_name=sender_name)

    # 3. Website content (best-effort when token is available)
    website_content = ""
    website_audit = lead_data.get("_website_audit") if isinstance(lead_data.get("_website_audit"), dict) else None
    fc = lead_data.get("_firecrawl", {})
    website_id = fc.get("firecrawl_website_id") if isinstance(fc, dict) else None
    if website_id:
        try:
            token = await gtmr_client.get_service_token(str(client_id))
            pages = await gtmr_client.get_website_pages(website_id, token) if token else []
            if pages:
                page_tasks = [gtmr_client.get_page_content(p.get("id"), token) for p in pages[:4]]
                page_results = await asyncio.gather(*page_tasks)
                content_parts = []
                for page_data in page_results:
                    if page_data:
                        md = page_data.get("markdown", "")
                        if md:
                            content_parts.append(f"## {page_data.get('title', 'Page')}\n{md[:1200]}")
                website_content = "\n\n---\n\n".join(content_parts)
        except Exception:
            pass  # non-fatal

    if not website_audit or not website_content:
        try:
            from app.models.local_lead import LocalLead
            from app.services.lead_website_analyzer import LeadWebsiteAnalyzer
            async with AsyncSessionFactory() as adb:
                try:
                    rid_uuid = UUID(str(req.record_id))
                except ValueError:
                    rid_uuid = None
                if rid_uuid:
                    local_lead = (await adb.execute(
                        select(LocalLead).where(LocalLead.id == rid_uuid, LocalLead.client_id == client_id).limit(1)
                    )).scalar_one_or_none()
                    if local_lead:
                        website_audit, analyzed_text = await LeadWebsiteAnalyzer.ensure_lead_audit(
                            adb, local_lead, soul=soul
                        )
                        await adb.commit()
                        if analyzed_text and not website_content:
                            website_content = analyzed_text
                        if isinstance(local_lead.custom_fields, dict) and local_lead.custom_fields.get("_soul_summary"):
                            lead_data["_soul_summary"] = local_lead.custom_fields["_soul_summary"]
        except Exception:
            pass

    lead_summary = lead_data.get("_soul_summary")

    # 6. Build full substitution context (lead + sender + computed variables)
    #    Keeps {[ai:...]} tokens intact — only {{var}} tokens are resolved here.
    from app.core.ai_provider import _substitute_vars
    soul, sender_company, company_instr = apply_template_company_override(
        soul, (soul.get("company_name") or "").strip(), template_company_name
    )
    sender_name, template_body, sender_instr = apply_template_sender_override(
        sender_name, template_sender_name, template_body, effective_company=sender_company
    )
    effective_body_instruction = " | ".join(filter(None, [body_instruction or "", company_instr, sender_instr]))
    subst_ctx = _build_substitution_context(lead_data, sender_name=sender_name)
    subst_ctx["sender_company"] = sender_company
    subst_ctx.setdefault("website_status", (website_audit or {}).get("quality_status", ""))
    subst_ctx.setdefault("website_score", str((website_audit or {}).get("score", "")))
    subst_ctx.setdefault("website_issues", "; ".join((website_audit or {}).get("issues_found") or []))
    subst_ctx.setdefault("website_improvements", "; ".join((website_audit or {}).get("suggested_improvements") or []))
    subst_ctx.setdefault("business_needs", "; ".join((website_audit or {}).get("identified_needs") or []))
    subst_ctx.setdefault("outreach_angle", (website_audit or {}).get("outreach_angle", ""))
    rendered_subject = _substitute_vars(template_subject, subst_ctx)
    rendered_body    = _substitute_vars(template_body,    subst_ctx)

    # 7. Run AI — template-aware if template body provided, free-form otherwise
    email_data = await bedrock_ai.generate_outreach_email(
        soul=soul,
        lead_data=lead_data,
        lead_summary=lead_summary,
        website_content=website_content,
        prior_emails=[],
        activity_notes=[],
        email_type=email_type or "cold_outreach",
        tone=tone or "professional",
        custom_prompt="",
        body_instruction=effective_body_instruction,
        pipeline_stage="",
        sender_name=sender_name,
        sender_company=sender_company,
        template_subject=rendered_subject,
        template_body=rendered_body,
        website_audit=website_audit,
    )

    return {
        "template_id": str(template_id),
        "record_id": req.record_id,
        "rendered_subject": email_data.get("subject", ""),
        "rendered_body":    email_data.get("body", ""),
        "tone_used":        email_data.get("tone_used", tone),
        "confidence_score": email_data.get("confidence_score", 0),
        "personalization_notes": email_data.get("personalization_notes", ""),
        "is_preview": True,
    }


@auto_bill_ai_tokens("email_ai")
async def _run_preview_job(
    job_id: str,
    template_id: UUID,
    req: TemplatePreviewRequest,
    client_id: UUID,
    email_type: str,
    tone: str,
    template_subject: str = "",
    template_body: str = "",
    body_instruction: str = "",
    template_company_name: str = "",
    template_sender_name: str = "",
):
    """Async strategy: runs preview in background, writes result to Redis."""
    import logging
    logger = logging.getLogger(__name__)
    try:
        r = await _get_redis()
    except Exception as e:
        logger.error(f"Preview job {job_id}: Redis connection failed: {e}")
        return  # Can't write status without Redis — job will stay "processing" and expire

    try:
        result = await _generate_preview_result(
            template_id=template_id,
            req=req,
            client_id=client_id,
            email_type=email_type,
            tone=tone,
            template_subject=template_subject,
            template_body=template_body,
            body_instruction=body_instruction,
            template_company_name=template_company_name,
            template_sender_name=template_sender_name,
        )
        await r.setex(f"gtmr:preview_job:{job_id}", 300, json.dumps({"status": "completed", "result": result}))
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Preview job {job_id} failed: {error_msg}")
        try:
            await r.setex(f"gtmr:preview_job:{job_id}", 300, json.dumps({"status": "failed", "error": error_msg}))
        except Exception:
            logger.error(f"Preview job {job_id}: Could not write failure status to Redis")

@router.post("/{template_id}/generate-preview")
@auto_bill_ai_tokens("email_ai")
async def generate_preview_email(
    template_id: UUID,
    req: TemplatePreviewRequest,
    background_tasks: BackgroundTasks,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Dry-run AI email generation for a template + record.
    Supports two strategies controlled by PREVIEW_STRATEGY:
      - "sync":  Runs inline and returns the result directly.
      - "async": Runs in background; returns a job_id for polling.
    The response always includes a "strategy" field so the frontend
    knows which mode was used.
    """
    try:
        t = await _get_template(db, template_id, user.client_id)
        tpl_body_instr = (t.document_config or {}).get("body_instruction", "") or ""
        tpl_company_name = ((t.document_config or {}).get("company_name") or "").strip()
        tpl_sender_name = ((t.document_config or {}).get("sender_name") or "").strip()

        if PREVIEW_STRATEGY == "sync":
            # ── Synchronous strategy: run inline, return result directly ──
            result = await _generate_preview_result(
                template_id=template_id,
                req=req,
                client_id=user.client_id,
                email_type=t.email_type,
                tone=t.tone,
                template_subject=t.subject or "",
                template_body=t.body or "",
                body_instruction=tpl_body_instr,
                template_company_name=tpl_company_name,
                template_sender_name=tpl_sender_name,
            )
            return {"strategy": "sync", "status": "completed", "result": result}
        else:
            # ── Async strategy: background job + Redis polling ──
            job_id = str(uuid.uuid4())
            r = await _get_redis()
            await r.setex(f"gtmr:preview_job:{job_id}", 300, json.dumps({"status": "processing"}))

            background_tasks.add_task(
                _run_preview_job,
                job_id=job_id,
                template_id=template_id,
                req=req,
                client_id=user.client_id,
                email_type=t.email_type,
                tone=t.tone,
                template_subject=t.subject or "",
                template_body=t.body or "",
                body_instruction=tpl_body_instr,
                template_company_name=tpl_company_name,
                template_sender_name=tpl_sender_name,
            )
            return {"strategy": "async", "job_id": job_id, "status": "processing"}
    except HTTPException:
        raise  # Let FastAPI handle 404s etc.
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not start preview: {str(e)}")

@router.get("/preview-job/{job_id}")
async def get_preview_job_status(job_id: str, user: ServiceUser = Depends(get_current_user)):
    r = await _get_redis()
    data = await r.get(f"gtmr:preview_job:{job_id}")
    if not data:
        raise HTTPException(404, "Job not found or expired")
    return json.loads(data)


# ── Copy Templates Across Campaigns ──────────────────────────

@router.post("/copy")
async def copy_templates(
    req: CopyTemplatesRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Clone templates from one campaign (or org-wide) to a target campaign.
    Creates independent copies — original templates are never modified.
    Safe to call at any time — only copies config, never touches lead data.
    """
    query = select(EmailTemplate).where(
        EmailTemplate.client_id == user.client_id,
        EmailTemplate.is_active == True,
    )

    if req.source_project_id:
        # Copy from specific campaign (campaign-specific + org-wide)
        query = query.where(
            or_(
                EmailTemplate.project_id == uuid.UUID(req.source_project_id),
                EmailTemplate.project_id == None,
            )
        )
    else:
        # Copy only org-wide templates
        query = query.where(EmailTemplate.project_id == None)

    if req.template_ids:
        query = query.where(
            EmailTemplate.id.in_([uuid.UUID(tid) for tid in req.template_ids])
        )

    result = await db.execute(query)
    source_templates = result.scalars().all()

    new_ids = []
    for src in source_templates:
        new_t = EmailTemplate(
            client_id=user.client_id,
            project_id=uuid.UUID(req.target_project_id),
            name=f"{src.name} (copy)" if src.project_id is None else src.name,
            description=src.description,
            email_type=src.email_type,
            subject=src.subject,
            body=src.body,
            tone=src.tone,
            variables=src.variables,
            document_config=dict(src.document_config or {}),
            is_active=True,
            is_preset=False,
            created_by=user.id,
        )
        db.add(new_t)
        await db.flush()
        new_ids.append(str(new_t.id))

    return {
        "status": "copied",
        "source_project_id": req.source_project_id,
        "target_project_id": req.target_project_id,
        "templates_copied": len(new_ids),
        "template_ids_created": new_ids,
    }
