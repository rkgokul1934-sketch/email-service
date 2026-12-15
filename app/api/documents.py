"""
Email Service - Email Documents API
Upload, CRUD, download, and AI-select for email attachments.
"""
import os
import uuid
import shutil
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.core.auth import get_current_user, ServiceUser
from app.models.email_document import EmailDocument
from app.config import settings

router = APIRouter(prefix="/api/documents", tags=["Email Documents"])

# ── Constants ──
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
ALLOWED_TYPES = {
    "application/pdf", "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "text/csv",
    "image/png", "image/jpeg", "image/gif", "image/webp",
}
UPLOAD_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "uploads", "documents")


# ── Schemas ──

class DocumentUpdateRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    use_when: Optional[str] = None
    is_active: Optional[bool] = None
    ai_selectable: Optional[bool] = None
    project_ids: Optional[List[uuid.UUID]] = None



class AiSelectRequest(BaseModel):
    email_subject: str
    email_body: str
    recipient_data: dict = {}
    document_ids: Optional[List[str]] = None  # Pool to select from; None = all active
    max_attachments: int = 2


# ── Helpers ──

def _doc_to_dict(doc: EmailDocument) -> dict:
    return {
        "id": str(doc.id),
        "client_id": str(doc.client_id),
        "project_ids": [str(p) for p in doc.project_ids] if getattr(doc, "project_ids", None) else [],
        "name": doc.name,
        "description": doc.description or "",
        "original_filename": doc.original_filename,
        "content_type": doc.content_type,
        "file_size": doc.file_size,
        "tags": doc.tags or [],
        "use_when": doc.use_when or "",
        "is_active": doc.is_active,
        "ai_selectable": doc.ai_selectable,
        "created_by": str(doc.created_by) if doc.created_by else None,
        "created_at": doc.created_at.isoformat() if doc.created_at else None,
        "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
    }


def _ensure_upload_dir(client_id: str, doc_id: str) -> str:
    """Create and return the upload directory path."""
    dir_path = os.path.join(UPLOAD_ROOT, client_id, doc_id)
    os.makedirs(dir_path, exist_ok=True)
    return dir_path


# ── Endpoints ──

@router.get("")
async def list_documents(
    project_id: Optional[str] = Query(None, description="Filter by project (campaign) ID"),
    template_id: Optional[str] = Query(None, description="Filter by template ID"),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List all documents for the client.
    - If project_id provided, returns org-wide docs + docs for that project.
    - If template_id provided, returns ONLY docs for that template.
    """
    query = select(EmailDocument).where(EmailDocument.client_id == user.client_id)
    
    if template_id:
        query = query.where(EmailDocument.template_id == uuid.UUID(template_id))
    elif project_id:
        query = query.where(
            or_(
                EmailDocument.project_ids.contains([uuid.UUID(project_id)]),
                EmailDocument.project_ids == []
            )
        )


    query = query.where(EmailDocument.is_active == True)
    query = query.order_by(EmailDocument.created_at.desc())
    result = await db.execute(query)
    docs = result.scalars().all()
    return {"documents": [_doc_to_dict(d) for d in docs], "total": len(docs)}


@router.post("/upload")
async def upload_document(
    file: Optional[UploadFile] = File(None),
    s3_object_key: str = Form(""),
    original_filename: str = Form(""),
    file_size_bytes: int = Form(0),
    content_type_override: str = Form(""),
    name: str = Form(...),
    description: str = Form(""),
    tags: str = Form(""),  # Comma-separated
    use_when: str = Form(""),
    project_ids: str = Form(""), # Comma-separated UUIDs
    template_id: Optional[str] = Form(None),
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload a document file with metadata for AI selection."""
    if not file and not s3_object_key:
        raise HTTPException(400, "Either file or s3_object_key must be provided")

    p_ids = []
    if project_ids:
        p_ids = [uuid.UUID(p.strip()) for p in project_ids.split(",") if p.strip()]
        
        # Validate permissions against Core API only when Core API returns projects
        from app.gtmr_client import gtmr_client
        user_projects = await gtmr_client.get_projects(token=user.token)
        if user_projects:
            allowed_ids = {str(p["id"]) for p in user_projects}
            for pid in p_ids:
                if str(pid) not in allowed_ids:
                    raise HTTPException(403, f"You do not have permission for project {pid}")

    # Parse tags
    tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()] if tags else []
    doc_id = uuid.uuid4()
    
    tid = uuid.UUID(template_id) if template_id else None

    if file:
        content_type = file.content_type or "application/octet-stream"
        if content_type not in ALLOWED_TYPES:
            raise HTTPException(400, f"File type '{content_type}' not allowed.")

        file_data = await file.read()
        file_size = len(file_data)
        if file_size > MAX_FILE_SIZE:
            raise HTTPException(400, f"File too large ({file_size // 1024}KB). Max: {MAX_FILE_SIZE // (1024*1024)}MB")
        if file_size == 0:
            raise HTTPException(400, "File is empty")

        upload_dir = _ensure_upload_dir(str(user.client_id), str(doc_id))
        safe_filename = file.filename or f"document_{doc_id}"
        storage_path = os.path.join(upload_dir, safe_filename)

        with open(storage_path, "wb") as f:
            f.write(file_data)

        doc = EmailDocument(
            id=doc_id,
            client_id=user.client_id,
            project_ids=p_ids,
            original_filename=file.filename or safe_filename,
            content_type=content_type,
            file_size=file_size,
            storage_path=storage_path,
            storage_backend="local",
            name=name,
            description=description,
            tags=tag_list,
            use_when=use_when,
            is_active=True,
            ai_selectable=True,
            created_by=user.id,
            template_id=tid,
        )
    else:
        doc = EmailDocument(
            id=doc_id,
            client_id=user.client_id,
            project_ids=p_ids,
            original_filename=original_filename,
            content_type=content_type_override or "application/octet-stream",
            file_size=file_size_bytes,
            storage_path=s3_object_key,
            storage_backend="s3",
            name=name,
            description=description,
            tags=tag_list,
            use_when=use_when,
            is_active=True,
            ai_selectable=True,
            created_by=user.id,
            template_id=tid,
        )

    db.add(doc)
    await db.flush()
    await db.refresh(doc)
    return _doc_to_dict(doc)


