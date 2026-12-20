"""
Email Service - Email Queue Control API
"""
from fastapi import APIRouter, Depends
from app.core.auth import get_current_user, get_admin_user, ServiceUser
from app.services.email_queue_service import EmailQueueService

router = APIRouter(prefix="/api/queue", tags=["Email Queue"])


@router.get("/stats")
async def queue_stats(user: ServiceUser = Depends(get_current_user)):
    return await EmailQueueService.get_stats(client_id=str(user.client_id))


@router.get("/log")
async def queue_log(limit: int = 50, user: ServiceUser = Depends(get_current_user)):
    entries = await EmailQueueService.get_log(limit=min(limit, 200), client_id=str(user.client_id))
    return {"entries": entries, "total": len(entries)}


@router.post("/start")
async def start_worker(user: ServiceUser = Depends(get_admin_user)):
    await EmailQueueService.start()
    return {"status": "started", "message": "Email generation worker and scanner started"}


@router.post("/stop")
async def stop_worker(user: ServiceUser = Depends(get_admin_user)):
    await EmailQueueService.stop()
    return {"status": "stopped", "message": "Email generation worker stopped"}


@router.post("/scan")
async def trigger_scan(user: ServiceUser = Depends(get_admin_user)):
    enqueued = await EmailQueueService.scan_for_eligible(client_id=str(user.client_id))
    return {"enqueued": enqueued, "message": f"Found and enqueued {enqueued} leads for email generation"}


@router.post("/clear")
async def clear_queue(user: ServiceUser = Depends(get_admin_user)):
    await EmailQueueService.clear_queue()
    return {"status": "cleared", "message": "Email generation queue cleared"}
