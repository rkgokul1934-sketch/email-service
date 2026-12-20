import functools
import inspect
import logging
import asyncio
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import List, Any, Set

logger = logging.getLogger(__name__)

# Global ContextVar to track AI token usage for the current request/job
pending_ai_usage: ContextVar[List[Any]] = ContextVar("pending_ai_usage", default=[])

# Track live billing tasks — prevents garbage collection before completion
_live_billing_tasks: Set[asyncio.Task] = set()


def auto_bill_ai_tokens(ai_function: str):
    """
    AOP Decorator for automatic dynamic token billing in the Email Microservice.
    Uses Transactional Outbox Pattern:
    1. Writes billing event to local billing_outbox table (durable).
    2. Fires fast-path HTTP call to Core API with unique idempotency_key.
    3. If fast-path HTTP fails, background BillingSweeperService retries with exponential backoff.
    """
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            idempotency_key = str(uuid.uuid4())
            logger.info(f"[AOP TRACE] Starting AOP decorator for function: {ai_function} (key={idempotency_key[:8]})")
            token_ai = pending_ai_usage.set([])

            sig = inspect.signature(func)
            bound = sig.bind_partial(*args, **kwargs)
            client_id = bound.arguments.get("client_id")

            if not client_id and "user" in bound.arguments:
                user = bound.arguments["user"]
                if hasattr(user, "client_id"):
                    client_id = user.client_id

            record_id = bound.arguments.get("record_id")
            project_id = bound.arguments.get("project_id")
            db = bound.arguments.get("db")

            logger.info(f"[AOP TRACE] Extracted client_id={client_id}, record_id={record_id}, project_id={project_id} for {ai_function}")
            try:
                result = await func(*args, **kwargs)
                return result
            except Exception as e:
                logger.error(f"[AOP TRACE] Exception caught in actual function '{ai_function}': {type(e).__name__}: {e}")
                raise
            finally:
                unbilled = pending_ai_usage.get()
                logger.info(f"[AOP TRACE] Finally block reached for {ai_function}. pending_ai_usage count = {len(unbilled)}")

                if not client_id:
                    logger.warning(f"[AOP TRACE] WARNING: No client_id found! Cannot bill for {ai_function} even if tokens exist.")

                from app.config import settings
                if unbilled and client_id and not getattr(settings, "STANDALONE_MODE", True):
                    total_in = sum(u.input_tokens for u in unbilled)
                    total_out = sum(u.output_tokens for u in unbilled)
                    total_latency = sum(u.latency_ms for u in unbilled)
                    model = unbilled[0].model if unbilled else "unknown"

                    if total_in > 0 or total_out > 0:
                        logger.info(f"[AOP TRACE] Auto-billing caught unbilled tokens ({total_in}in+{total_out}out) for {ai_function}")
                        # Step 1: Write to outbox (durable DB write)
                        outbox_id = await _write_billing_outbox(
                            db=db,
                            idempotency_key=idempotency_key,
                            client_id=str(client_id),
                            input_tokens=total_in,
                            output_tokens=total_out,
                            model=model,
                            ai_function=ai_function,
                            latency_ms=total_latency,
                            reference_id=str(record_id) if record_id else None,
                            project_id=str(project_id) if project_id else None,
                        )

                        if outbox_id:
                            # Step 2: Fast-path HTTP attempt
                            task = asyncio.create_task(
                                _fire_billing(
                                    outbox_id=outbox_id,
                                    client_id=str(client_id),
                                    input_tokens=total_in,
                                    output_tokens=total_out,
                                    model=model,
                                    ai_function=ai_function,
                                    latency_ms=total_latency,
                                    reference_id=str(record_id) if record_id else None,
                                    project_id=str(project_id) if project_id else None,
                                    idempotency_key=idempotency_key,
                                )
                            )
                            _live_billing_tasks.add(task)
                            task.add_done_callback(_live_billing_tasks.discard)
                    else:
                        logger.info(f"[AOP TRACE] No tokens consumed for {ai_function} (total_in=0, total_out=0)")

                pending_ai_usage.reset(token_ai)
                logger.info(f"[AOP TRACE] Finished AOP decorator for {ai_function}")

        return wrapper
    return decorator


async def _write_billing_outbox(
    db, idempotency_key: str, client_id: str, input_tokens: int, output_tokens: int,
    model: str, ai_function: str, latency_ms: int, reference_id: str | None, project_id: str | None
) -> uuid.UUID | None:
    """Write a pending billing event to the outbox table. Returns outbox row ID."""
    try:
        from app.models.billing_outbox import BillingOutbox
        from app.database import AsyncSessionFactory

        async with AsyncSessionFactory() as billing_db:
            row = BillingOutbox(
                idempotency_key=idempotency_key,
                client_id=client_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=model,
                ai_function=ai_function,
                latency_ms=latency_ms,
                reference_id=reference_id,
                project_id=project_id,
                status="pending",
            )
            billing_db.add(row)
            await billing_db.commit()
            await billing_db.refresh(row)
            logger.info(f"[AOP TRACE] Outbox row written: {row.id} key={idempotency_key[:8]}")
            return row.id
    except Exception as e:
        logger.error(f"[AOP TRACE] CRITICAL: Failed to write billing outbox: {e}", exc_info=True)
        return None


async def _fire_billing(
    outbox_id: uuid.UUID, client_id: str, input_tokens: int, output_tokens: int, model: str,
    ai_function: str, latency_ms: int, reference_id: str | None, project_id: str | None, idempotency_key: str
):
    """Fast-path: attempt HTTP immediately. Mark outbox row 'sent' on success."""
    from app.gtmr_client import gtmr_client
    from app.database import AsyncSessionFactory
    from app.models.billing_outbox import BillingOutbox
    from sqlalchemy import select

    try:
        logger.info(f"[AOP TRACE] Firing fast-path consume_ai_tokens API request for {ai_function} (client: {client_id}, key={idempotency_key[:8]})")
        await gtmr_client.consume_ai_tokens(
            client_id=client_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=model,
            ai_function=ai_function,
            latency_ms=latency_ms,
            reference_id=reference_id,
            project_id=project_id,
            idempotency_key=idempotency_key,
        )
        async with AsyncSessionFactory() as db:
            row = (await db.execute(
                select(BillingOutbox).where(BillingOutbox.id == outbox_id)
            )).scalar_one_or_none()
            if row:
                row.status = "sent"
                row.sent_at = datetime.now(timezone.utc)
                await db.commit()
        logger.info(f"[AOP TRACE] Fast-path billing completed successfully for {ai_function} (key={idempotency_key[:8]})")
    except Exception as e:
        logger.warning(
            f"[AOP TRACE] Fast-path billing failed (sweeper will retry): "
            f"key={idempotency_key[:8]} error={e}"
        )
