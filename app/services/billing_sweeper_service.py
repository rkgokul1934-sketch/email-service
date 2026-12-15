"""
GTMR Email Service - Billing Sweeper Service
Background worker that retries failed billing outbox entries.
Runs every 60 seconds. Max 5 retries with exponential backoff.
"""
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from sqlalchemy import select
from app.database import AsyncSessionFactory
from app.models.billing_outbox import BillingOutbox

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
SWEEP_INTERVAL_SECONDS = 60


class BillingSweeperService:
    _task: asyncio.Task | None = None

    @classmethod
    async def start(cls):
        if cls._task and not cls._task.done():
            return
        cls._task = asyncio.create_task(cls._run())
        logger.info("[BillingSweeper] Started")

    @classmethod
    async def stop(cls):
        if cls._task:
            cls._task.cancel()
            logger.info("[BillingSweeper] Stopped")

    @classmethod
    async def _run(cls):
        while True:
            try:
                await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
                await cls._sweep()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[BillingSweeper] Sweep error: {e}", exc_info=True)

    @classmethod
    async def _sweep(cls):
        from app.gtmr_client import gtmr_client
        now = datetime.now(timezone.utc)

        async with AsyncSessionFactory() as db:
            result = await db.execute(
                select(BillingOutbox)
                .where(
                    BillingOutbox.status == "pending",
                    BillingOutbox.retry_count < MAX_RETRIES,
                    BillingOutbox.next_retry_at <= now,
                )
                .limit(50)
                .with_for_update(skip_locked=True)
            )
            rows = result.scalars().all()

            if not rows:
                return

            logger.info(f"[BillingSweeper] Processing {len(rows)} pending billing events")

            for row in rows:
                try:
                    await gtmr_client.consume_ai_tokens(
                        client_id=row.client_id,
                        input_tokens=row.input_tokens,
                        output_tokens=row.output_tokens,
                        model=row.model,
                        ai_function=row.ai_function,
                        latency_ms=row.latency_ms,
                        reference_id=row.reference_id,
                        project_id=row.project_id,
                        idempotency_key=row.idempotency_key,
                    )
                    row.status = "sent"
                    row.sent_at = now
                    logger.info(f"[BillingSweeper] Sent billing event {row.id} (key={row.idempotency_key[:8]})")
                except Exception as e:
                    row.retry_count += 1
                    backoff_minutes = 2 ** row.retry_count
                    row.next_retry_at = now + timedelta(minutes=backoff_minutes)
                    row.last_error = str(e)[:500]
                    if row.retry_count >= MAX_RETRIES:
                        row.status = "failed"
                        logger.error(
                            f"[BillingSweeper] PERMANENT FAILURE — billing event {row.id} "
                            f"exhausted {MAX_RETRIES} retries. Manual review required. "
                            f"client={row.client_id} tokens={row.input_tokens}in+{row.output_tokens}out "
                            f"last_error={row.last_error}"
                        )
                    else:
                        logger.warning(
                            f"[BillingSweeper] Retry {row.retry_count}/{MAX_RETRIES} "
                            f"for billing event {row.id}, next at {row.next_retry_at}"
                        )

            await db.commit()
