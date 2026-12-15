"""Email Template model."""
import uuid
from sqlalchemy import String, Boolean, Text, Index, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class EmailTemplate(TenantMixin, Base):
    """
    Reusable email templates with {{variable}} placeholders.

    Scope:
      - project_id = NULL  → org-wide shared template (available to all campaigns)
      - project_id = UUID  → campaign-specific template (only for that campaign)

    Resolution order at render time:
      1. Campaign-specific template (project_id match)
      2. Org-wide template (project_id IS NULL)
      3. No template → AI generates free-form (current behavior)

    Variables:
      Placeholders like {{first_name}}, {{company}} are substituted at render time
      using BucketRecord.data values fetched from gtmer-core-api via service token.
    """
    __tablename__ = "email_templates"
    __table_args__ = (
        Index("ix_email_templates_client", "client_id"),
        Index("ix_email_templates_project", "project_id"),
        Index("ix_email_templates_type", "email_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # project_id = NULL → org-wide; non-NULL → campaign-specific
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=None
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True, default="")

    # cold_outreach | follow_up | re_engagement | intro | custom
    email_type: Mapped[str] = mapped_column(
        String(50), default="cold_outreach", nullable=False
    )

    # Template content with {{variable}} placeholders
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)

    # Tone hint
    tone: Mapped[str] = mapped_column(String(50), default="professional", nullable=False)

    # Detected variable names e.g. ["first_name", "company", "industry"]
    variables: Mapped[list] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # True = system preset shown in template library
    is_preset: Mapped[bool] = mapped_column(Boolean, default=False)

    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=True)

    # Document attachment config: { always_attach: [...], ai_select_enabled, ai_max_attachments, ai_pool: [...] }
    document_config: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )

    def __repr__(self):
        scope = str(self.project_id)[:8] if self.project_id else "org-wide"
        return f"<EmailTemplate '{self.name}' [{self.email_type}] scope={scope}>"
