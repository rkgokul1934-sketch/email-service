"""Email Policy model for durable org-wide and campaign-level policy persistence."""
import uuid
from typing import Any, Dict, Optional

from sqlalchemy import String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TenantMixin

ORG_SCOPE_KEY = "__org__"


class EmailPolicy(TenantMixin, Base):
    __tablename__ = "email_policies"
    __table_args__ = (
        UniqueConstraint("client_id", "scope_key", name="uq_email_policy_client_scope"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, default=ORG_SCOPE_KEY)
    policy: Mapped[Dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
