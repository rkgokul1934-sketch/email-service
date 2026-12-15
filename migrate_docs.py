import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from app.config import settings

async def migrate():
    engine = create_async_engine(settings.DATABASE_URL, echo=True)
    async with engine.begin() as conn:
        try:
            await conn.execute(text("ALTER TABLE email_documents ADD COLUMN project_ids UUID[] DEFAULT '{}'"))
            await conn.execute(text("ALTER TABLE email_documents DROP COLUMN project_id"))
            print("Successfully migrated email_documents table.")
        except Exception as e:
            print("Migration failed or already applied:", e)

asyncio.run(migrate())
