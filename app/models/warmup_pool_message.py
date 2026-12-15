"""Warmup Pool Message model for Peer-to-Peer Synthetic Warmup tracking."""
import uuid
from datetime import datetime
from sqlalchemy import String, Text, Index, DateTime, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class WarmupPoolMessage(TenantMixin, Base):
    __tablename__ = "warmup_pool_messages"
    __table_args__ = (
        Index("ix_warmup_pool_token", "thread_token"),
        Index("ix_warmup_pool_recipient_status", "recipient_id", "status"),
        Index("ix_warmup_pool_sender_sent", "sender_id", "sent_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sender_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    recipient_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    thread_token: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="sent")  # sent | opened | rescued | replied | failed
    error_message: Mapped[str] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("NOW()"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    rescued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    replied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
