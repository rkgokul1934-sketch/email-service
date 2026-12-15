"""Email Tracking Event model."""
import uuid
from sqlalchemy import String, Index, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class EmailTrackingEvent(TenantMixin, Base):
    __tablename__ = "email_tracking_events"
    __table_args__ = (
        Index("ix_tracking_send_job", "send_job_id"),
        Index("ix_tracking_event_type", "event_type"),
        Index("ix_tracking_record", "record_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    send_job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    email_draft_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    event_data: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
