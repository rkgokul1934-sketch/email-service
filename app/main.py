"""
GTMR Email Service - FastAPI Application
Standalone microservice for email generation, sending, and tracking.
"""
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import init_db
from app.services.email_queue_service import EmailQueueService
from app.services.email_sender_service import EmailSenderService

# Import models to register with SQLAlchemy
import app.models  # noqa: F401
from app.database import IS_SQLITE, _adapt_models_for_sqlite

if IS_SQLITE:
    _adapt_models_for_sqlite()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown."""
    # Create tables in dev mode
    if settings.DEBUG:
        await init_db()
        logger.info("Email service: database tables created")

    # Auto-start email generation queue if enabled
    if settings.EMAIL_QUEUE_ENABLED:
        try:
            await EmailQueueService.start()
            logger.info("Email generation queue auto-started")
        except Exception as e:
            logger.warning(f"Email queue start failed: {e}")

    # Auto-start email send worker if enabled
    if settings.EMAIL_SEND_ENABLED:
        try:
            await EmailSenderService.start()
            logger.info("Email send worker auto-started")
        except Exception as e:
            logger.warning(f"Email send worker start failed: {e}")

    # Auto-start billing sweeper only when integrated with external Core API
    if not settings.STANDALONE_MODE and settings.GTMR_API_URL:
        try:
            from app.services.billing_sweeper_service import BillingSweeperService
            await BillingSweeperService.start()
            logger.info("Billing sweeper service auto-started")
        except Exception as e:
            logger.warning(f"Billing sweeper start failed: {e}")

    # Auto-start autonomous warmup service (P2P Synthetic Pool + IMAP Rescue)
    try:
        from app.services.warmup_service import WarmupService
        await WarmupService.start()
        logger.info("Autonomous Warmup Service auto-started")
    except Exception as e:
        logger.warning(f"Warmup service start failed: {e}")

    # Auto-start domain health & DNSBL blacklist scanner
    try:
        from app.services.domain_health_service import DomainHealthService
        await DomainHealthService.start()
        logger.info("DomainHealthService auto-started")
    except Exception as e:
        logger.warning(f"DomainHealthService start failed: {e}")

    # Idempotently verify and update identity_map table on startup
    try:
        from app.database import engine, IS_SQLITE
        from sqlalchemy import text
        async with engine.begin() as conn:
            if IS_SQLITE:
                await conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS identity_map (
                        tracking_id VARCHAR(128) PRIMARY KEY,
                        project_id  VARCHAR(128) NOT NULL DEFAULT '',
                        client_id   VARCHAR(128) NOT NULL DEFAULT '',
                        created_at  BIGINT       NOT NULL DEFAULT 0
                    )
                """))
                await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_identity_project ON identity_map (project_id)"))
                await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_identity_client ON identity_map (client_id)"))
            else:
                await conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS identity_map (
                        tracking_id VARCHAR(128) PRIMARY KEY,
                        project_id  VARCHAR(128) NOT NULL DEFAULT '',
                        client_id   VARCHAR(128) NOT NULL DEFAULT '',
                        created_at  BIGINT       NOT NULL DEFAULT 0
                    );
                    ALTER TABLE identity_map ADD COLUMN IF NOT EXISTS project_id VARCHAR(128) NOT NULL DEFAULT '';
                    ALTER TABLE identity_map ADD COLUMN IF NOT EXISTS client_id VARCHAR(128) NOT NULL DEFAULT '';
                    ALTER TABLE identity_map ADD COLUMN IF NOT EXISTS created_at BIGINT NOT NULL DEFAULT 0;
                    CREATE INDEX IF NOT EXISTS idx_identity_project ON identity_map (project_id);
                    CREATE INDEX IF NOT EXISTS idx_identity_client  ON identity_map (client_id);
                """))
            logger.info("identity_map schema verified and updated")
    except Exception as e:
        logger.warning(f"identity_map migration warning: {e}")

    yield

    # Shutdown
    try:
        from app.services.domain_health_service import DomainHealthService
        await DomainHealthService.stop()
    except Exception:
        pass
    try:
        from app.services.warmup_service import WarmupService
        await WarmupService.stop()
    except Exception:
        pass
    try:
        from app.services.billing_sweeper_service import BillingSweeperService
        await BillingSweeperService.stop()
    except Exception:
        pass
    try:
        await EmailQueueService.stop()
    except Exception:
        pass
    try:
        await EmailSenderService.stop()
    except Exception:
        pass


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Standalone Email Outreach Service — Generation, Sending, Tracking & Queue",
    docs_url="/docs",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routes
from app.api.health import router as health_router
from app.api.auth import router as auth_router
from app.api.leads import router as leads_router
from app.api.emails import router as emails_router
from app.api.senders import router as senders_router
from app.api.policy import router as policy_router
from app.api.queue import router as queue_router
from app.api.send_queue import router as send_queue_router
from app.api.approve_queue import router as approve_queue_router
from app.api.templates import router as templates_router
from app.api.documents import router as documents_router
from app.api.tracking import router as tracking_router
from app.api.soul import router as soul_router

from fastapi import APIRouter
api_router = APIRouter(prefix="/api/v1/email-service")
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(leads_router)
api_router.include_router(emails_router)
api_router.include_router(senders_router)
api_router.include_router(policy_router)
api_router.include_router(queue_router)
api_router.include_router(send_queue_router)
api_router.include_router(approve_queue_router)
api_router.include_router(templates_router)
api_router.include_router(documents_router)
api_router.include_router(tracking_router)
api_router.include_router(soul_router)

app.include_router(api_router)
app.include_router(tracking_router)


@app.get("/")
async def root():
    return {
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/api/v1/health")
async def legacy_health():
    return {"status": "healthy", "service": "email-service"}


