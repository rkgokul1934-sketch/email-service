"""
GTMR Email Service - Billing Outbox (Transactional Outbox Pattern)
Durable queue for pending billing events to Core API.
Prevents revenue leaks when Core API is temporarily unavailable.
"""
import uuid
from datetime import datetime, timezone
from sqlalchemy import String, Integer, DateTime, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class BillingOutbox(Base):
    """
    Outbox table for billing events. Written atomically with request processing.
    Processed by BillingSweeperService in the background.

    Status lifecycle: pending → sent | failed (after max_retries)
    """
    __tablename__ = "billing_outbox"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # Idempotency key — prevents double-billing on retry
    idempotency_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    client_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)

    # Billing payload
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    ai_function: Mapped[str] = mapped_column(String(50), nullable=False)
    latency_ms: Mapped[int] = mapped_column(default=0)
    reference_id: Mapped[str] = mapped_column(String(36), nullable=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=True)

    # Retry state
    status: Mapped[str] = mapped_column(
        String(10), default="pending", nullable=False, index=True
    )   # pending | sent | failed
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        index=True,
    )
    last_error: Mapped[str] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
