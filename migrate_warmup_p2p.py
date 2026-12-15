"""Migration script: Add Warmup P2P Pool columns and tables.

Idempotent migration: safe to run multiple times.
"""
import asyncio
import logging
from sqlalchemy import text
from app.database import engine

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("migrate_warmup_p2p")

SQL_STATEMENTS = [
    # 1. Update sender_identities with P2P warmup settings
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS warmup_mode VARCHAR(30) DEFAULT 'peer_pool';
    """,
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS warmup_target_limit INTEGER DEFAULT 50;
    """,
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS warmup_strategy VARCHAR(30) DEFAULT 'conservative';
    """,
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS warmup_reply_rate INTEGER DEFAULT 40;
    """,
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS is_warmup_pool_enabled BOOLEAN DEFAULT TRUE;
    """,
    """
    ALTER TABLE sender_identities
    ADD COLUMN IF NOT EXISTS spam_rescued_count INTEGER DEFAULT 0;
    """,

    # 2. Update warm_up_logs with date, allowed, rescues, replies, and decision
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS date DATE;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS emails_allowed INTEGER DEFAULT 0;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS spam_rescued_count INTEGER DEFAULT 0;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS replies_sent INTEGER DEFAULT 0;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS replies_received INTEGER DEFAULT 0;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS health_score INTEGER DEFAULT 100;
    """,
    """
    ALTER TABLE warm_up_logs
    ADD COLUMN IF NOT EXISTS decision VARCHAR(30) DEFAULT 'advance';
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_warm_up_logs_sender_date
    ON warm_up_logs (sender_id, date DESC);
    """,

    # 3. Create warmup_pool_messages table for P2P synthetic thread tracking
    """
    CREATE TABLE IF NOT EXISTS warmup_pool_messages (
        id UUID PRIMARY KEY,
        client_id UUID,
        sender_id UUID NOT NULL REFERENCES sender_identities(id) ON DELETE CASCADE,
        recipient_id UUID NOT NULL REFERENCES sender_identities(id) ON DELETE CASCADE,
        thread_token VARCHAR(64) NOT NULL,
        subject VARCHAR(255) NOT NULL,
        body TEXT NOT NULL,
        status VARCHAR(30) DEFAULT 'sent',
        error_message TEXT,
        sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        opened_at TIMESTAMPTZ,
        rescued_at TIMESTAMPTZ,
        replied_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_warmup_pool_token
    ON warmup_pool_messages (thread_token);
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_warmup_pool_recipient_status
    ON warmup_pool_messages (recipient_id, status);
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_warmup_pool_sender_sent
    ON warmup_pool_messages (sender_id, sent_at DESC);
    """,
]


async def run_migration():
    logger.info("Starting Warmup P2P Pool migration...")
    async with engine.begin() as conn:
        for idx, statement in enumerate(SQL_STATEMENTS, 1):
            stmt = statement.strip()
            if not stmt:
                continue
            logger.info(f"Executing step {idx}/{len(SQL_STATEMENTS)}...")
            await conn.execute(text(stmt))
    logger.info("Warmup P2P Pool migration completed successfully! 🎉")


if __name__ == "__main__":
    asyncio.run(run_migration())
