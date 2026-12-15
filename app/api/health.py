from fastapi import APIRouter
from app.services.email_sender_service import EmailSenderService

router = APIRouter(tags=["Health"])


@router.get("/health")
async def health():
    running = getattr(EmailSenderService, "_running", False)
    r = await EmailSenderService.get_redis()
    last_heartbeat = None
    try:
        last_heartbeat = await r.get("gtmr:email_scanner_heartbeat")
    except Exception:
        pass

    return {
        "status": "healthy" if running else "degraded",
        "service": "email-service",
        "worker_running": running,
        "scanner_last_seen": last_heartbeat,
    }
