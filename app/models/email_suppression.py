"""Email Suppression model."""
import uuid
from typing import Optional
from sqlalchemy import String, Text, Index
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class EmailSuppression(TenantMixin, Base):
    __tablename__ = "email_suppressions"
    __table_args__ = (
        Index("ix_suppression_email", "email"),
        Index("ix_suppression_client", "client_id"),
        Index("ix_suppression_project", "project_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(String(50), nullable=False)  # bounce, complaint, unsubscribe, manual
    source: Mapped[str] = mapped_column(String(50), default="system")
    notes: Mapped[str] = mapped_column(Text, nullable=True)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)  # NULL = org-wide
