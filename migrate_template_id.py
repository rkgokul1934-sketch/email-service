import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from app.config import settings

async def migrate():
    engine = create_async_engine(settings.DATABASE_URL, echo=True)
    async with engine.begin() as conn:
        try:
            await conn.execute(text("ALTER TABLE email_documents ADD COLUMN template_id UUID DEFAULT NULL"))
            await conn.execute(text("CREATE INDEX ix_email_documents_template ON email_documents (template_id)"))
            print("Successfully added template_id to email_documents.")
        except Exception as e:
            print("Migration failed or already applied:", e)

asyncio.run(migrate())
