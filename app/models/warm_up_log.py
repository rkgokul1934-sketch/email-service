"""Warm-up Log model."""
import uuid
from datetime import date
from sqlalchemy import String, Integer, Index, Date
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class WarmUpLog(TenantMixin, Base):
    __tablename__ = "warm_up_logs"
    __table_args__ = (
        Index("ix_warmup_sender", "sender_id"),
        Index("ix_warmup_sender_date", "sender_id", "date"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sender_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=True)
    day_number: Mapped[int] = mapped_column(Integer, nullable=False)
    emails_sent: Mapped[int] = mapped_column(Integer, default=0)
    emails_allowed: Mapped[int] = mapped_column(Integer, default=0)
    bounces: Mapped[int] = mapped_column(Integer, default=0)
    opens: Mapped[int] = mapped_column(Integer, default=0)
    spam_rescued_count: Mapped[int] = mapped_column(Integer, default=0)
    replies_sent: Mapped[int] = mapped_column(Integer, default=0)
    replies_received: Mapped[int] = mapped_column(Integer, default=0)
    health_score: Mapped[int] = mapped_column(Integer, default=100)
    decision: Mapped[str] = mapped_column(String(30), default="advance")  # advance | hold | cooldown | completed
    status: Mapped[str] = mapped_column(String(20), default="completed")
