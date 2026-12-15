"""Sender Identity model."""
import uuid
from datetime import datetime
from sqlalchemy import String, Integer, Boolean, Text, Index, DateTime, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from app.models.base import TenantMixin


class SenderIdentity(TenantMixin, Base):
    __tablename__ = "sender_identities"
    __table_args__ = (
        Index("ix_sender_client", "client_id"),
        Index("ix_sender_email", "email"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_host: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    smtp_username: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_password_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    smtp_encryption: Mapped[str] = mapped_column(String(10), default="tls")
    imap_host: Mapped[str] = mapped_column(String(255), nullable=True)
    imap_port: Mapped[int] = mapped_column(Integer, nullable=True, default=993)
    imap_username: Mapped[str] = mapped_column(String(255), nullable=True)
    imap_password_encrypted: Mapped[str] = mapped_column(Text, nullable=True)
    imap_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_limit: Mapped[int] = mapped_column(Integer, default=50)
    health_score: Mapped[int] = mapped_column(Integer, default=100)
    dns_records: Mapped[dict] = mapped_column("dns_status", JSONB, default=dict, server_default=text("'{}'::jsonb"))
    warm_up_status: Mapped[str] = mapped_column(String(20), default="cold")
    warm_up_day: Mapped[int] = mapped_column(Integer, default=0)
    warmup_mode: Mapped[str] = mapped_column(String(30), default="peer_pool")
    warmup_target_limit: Mapped[int] = mapped_column(Integer, default=50)
    warmup_strategy: Mapped[str] = mapped_column(String(30), default="conservative")
    warmup_reply_rate: Mapped[int] = mapped_column(Integer, default=40)
    is_warmup_pool_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    spam_rescued_count: Mapped[int] = mapped_column(Integer, default=0)
    smtp_status: Mapped[str] = mapped_column(String(20), default="unknown")  # connected/disconnected/unknown
    stats: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    settings: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    consecutive_errors: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=True)