@router.get("/{document_id}")
async def get_document(
    document_id: uuid.UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(EmailDocument).where(
            EmailDocument.id == document_id,
            EmailDocument.client_id == user.client_id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")
    return _doc_to_dict(doc)


@router.put("/{document_id}")
async def update_document(
    document_id: uuid.UUID,
    req: DocumentUpdateRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(EmailDocument).where(
            EmailDocument.id == document_id,
            EmailDocument.client_id == user.client_id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")

    if req.project_ids is not None:
        # Validate permissions against Core API only when Core API returns projects
        from app.gtmr_client import gtmr_client
        user_projects = await gtmr_client.get_projects(token=user.token)
        if user_projects:
            allowed_ids = {str(p["id"]) for p in user_projects}
            for pid in req.project_ids:
                if str(pid) not in allowed_ids:
                    raise HTTPException(403, f"You do not have permission for project {pid}")

    for field, value in req.model_dump(exclude_unset=True).items():
        setattr(doc, field, value)
    await db.flush()
    await db.refresh(doc)
    return _doc_to_dict(doc)


@router.delete("/{document_id}")
async def delete_document(
    document_id: uuid.UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(EmailDocument).where(
            EmailDocument.id == document_id,
            EmailDocument.client_id == user.client_id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")

    # Delete file from storage
    if doc.storage_path and os.path.exists(doc.storage_path):
        try:
            os.remove(doc.storage_path)
            # Clean up empty parent directories
            parent = os.path.dirname(doc.storage_path)
            if os.path.isdir(parent) and not os.listdir(parent):
                shutil.rmtree(parent, ignore_errors=True)
        except OSError:
            pass  # File already gone

    await db.delete(doc)
    return {"status": "deleted", "id": str(document_id)}


@router.get("/{document_id}/download")
async def download_document(
    document_id: uuid.UUID,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download the actual document file."""
    from fastapi.responses import FileResponse

    result = await db.execute(
        select(EmailDocument).where(
            EmailDocument.id == document_id,
            EmailDocument.client_id == user.client_id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")

    if not os.path.exists(doc.storage_path):
        raise HTTPException(404, "File not found on disk")

    return FileResponse(
        path=doc.storage_path,
        filename=doc.original_filename,
        media_type=doc.content_type,
    )


# ── AI Document Selection ──

@router.post("/ai-select")
async def ai_select_documents(
    req: AiSelectRequest,
    user: ServiceUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Given email content + recipient context, rank which documents to attach.
    Uses document description + use_when fields for AI matching.
    Returns ranked list with confidence scores and reasons.
    """
    # Load candidate documents
    query = select(EmailDocument).where(
        EmailDocument.client_id == user.client_id,
        EmailDocument.is_active == True,
        EmailDocument.ai_selectable == True,
    )
    if req.document_ids:
        query = query.where(
            EmailDocument.id.in_([uuid.UUID(did) for did in req.document_ids])
        )
    result = await db.execute(query)
    candidates = result.scalars().all()

    if not candidates:
        return {"selected": [], "skipped": [], "reason": "No documents available for selection"}

    # Use the document selector service
    from app.services.document_selector import DocumentSelector
    selection = await DocumentSelector.select_documents(
        email_subject=req.email_subject,
        email_body=req.email_body,
        recipient_data=req.recipient_data,
        candidates=candidates,
        max_attachments=req.max_attachments,
    )
    return selection
