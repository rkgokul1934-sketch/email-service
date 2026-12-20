"""Soul / Brand Identity API — per-login company profile and website analyzer."""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import ServiceUser, get_current_user
from app.database import get_db
from app.services.soul_service import SoulService

router = APIRouter(prefix="/api/soul", tags=["Soul & Brand"])


class SoulUpsertRequest(BaseModel):
    company_name: str = ""
    website_url: str = ""
    tagline: str = ""
    summary: str = ""
    services: str = ""
    value_proposition: str = ""
    target_audience: str = ""
    tone: str = "professional"
    company_urls: Dict[str, Any] = Field(default_factory=dict)
    catalog_items: Optional[List[Dict[str, Any]]] = None


class SoulAnalyzeRequest(BaseModel):
    website_url: str
    save: bool = True


@router.get("/")
async def get_my_soul(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get the Soul (brand identity) for the currently signed-in account."""
    row = await SoulService.get_soul_row(db, user.client_id)
    return SoulService.to_response(row, user.client_id)


@router.put("/")
async def save_my_soul(
    req: SoulUpsertRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create or update the Soul for the currently signed-in account."""
    row = await SoulService.upsert_soul(db, user.client_id, req.model_dump())
    return SoulService.to_response(row, user.client_id)


@router.post("/analyze")
async def analyze_soul_website(
    req: SoulAnalyzeRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch and analyze a website URL to build the account's Soul profile."""
    try:
        analyzed = await SoulService.analyze_website(req.website_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    if req.save:
        row = await SoulService.upsert_soul(db, user.client_id, analyzed)
        res = SoulService.to_response(row, user.client_id)
        res["analyzed"] = True
        return res

    return {
        "exists": False,
        "analyzed": True,
        "client_id": str(user.client_id),
        **analyzed,
    }


@router.delete("/")
async def delete_my_soul(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Clear the Soul profile for the currently signed-in account."""
    row = await SoulService.get_soul_row(db, user.client_id)
    if row:
        await db.delete(row)
        await db.flush()
    return {"status": "deleted", "client_id": str(user.client_id)}
