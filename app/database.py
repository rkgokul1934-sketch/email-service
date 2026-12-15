"""
GTMR Email Service - Database
Async SQLAlchemy engine and session factory.
Includes automatic SQLite type adaptation when DATABASE_URL uses sqlite+aiosqlite.
"""
import json
import uuid
from sqlalchemy import Text, CHAR
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

from app.config import settings

IS_SQLITE = settings.DATABASE_URL.startswith("sqlite")

_engine_kwargs = {"echo": settings.DEBUG, "pool_pre_ping": not IS_SQLITE}
if IS_SQLITE:
    _engine_kwargs["connect_args"] = {"timeout": 30}

engine = create_async_engine(settings.DATABASE_URL, **_engine_kwargs)
AsyncSessionFactory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class _SQLiteUUID(TypeDecorator):
    impl = CHAR(36)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


class _SQLiteJSON(TypeDecorator):
    impl = Text
    cache_ok = True

    def __init__(self, default_is_list: bool = False):
        super().__init__()
        self._default_is_list = default_is_list

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return json.dumps(value, default=str)

    def process_result_value(self, value, dialect):
        if value is None:
            return [] if self._default_is_list else {}
        if isinstance(value, (dict, list)):
            return value
        return json.loads(value)


class _SQLiteUUIDArray(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return "[]"
        return json.dumps([str(v) for v in value])

    def process_result_value(self, value, dialect):
        if not value:
            return []
        raw = json.loads(value) if isinstance(value, str) else value
        return [v if isinstance(v, uuid.UUID) else uuid.UUID(str(v)) for v in raw]


def _adapt_models_for_sqlite():
    """Adapt PostgreSQL-specific column types/defaults to SQLite without altering model files."""
    if not IS_SQLITE:
        return
    from sqlalchemy import text, DefaultClause
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID, JSONB as PG_JSONB, ARRAY as PG_ARRAY

    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, PG_UUID):
                col.type = _SQLiteUUID()
            elif isinstance(col.type, PG_JSONB):
                is_list = col.server_default is not None and "[]" in str(getattr(col.server_default, "arg", ""))
                col.type = _SQLiteJSON(default_is_list=is_list)
            elif isinstance(col.type, PG_ARRAY):
                col.type = _SQLiteUUIDArray()

            if col.server_default is not None:
                arg_str = str(getattr(col.server_default, "arg", "")).strip()
                if arg_str == "now()":
                    col.server_default = DefaultClause(text("CURRENT_TIMESTAMP"))
                elif "::jsonb" in arg_str:
                    cleaned = arg_str.replace("::jsonb", "")
                    col.server_default = DefaultClause(text(cleaned))
                elif arg_str == "{}":
                    col.server_default = DefaultClause(text("'[]'"))


async def get_db():
    async with AsyncSessionFactory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db():
    """Create all tables (dev mode)."""
    _adapt_models_for_sqlite()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
