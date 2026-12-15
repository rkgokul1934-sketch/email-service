import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy import Boolean, Integer, DateTime, UniqueConstraint, Index
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class CampaignSender(TenantMixin, Base):
    """
    Links a sender identity to a campaign (project).
    A sender can be assigned to multiple campaigns.
    A campaign can have multiple senders (with one marked primary).
    """
    __tablename__ = "campaign_senders"
    __table_args__ = (
        UniqueConstraint("project_id", "sender_id", name="uq_campaign_sender"),
        Index("ix_campaign_sender_project", "project_id"),
        Index("ix_campaign_sender_sender", "sender_id"),
        Index("ix_campaign_sender_active", "project_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    rotation_weight: Mapped[int] = mapped_column(Integer, default=1)
    last_assigned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
