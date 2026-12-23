"""
GTMR Email Service - Standalone Leads / Contacts API
Allows managing recipient leads locally without an external CRM / core API.
"""
import asyncio
import csv
import io
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import ServiceUser, get_current_user
from app.database import get_db
from app.models.local_lead import LocalLead

router = APIRouter(prefix="/api/leads", tags=["Leads (Standalone)"])

DEFAULT_STANDALONE_PROJECT_ID = UUID("00000000-0000-0000-0000-000000000000")


class LeadCreateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    name: str = Field(default="", max_length=255)
    company_name: str = Field(default="", max_length=255)
    country: str = Field(default="", max_length=100)
    timezone: str = Field(default="", max_length=100)
    consent: bool = True
    project_id: Optional[UUID] = None
    custom_fields: Dict[str, Any] = Field(default_factory=dict)


class LeadUpdateRequest(BaseModel):
    email: Optional[str] = Field(default=None, min_length=3, max_length=255)
    name: Optional[str] = None
    company_name: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    consent: Optional[bool] = None
    replied: Optional[bool] = None
    custom_fields: Optional[Dict[str, Any]] = None


def _normalize_and_validate_email(email: str) -> str:
    """Normalize email and verify basic domain format and reject placeholders."""
    from app.services.email_verification_service import PLACEHOLDER_EMAILS
    clean_email = (email or "").strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@", 1)[1]:
        raise ValueError("Invalid email address")
    if clean_email in PLACEHOLDER_EMAILS:
        raise ValueError("Placeholder email address is not allowed")
    return clean_email


class LeadBulkImportRequest(BaseModel):
    project_id: Optional[UUID] = None
    leads: List[LeadCreateRequest]


def _lead_to_dict(lead: LocalLead) -> dict:
    cf = dict(lead.custom_fields or {})
    raw_audit = cf.get("_website_audit") if isinstance(cf.get("_website_audit"), dict) else None
    audit_summary = None
    if raw_audit:
        audit_summary = {
            "url": raw_audit.get("url", ""),
            "reachable": bool(raw_audit.get("reachable", False)),
            "score": raw_audit.get("score"),
            "performance_score": raw_audit.get("performance_score"),
            "quality_status": raw_audit.get("quality_status", ""),
            "load_ms": raw_audit.get("load_ms"),
            "ttfb_ms": raw_audit.get("ttfb_ms"),
            "total_transfer_kb": raw_audit.get("total_transfer_kb"),
            "resource_count": raw_audit.get("resource_count"),
            "total_images": raw_audit.get("total_images"),
            "render_blocking_scripts": raw_audit.get("render_blocking_scripts"),
            "mobile_overflow": bool(raw_audit.get("mobile_overflow", False)),
            "has_cta": bool(raw_audit.get("has_cta", True)),
            "issues_found": raw_audit.get("issues_found") or [],
            "suggested_improvements": raw_audit.get("suggested_improvements") or [],
            "business_summary": raw_audit.get("business_summary", ""),
            "identified_needs": raw_audit.get("identified_needs") or [],
            "outreach_angle": raw_audit.get("outreach_angle", ""),
            "analyzed_at": raw_audit.get("analyzed_at"),
        }
    return {
        "id": str(lead.id),
        "client_id": str(lead.client_id),
        "project_id": str(lead.project_id),
        "email": lead.email,
        "name": lead.name,
        "company_name": lead.company_name,
        "country": lead.country,
        "timezone": lead.timezone,
        "consent": lead.consent,
        "replied": lead.replied,
        "replied_at": lead.replied_at.isoformat() if lead.replied_at else None,
        "custom_fields": {k: v for k, v in cf.items() if not str(k).startswith("_")},
        "website_audit": audit_summary,
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
    }


