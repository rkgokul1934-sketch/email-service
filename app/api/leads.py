"""
GTMR Email Service - Standalone Leads / Contacts API
Allows managing recipient leads locally without an external CRM / core API.
"""
import uuid
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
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
    name: Optional[str] = None
    company_name: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    consent: Optional[bool] = None
    replied: Optional[bool] = None
    custom_fields: Optional[Dict[str, Any]] = None


class LeadBulkImportRequest(BaseModel):
    project_id: Optional[UUID] = None
    leads: List[LeadCreateRequest]


def _lead_to_dict(lead: LocalLead) -> dict:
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
        "custom_fields": lead.custom_fields or {},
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
    clean_email = email.strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@", 1)[1]:
        raise ValueError("Invalid email address")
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
            merged.update(custom_fields)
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
        return {"lead": _lead_to_dict(lead)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/import")
async def bulk_import_leads(
    req: LeadBulkImportRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    imported = 0
    skipped = 0
    seen = set()
    for item in req.leads:
        clean = item.email.strip().lower()
        if clean in seen:
            skipped += 1
            continue
        seen.add(clean)
        try:
            await upsert_local_lead(
                db=db,
                client_id=user.client_id,
                project_id=item.project_id or req.project_id,
                email=clean,
                name=item.name,
                company_name=item.company_name,
                country=item.country,
                timezone_str=item.timezone,
                consent=item.consent,
                custom_fields=item.custom_fields,
            )
            imported += 1
        except ValueError:
            skipped += 1
    return {"imported": imported, "skipped": skipped}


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
