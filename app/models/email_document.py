"""Email Document model — uploadable files for AI-powered email attachments."""
import uuid
from typing import Optional

from sqlalchemy import String, Boolean, Integer, Text, Index, text
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TenantMixin


class EmailDocument(TenantMixin, Base):
    """
    Uploadable document that can be attached to emails.

    Scope:
      - project_ids = []  → org-wide (available to all campaigns)
      - project_ids = [UUID, ...]  → scoped to specific campaigns

    AI Selection:
      At email send time, the AI reads `description` + `use_when` to decide
      whether this document should be attached for a given recipient.
      `tags` provide structured matching hints.
    """
    __tablename__ = "email_documents"
    __table_args__ = (
        Index("ix_email_documents_client", "client_id"),
        Index("ix_email_documents_template", "template_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    template_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=None
    )

    # Scope: [] = org-wide, [UUID, ...] = campaign-specific
    project_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), default=list, server_default="{}"
    )

    # ── File info ──
    original_filename: Mapped[str] = mapped_column(String(500), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)  # bytes
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    storage_backend: Mapped[str] = mapped_column(
        String(20), default="local", nullable=False
    )  # local, s3

    # ── AI selection metadata ──
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True, default="")
    tags: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    use_when: Mapped[str] = mapped_column(
        Text, nullable=True, default=""
    )  # AI-readable: "Attach when prospect is in healthcare..."

    # ── Controls ──
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_selectable: Mapped[bool] = mapped_column(
        Boolean, default=True
    )  # Can AI auto-attach this?

    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    def __repr__(self):
        scope = "org-wide" if not self.project_ids else f"{len(self.project_ids)} projects"
        return f"<EmailDocument '{self.name}' ({self.original_filename}) scope={scope}>"
