import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from seed_all_templates import templates

async def seed():
    engine = create_async_engine("postgresql+asyncpg://gtmr:gtmr_secret@127.0.0.1:5432/email_db_dev", echo=False)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM email_templates"))
        print("Cleared pg DB.")
        
        # templates format: (id, client_id, project_id, name, desc, type, sub, body, tone, vars, is_active, is_preset, created_by, c_at, u_at)
        for t in templates:
            # is_active and is_preset are 1/0 in tuple, pg requires boolean True/False
            await conn.execute(text("""
                INSERT INTO email_templates (id, client_id, project_id, name, description, email_type, subject, body, tone, variables, is_active, is_preset, created_by, created_at, updated_at)
                VALUES (:id, :client_id, :project_id, :name, :description, :email_type, :subject, :body, :tone, CAST(:variables AS JSONB), :is_active, :is_preset, :created_by, :created_at, :updated_at)
            """), {
                "id": t[0], "client_id": t[1], "project_id": t[2], "name": t[3], "description": t[4], "email_type": t[5],
                "subject": t[6], "body": t[7], "tone": t[8], "variables": t[9], "is_active": bool(t[10]), "is_preset": bool(t[11]),
                "created_by": t[12], "created_at": t[13], "updated_at": t[14]
            })
        print("Seeded successfully!")

asyncio.run(seed())