async def upsert_local_lead(
    db: AsyncSession,
    client_id: UUID,
    project_id: Optional[UUID],
    email: str,
    name: str = "",
    company_name: str = "",
    country: str = "",
    timezone_str: str = "",
    consent: bool = True,
    custom_fields: Optional[Dict[str, Any]] = None,
) -> LocalLead:
    """Create or update a local lead keyed by (client_id, project_id, email)."""
    clean_email = _normalize_and_validate_email(email)
    eff_project = project_id or DEFAULT_STANDALONE_PROJECT_ID

    res = await db.execute(
        select(LocalLead).where(
            LocalLead.client_id == client_id,
            LocalLead.project_id == eff_project,
            LocalLead.email == clean_email,
        ).limit(1)
    )
    existing = res.scalar_one_or_none()
    if existing:
        if name:
            existing.name = name.strip()
        if company_name:
            existing.company_name = company_name.strip()
        if country:
            existing.country = country.strip()
        if timezone_str:
            existing.timezone = timezone_str.strip()
        if custom_fields:
            merged = dict(existing.custom_fields or {})
            old_site = str(merged.get("website") or "").strip().lower()
            merged.update(custom_fields)
            new_site = str(merged.get("website") or "").strip().lower()
            if new_site and new_site != old_site:
                merged.pop("_website_audit", None)
                merged.pop("_soul_summary", None)
            existing.custom_fields = merged
        await db.flush()
        return existing

    lead = LocalLead(
        id=uuid.uuid4(),
        client_id=client_id,
        project_id=eff_project,
        email=clean_email,
        name=name.strip(),
        company_name=company_name.strip(),
        country=country.strip(),
        timezone=timezone_str.strip(),
        consent=consent,
        custom_fields=custom_fields or {},
    )
    db.add(lead)
    await db.flush()
    return lead


