"""Unit tests for local registration, login, and JWT verification."""
import unittest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.auth import _hash_password, _verify_password
from app.database import Base, _adapt_models_for_sqlite, get_db
from app.main import app


class TestLocalAuth(unittest.TestCase):
    def setUp(self):
        import asyncio
        _adapt_models_for_sqlite()
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        async def _init():
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

        asyncio.run(_init())

        async def _override_get_db():
            async with self.SessionLocal() as session:
                yield session
                await session.commit()

        app.dependency_overrides[get_db] = _override_get_db
        self.client = TestClient(app)

    def tearDown(self):
        import asyncio
        app.dependency_overrides.clear()
        asyncio.run(self.engine.dispose())

    def test_password_hash_and_verify(self):
        hashed = _hash_password("secret123")
        self.assertTrue(_verify_password("secret123", hashed))
        self.assertFalse(_verify_password("wrong", hashed))

    def test_register_login_and_me_flow(self):
        reg = self.client.post(
            "/api/v1/email-service/api/auth/register",
            json={"email": "Alice@Example.com", "password": "mypassword", "name": "Alice"},
        )
        self.assertEqual(reg.status_code, 201)
        data = reg.json()
        self.assertEqual(data["user"]["email"], "alice@example.com")
        self.assertTrue(data["access_token"])

        dup = self.client.post(
            "/api/v1/email-service/api/auth/register",
            json={"email": "alice@example.com", "password": "mypassword"},
        )
        self.assertEqual(dup.status_code, 409)

        bad = self.client.post(
            "/api/v1/email-service/api/auth/login",
            json={"email": "alice@example.com", "password": "wrongpassword"},
        )
        self.assertEqual(bad.status_code, 401)

        ok = self.client.post(
            "/api/v1/email-service/api/auth/login",
            json={"email": "alice@example.com", "password": "mypassword"},
        )
        self.assertEqual(ok.status_code, 200)
        token = ok.json()["access_token"]

        me = self.client.get(
            "/api/v1/email-service/api/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["email"], "alice@example.com")
        self.assertEqual(me.json()["role"], "admin")


if __name__ == "__main__":
    unittest.main()
