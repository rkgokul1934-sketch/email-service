"""Domain Health Snapshot model."""
import uuid
from sqlalchemy import String, Float, Integer, Index, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class DomainHealthSnapshot(TenantMixin, Base):
    __tablename__ = "domain_health_snapshots"
    __table_args__ = (Index("ix_health_domain", "domain"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    sender_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=True)
    health_score: Mapped[float] = mapped_column(Float, default=100.0)
    spf_status: Mapped[str] = mapped_column(String(20), default="unknown")
    dkim_status: Mapped[str] = mapped_column(String(20), default="unknown")
    dmarc_status: Mapped[str] = mapped_column(String(20), default="unknown")
    blacklist_status: Mapped[str] = mapped_column(String(20), default="clean")
    total_sent: Mapped[int] = mapped_column(Integer, default=0)
    total_bounced: Mapped[int] = mapped_column(Integer, default=0)
    total_complaints: Mapped[int] = mapped_column(Integer, default=0)
    bounce_rate: Mapped[float] = mapped_column(Float, default=0.0)
    complaint_rate: Mapped[float] = mapped_column(Float, default=0.0)
    details: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