@router.get("/")
async def list_leads(
    project_id: Optional[UUID] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(LocalLead).where(LocalLead.client_id == user.client_id)
    if project_id:
        q = q.where(LocalLead.project_id == project_id)
    q = q.order_by(LocalLead.created_at.desc()).limit(limit)
    leads = (await db.execute(q)).scalars().all()
    return {"leads": [_lead_to_dict(l) for l in leads], "total": len(leads)}


_AUTO_ANALYZE_SEMAPHORE = asyncio.Semaphore(2)
_AUTO_ANALYZE_TASKS: set = set()


async def _analyze_uploaded_leads_bg(
    client_id: UUID,
    lead_ids: List[UUID],
    session_factory: Any = None,
) -> int:
    """Background task: analyze websites for newly uploaded leads and cache _website_audit."""
    from app.database import AsyncSessionFactory
    from app.services.lead_website_analyzer import LeadWebsiteAnalyzer
    from app.services.soul_service import SoulService

    unique_ids = list(dict.fromkeys(lead_ids))
    if not unique_ids:
        return 0

    sf = session_factory or AsyncSessionFactory
    analyzed_count = 0
    try:
        async with sf() as bg_db:
            soul = await SoulService.resolve_standalone_soul(bg_db, client_id)

        async def _run_one(lid: UUID) -> bool:
            async with _AUTO_ANALYZE_SEMAPHORE:
                async with sf() as one_db:
                    ld = (await one_db.execute(
                        select(LocalLead).where(LocalLead.id == lid, LocalLead.client_id == client_id)
                    )).scalar_one_or_none()
                    if not ld:
                        return False
                    await LeadWebsiteAnalyzer.ensure_lead_audit(one_db, ld, soul=soul, force=False)
                    await one_db.commit()
                    return True

        results = await asyncio.gather(*(_run_one(lid) for lid in unique_ids), return_exceptions=True)
        analyzed_count = sum(1 for r in results if r is True)
    except Exception:
        pass
    return analyzed_count


def _schedule_uploaded_lead_analysis(client_id: UUID, leads: List[LocalLead]) -> bool:
    """Fire background website analysis on live server without blocking upload HTTP responses."""
    from app.services.email_queue_service import EmailQueueService
    from app.services.email_sender_service import EmailSenderService

    if not leads or not (EmailQueueService._running or EmailSenderService._running):
        return False

    need_ids = [
        ld.id for ld in leads
        if not (isinstance((ld.custom_fields or {}).get("_website_audit"), dict)
                and (ld.custom_fields or {}).get("_website_audit", {}).get("analyzed_at"))
    ]
    if not need_ids:
        return False

    try:
        task = asyncio.create_task(_analyze_uploaded_leads_bg(client_id, need_ids))
        _AUTO_ANALYZE_TASKS.add(task)
        task.add_done_callback(_AUTO_ANALYZE_TASKS.discard)
        return True
    except RuntimeError:
        return False


async def _enqueue_leads_for_generation(db: AsyncSession, leads: List[LocalLead]) -> int:
    """Commit newly saved leads, auto-analyze their websites, and enqueue eligible ones into AI generation queue."""
    from app.config import settings
    from app.models.email_draft import EmailDraft
    from app.services.email_queue_service import EmailQueueService, PROCESSING_KEY, QUEUE_KEY

    await db.commit()
    if leads:
        _schedule_uploaded_lead_analysis(leads[0].client_id, leads)
    if not settings.EMAIL_QUEUE_ENABLED or not leads:
        return 0

    queued = 0
    try:
        from app.models.email_suppression import EmailSuppression
        r = await EmailQueueService.get_redis()
        existing_q = await r.zrange(QUEUE_KEY, 0, -1)
        for ld in leads:
            if ld.replied:
                continue
            is_sup = (await db.execute(
                select(EmailSuppression.id).where(
                    EmailSuppression.client_id == ld.client_id,
                    EmailSuppression.email == (ld.email or "").strip().lower(),
                ).limit(1)
            )).scalar_one_or_none()
            if is_sup:
                continue
            has_draft = (await db.execute(
                select(EmailDraft.id).where(EmailDraft.record_id == ld.id).limit(1)
            )).scalar_one_or_none()
            if has_draft:
                continue
            rid = str(ld.id)
            if await r.sismember(PROCESSING_KEY, rid) or any(rid in item for item in existing_q):
                continue
            await EmailQueueService.enqueue(rid, str(ld.project_id), str(ld.client_id), "cold_outreach", 1)
            queued += 1
    except Exception:
        pass
    return queued


@router.post("/", status_code=201)
async def create_or_update_lead(
    req: LeadCreateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        lead = await upsert_local_lead(
            db=db,
            client_id=user.client_id,
            project_id=req.project_id,
            email=req.email,
            name=req.name,
            company_name=req.company_name,
            country=req.country,
            timezone_str=req.timezone,
            consent=req.consent,
            custom_fields=req.custom_fields,
        )
        queued = await _enqueue_leads_for_generation(db, [lead])
        return {"lead": _lead_to_dict(lead), "queued": queued}
    except ValueError as e:
        raise HTTPException(400, str(e))


_MAX_LEAD_FILE_BYTES = 5 * 1024 * 1024  # 5 MB
_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")

_EMAIL_KEYS = {
    "email", "email_address", "e_mail", "work_email", "mail", "contact_email",
    "verified_business_email", "business_email", "verified_email", "company_email",
}
_NAME_KEYS = {"name", "full_name", "lead_name", "contact_name"}
_COMPANY_KEYS = {"company", "company_name", "organization", "org", "account", "business"}
_COUNTRY_KEYS = {"country", "country_code", "location", "region"}
_TZ_KEYS = {"timezone", "tz", "time_zone"}
_CONSENT_KEYS = {"consent", "opt_in", "opted_in", "subscribed"}


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _parse_xlsx_rows(raw_bytes: bytes) -> List[List[str]]:
    """Parse the first worksheet of an .xlsx workbook using Python stdlib."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid .xlsx file (corrupted or unsupported archive)") from exc

    with zf:
        names = set(zf.namelist())
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    shared_strings.append("".join(si.itertext()))

        sheet_path = "xl/worksheets/sheet1.xml"
        if sheet_path not in names:
            candidates = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not candidates:
                raise ValueError("No worksheet found inside .xlsx workbook")
            sheet_path = candidates[0]

        sheet_root = ET.fromstring(zf.read(sheet_path))
        rows: List[List[str]] = []
        for row_el in sheet_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            cells_by_col: Dict[int, str] = {}
            max_col = -1
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                m = _CELL_COL_RE.match(ref)
                col_idx = _col_letters_to_idx(m.group(1)) if m else (max_col + 1)
                max_col = max(max_col, col_idx)

                cell_type = c_el.attrib.get("t", "")
                val = ""
                if cell_type == "inlineStr":
                    for child in c_el:
                        if child.tag.endswith("}is") or child.tag == "is":
                            val = "".join(child.itertext())
                            break
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    raw_val = (v_el.text or "") if v_el is not None else ""
                    if cell_type == "s" and raw_val.isdigit():
                        s_idx = int(raw_val)
                        val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                    else:
                        val = raw_val
                cells_by_col[col_idx] = val.strip()

            if cells_by_col:
                row_vals = [cells_by_col.get(i, "") for i in range(max_col + 1)]
                if any(v != "" for v in row_vals):
                    rows.append(row_vals)
        return rows


def _parse_csv_rows(raw_bytes: bytes) -> List[List[str]]:
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("Unable to decode CSV file text")
    reader = csv.reader(io.StringIO(text))
    return [[c.strip() for c in r] for r in reader if any(c.strip() for c in r)]


def _rows_to_lead_items(rows: List[List[str]]) -> tuple[List[LeadCreateRequest], int]:
    """Map spreadsheet rows (header or headerless CSV) to LeadCreateRequest items."""
    if not rows:
        return [], 0

    norm_first = [re.sub(r"[^a-z0-9]+", "_", h.strip().lower()).strip("_") for h in rows[0]]
    has_header = any(h in (_EMAIL_KEYS | _NAME_KEYS | _COMPANY_KEYS | {"first_name"}) for h in norm_first)

    items: List[LeadCreateRequest] = []
    invalid_rows = 0
    data_rows = rows[1:] if has_header else rows

    for row in data_rows:
        if has_header:
            record = {norm_first[i]: (row[i] if i < len(row) else "") for i in range(len(norm_first)) if norm_first[i]}
            email_val = next((record[k] for k in norm_first if k in _EMAIL_KEYS and record.get(k)), "")
            if not email_val:
                invalid_rows += 1
                continue
            name_val = next((record[k] for k in norm_first if k in _NAME_KEYS and record.get(k)), "")
            if not name_val:
                fn = record.get("first_name", "")
                ln = record.get("last_name", "")
                name_val = f"{fn} {ln}".strip()
            if not name_val:
                from app.core.ai_provider import extract_person_name
                name_val = extract_person_name(
                    record.get("contact_decision_maker") or record.get("decision_maker") or ""
                )
            company_val = next((record[k] for k in norm_first if k in _COMPANY_KEYS and record.get(k)), "")
            country_val = next((record[k] for k in norm_first if k in _COUNTRY_KEYS and record.get(k)), "")
            tz_val = next((record[k] for k in norm_first if k in _TZ_KEYS and record.get(k)), "")
            consent_raw = next((record[k] for k in norm_first if k in _CONSENT_KEYS and record.get(k) != ""), None)
            consent_val = True if consent_raw is None else consent_raw.lower() not in {"false", "0", "no", "n"}

            known_keys = _EMAIL_KEYS | _NAME_KEYS | _COMPANY_KEYS | _COUNTRY_KEYS | _TZ_KEYS | _CONSENT_KEYS
            custom = {k: v for k, v in record.items() if k not in known_keys and v != ""}
            items.append(LeadCreateRequest(
                email=email_val,
                name=name_val,
                company_name=company_val,
                country=country_val,
                timezone=tz_val,
                consent=consent_val,
                custom_fields=custom,
            ))
        else:
            email_val = row[0] if len(row) > 0 else ""
            if "@" not in email_val:
                invalid_rows += 1
                continue
            items.append(LeadCreateRequest(
                email=email_val,
                name=row[1] if len(row) > 1 else "",
                company_name=row[2] if len(row) > 2 else "",
                country=row[3] if len(row) > 3 else "",
                consent=True,
            ))
    return items, invalid_rows


async def _import_lead_items(
    db: AsyncSession,
    client_id: UUID,
    default_project_id: Optional[UUID],
    items: List[LeadCreateRequest],
    pre_invalid: int = 0,
) -> Dict[str, Any]:
    imported = 0
    skipped = 0
    invalid = pre_invalid
    seen = set()
    saved_leads: List[LocalLead] = []
    for item in items:
        clean = item.email.strip().lower()
        if clean in seen:
            skipped += 1
            continue
        seen.add(clean)
        try:
            lead = await upsert_local_lead(
                db=db,
                client_id=client_id,
                project_id=item.project_id or default_project_id,
                email=clean,
                name=item.name,
                company_name=item.company_name,
                country=item.country,
                timezone_str=item.timezone,
                consent=item.consent,
                custom_fields=item.custom_fields,
            )
            saved_leads.append(lead)
            imported += 1
        except ValueError:
            invalid += 1
            skipped += 1
    queued = await _enqueue_leads_for_generation(db, saved_leads)
    return {
        "imported": imported,
        "skipped": skipped,
        "invalid": invalid,
        "queued": queued,
        "total_rows": imported + skipped + pre_invalid,
    }


@router.post("/import")
async def bulk_import_leads(
    req: LeadBulkImportRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _import_lead_items(db, user.client_id, req.project_id, req.leads)


@router.post("/import-file")
async def import_leads_file(
    file: UploadFile = File(...),
    project_id: Optional[str] = Form(None),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload an Excel (.xlsx) or CSV (.csv) spreadsheet of leads and upsert them."""
    filename = (file.filename or "").lower()
    if filename.endswith(".xls"):
        raise HTTPException(400, "Legacy .xls binary format is not supported; please save as .xlsx or .csv")
    if not (filename.endswith(".xlsx") or filename.endswith(".csv")):
        raise HTTPException(400, "Unsupported file type. Upload an .xlsx or .csv file")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(400, "Uploaded file is empty")
    if len(raw_bytes) > _MAX_LEAD_FILE_BYTES:
        raise HTTPException(400, "File exceeds 5MB limit")

    pid_uuid: Optional[UUID] = None
    if project_id and project_id.strip():
        try:
            pid_uuid = UUID(project_id.strip())
        except ValueError:
            raise HTTPException(400, "Invalid project_id UUID")

    try:
        rows = _parse_xlsx_rows(raw_bytes) if filename.endswith(".xlsx") else _parse_csv_rows(raw_bytes)
        items, pre_invalid = _rows_to_lead_items(rows)
    except ValueError as e:
        raise HTTPException(400, str(e))

    res = await _import_lead_items(db, user.client_id, pid_uuid, items, pre_invalid=pre_invalid)
    res["filename"] = file.filename
    return res


@router.post("/analyze-websites")
async def analyze_lead_websites(
    project_id: Optional[UUID] = Query(None),
    limit: int = Query(10, ge=1, le=50),
    force: bool = Query(False),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Inspect websites for saved leads (UX look/behavior + business needs) and cache audits."""
    from app.services.lead_website_analyzer import LeadWebsiteAnalyzer, resolve_lead_website_url
    from app.services.soul_service import SoulService

    soul = await SoulService.resolve_standalone_soul(db, user.client_id)
    q = select(LocalLead).where(LocalLead.client_id == user.client_id)
    if project_id:
        q = q.where(LocalLead.project_id == project_id)
    q = q.order_by(LocalLead.created_at.desc()).limit(200)
    leads = (await db.execute(q)).scalars().all()

    targets: List[LocalLead] = []
    for ld in leads:
        cf = ld.custom_fields or {}
        if not force and isinstance(cf.get("_website_audit"), dict) and cf["_website_audit"].get("analyzed_at"):
            continue
        targets.append(ld)
        if len(targets) >= limit:
            break

    if not targets:
        return {"analyzed": 0, "needs_improvement": 0, "good": 0, "leads": []}

    sem = asyncio.Semaphore(2)

    async def _analyze_one(ld: LocalLead):
        cf = dict(ld.custom_fields or {})
        lead_data = {"email": ld.email, "name": ld.name, "company_name": ld.company_name, "country": ld.country, **cf}
        url = resolve_lead_website_url(lead_data)
        async with sem:
            return await LeadWebsiteAnalyzer.analyze_website(url, lead_data=lead_data, soul=soul)

    results = await asyncio.gather(*(_analyze_one(ld) for ld in targets))
    needs_imp_cnt = 0
    good_cnt = 0
    for ld, (audit, web_txt) in zip(targets, results):
        cf = dict(ld.custom_fields or {})
        stored = dict(audit)
        if web_txt:
            stored["_pages_text"] = web_txt[:8000]
        cf["_website_audit"] = stored
        if audit.get("business_summary"):
            cf["_soul_summary"] = {
                "business_summary": audit["business_summary"],
                "identified_needs": audit.get("identified_needs") or [],
                "outreach_angle": audit.get("outreach_angle") or "",
                "website_quality": audit.get("quality_status"),
                "website_score": audit.get("score"),
            }
        ld.custom_fields = cf
        if audit.get("quality_status") == "needs_improvement":
            needs_imp_cnt += 1
        else:
            good_cnt += 1

    await db.commit()
    return {
        "analyzed": len(targets),
        "needs_improvement": needs_imp_cnt,
        "good": good_cnt,
        "leads": [_lead_to_dict(ld) for ld in targets],
    }


@router.post("/{lead_id}/analyze-website")
async def analyze_single_lead_website(
    lead_id: UUID,
    force: bool = Query(True),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Inspect a single lead's website look/behavior and business needs."""
    from app.services.lead_website_analyzer import LeadWebsiteAnalyzer
    from app.services.soul_service import SoulService

    lead = (await db.execute(
        select(LocalLead).where(LocalLead.id == lead_id, LocalLead.client_id == user.client_id)
    )).scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")

    soul = await SoulService.resolve_standalone_soul(db, user.client_id)
    audit, _ = await LeadWebsiteAnalyzer.ensure_lead_audit(db, lead, soul=soul, force=force)
    await db.commit()
    return {"lead": _lead_to_dict(lead), "audit": audit}


@router.patch("/{lead_id}")
async def update_lead(
    lead_id: UUID,
    req: LeadUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from datetime import datetime, timezone as _tz
    res = await db.execute(
        select(LocalLead).where(LocalLead.id == lead_id, LocalLead.client_id == user.client_id)
    )
    lead = res.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")
    if req.email is not None:
        try:
            clean_email = _normalize_and_validate_email(req.email)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if clean_email != lead.email:
            dup = (await db.execute(
                select(LocalLead.id).where(
                    LocalLead.client_id == user.client_id,
                    LocalLead.project_id == lead.project_id,
                    LocalLead.email == clean_email,
                    LocalLead.id != lead.id,
                ).limit(1)
            )).scalar_one_or_none()
            if dup:
                raise HTTPException(400, "Another lead with this email already exists in this campaign")
            lead.email = clean_email
    if req.name is not None:
        lead.name = req.name.strip()
    if req.company_name is not None:
        lead.company_name = req.company_name.strip()
    if req.country is not None:
        lead.country = req.country.strip()
    if req.timezone is not None:
        lead.timezone = req.timezone.strip()
    if req.consent is not None:
        lead.consent = req.consent
    if req.replied is not None:
        lead.replied = req.replied
        lead.replied_at = datetime.now(_tz.utc) if req.replied else None
    if req.custom_fields is not None:
        lead.custom_fields = req.custom_fields
    await db.flush()
    return {"lead": _lead_to_dict(lead)}


@router.delete("/{lead_id}")
async def delete_lead(
    lead_id: UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(LocalLead).where(LocalLead.id == lead_id, LocalLead.client_id == user.client_id)
    )
    lead = res.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")
    await db.delete(lead)
    return {"status": "deleted"}
