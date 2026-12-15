"""
Email Service - Approve Queue API
"""
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.auth import get_current_user, ServiceUser
from app.database import get_db
from app.models.email_draft import EmailDraft

router = APIRouter(prefix="/api/approve-queue", tags=["Approve Queue"])


@router.get("/stats")
async def get_approve_queue_stats(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Return counts of approved, auto-approved, and rejected emails for this client."""
    # Fix: add select_from(EmailDraft) — required by SQLAlchemy async for count queries
    approved_q = (
        select(func.count())
        .select_from(EmailDraft)
        .where(
            EmailDraft.client_id == user.client_id,
            EmailDraft.status == "approved",
        )
    )
    rejected_q = (
        select(func.count())
        .select_from(EmailDraft)
        .where(
            EmailDraft.client_id == user.client_id,
            EmailDraft.status == "rejected",
        )
    )

    total_approved = (await db.execute(approved_q)).scalar() or 0
    total_rejected = (await db.execute(rejected_q)).scalar() or 0

    return {
        "total_approved": total_approved,
        "total_rejected": total_rejected,
    }


@router.post("/sweep")
async def sweep_existing_drafts(
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Run auto-approve logic against all existing draft emails for this client.

    Triggered from the UI when the user first enables the auto-approve toggle,
    so that already-existing drafts are processed immediately rather than waiting
    for the next generation cycle.

    Capped at 200 drafts per call to prevent HTTP timeouts.
    """
    from app.services.email_queue_service import EmailQueueService

    # Fetch up to 200 existing draft emails for this client (newest first)
    drafts_stmt = (
        select(EmailDraft)
        .where(
            EmailDraft.client_id == user.client_id,
            EmailDraft.status == "draft",
        )
        .order_by(EmailDraft.created_at.desc())
        .limit(200)
    )
    drafts = (await db.execute(drafts_stmt)).scalars().all()

    processed = approved = rejected = skipped = 0

    for draft in drafts:
        processed += 1
        try:
            result = await EmailQueueService._try_auto_approve(
                db, draft, str(user.client_id), str(draft.project_id) if draft.project_id else None, allow_regen=True
            )
            if result:
                approved += 1
            else:
                # _try_auto_approve marks draft.status = "rejected" when score fails
                if draft.status == "rejected":
                    rejected += 1
                else:
                    skipped += 1
        except Exception:
            skipped += 1

    await db.commit()

    return {
        "processed": processed,
        "approved": approved,
        "rejected": rejected,
        "skipped": skipped,
    }
