"""Migration script: Add sender rotation columns and indexes."""
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from app.config import settings

async def migrate():
    engine = create_async_engine(settings.DATABASE_URL, echo=True)
    async with engine.begin() as conn:
        statements = [
            "ALTER TABLE sender_identities ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ DEFAULT NULL;",
            "ALTER TABLE sender_identities ADD COLUMN IF NOT EXISTS consecutive_errors INTEGER DEFAULT 0;",
            "ALTER TABLE campaign_senders ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;",
            "ALTER TABLE campaign_senders ADD COLUMN IF NOT EXISTS rotation_weight INTEGER DEFAULT 1;",
            "ALTER TABLE campaign_senders ADD COLUMN IF NOT EXISTS last_assigned_at TIMESTAMPTZ DEFAULT NULL;",
            "ALTER TABLE email_drafts ADD COLUMN IF NOT EXISTS sender_id UUID DEFAULT NULL;",
            "CREATE INDEX IF NOT EXISTS ix_sender_last_used ON sender_identities (last_used_at);",
            "CREATE INDEX IF NOT EXISTS ix_campaign_sender_active ON campaign_senders (project_id, is_active);",
            "CREATE INDEX IF NOT EXISTS ix_email_drafts_sender ON email_drafts (sender_id);",
        ]
        for stmt in statements:
            try:
                await conn.execute(text(stmt))
                print(f"Executed: {stmt}")
            except Exception as e:
                print(f"Skipped or already applied: {stmt} -> {e}")

if __name__ == "__main__":
    asyncio.run(migrate())
