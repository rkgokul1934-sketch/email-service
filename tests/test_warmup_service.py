import uuid
from datetime import datetime, timezone, timedelta, date
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.sender_identity import SenderIdentity
from app.models.warm_up_log import WarmUpLog
from app.models.warmup_pool_message import WarmupPoolMessage
from app.models.email_send_job import EmailSendJob
from app.services.warmup_service import WarmupService


def make_warming_sender(email="alex@domain-a.com", day=1, daily_limit=2, target_limit=50, strategy="conservative"):
    s = SenderIdentity()
    s.id = uuid.uuid4()
    s.client_id = uuid.uuid4()
    s.email = email
    s.domain = email.split("@")[1]
    s.display_name = "Alex"
    s.daily_limit = daily_limit
    s.warm_up_day = day
    s.warm_up_status = "active"
    s.warmup_mode = "peer_pool"
    s.warmup_strategy = strategy
    s.warmup_target_limit = target_limit
    s.warmup_reply_rate = 40
    s.is_warmup_pool_enabled = True
    s.spam_rescued_count = 0
    s.health_score = 100
    s.smtp_status = "connected"
    s.stats = {
        "warmup_strategy": strategy,
        "warmup_total_days": 28,
        "warmup_schedule": {1: 2, 2: 4, 3: 6, 4: 8, 5: 10, 28: 50},
    }
    return s


async def test_warmup_advance_day():
    """Healthy deliverability (0% bounce rate) advances day and steps up daily limit."""
    db = AsyncMock()
    sender = make_warming_sender(day=1, daily_limit=2, target_limit=50)

    # Mock zero bounces and 2 sends
    call_idx = 0
    async def mock_execute(query):
        nonlocal call_idx
        call_idx += 1
        m = MagicMock()
        try:
            params = query.compile().params
            status_param = params.get("status_1") or params.get("status_2") or ""
        except Exception:
            status_param = ""

        if status_param == "bounced":
            m.scalar.return_value = 0  # 0 bounces
        elif status_param == "sent":
            m.scalar.return_value = 2  # 2 sends
        else:
            m.scalar.return_value = 0
        return m

    db.execute = mock_execute
    db.add = MagicMock()

    result = await WarmupService._evaluate_sender_day(db, sender, date.today())
    assert result["decision"] == "advance"
    assert sender.warm_up_day == 2
    assert sender.daily_limit >= 3
    print("PASS: test_warmup_advance_day")


async def test_warmup_hold_day():
    """Moderate bounce rate (3.5%) holds sender at current day to stabilize domain."""
    db = AsyncMock()
    sender = make_warming_sender(day=5, daily_limit=10, target_limit=50)

    # Mock 100 sends and 3.5 bounces
    async def mock_execute(query):
        m = MagicMock()
        try:
            params = query.compile().params
            status_param = params.get("status_1") or params.get("status_2") or ""
        except Exception:
            status_param = ""

        if status_param == "bounced":
            m.scalar.return_value = 4  # 4% bounce rate
        elif status_param == "sent":
            m.scalar.return_value = 100
        else:
            m.scalar.return_value = 0
        return m

    db.execute = mock_execute
    db.add = MagicMock()

    result = await WarmupService._evaluate_sender_day(db, sender, date.today())
    assert result["decision"] == "hold"
    assert sender.warm_up_day == 5
    assert sender.daily_limit == 10
    print("PASS: test_warmup_hold_day")


async def test_warmup_cooldown_day():
    """High bounce rate (8%) triggers cooldown and cuts limit by 30%."""
    db = AsyncMock()
    sender = make_warming_sender(day=10, daily_limit=20, target_limit=50)

    async def mock_execute(query):
        m = MagicMock()
        try:
            params = query.compile().params
            status_param = params.get("status_1") or params.get("status_2") or ""
        except Exception:
            status_param = ""

        if status_param == "bounced":
            m.scalar.return_value = 8  # 8 bounces
        elif status_param == "sent":
            m.scalar.return_value = 100  # 100 sends
        else:
            m.scalar.return_value = 0
        return m

    db.execute = mock_execute
    db.add = MagicMock()

    result = await WarmupService._evaluate_sender_day(db, sender, date.today())
    assert result["decision"] == "cooldown"
    assert sender.daily_limit < 20
    assert sender.daily_limit == 14  # 20 * 0.7
    print("PASS: test_warmup_cooldown_day")


async def test_warmup_completion():
    """Reaching target daily limit marks sender as fully warm."""
    db = AsyncMock()
    sender = make_warming_sender(day=28, daily_limit=48, target_limit=50)

    async def mock_execute(query):
        m = MagicMock()
        try:
            params = query.compile().params
            status_param = params.get("status_1") or params.get("status_2") or ""
        except Exception:
            status_param = ""

        if status_param == "bounced":
            m.scalar.return_value = 0
        elif status_param == "sent":
            m.scalar.return_value = 48
        else:
            m.scalar.return_value = 0
        return m

    db.execute = mock_execute
    db.add = MagicMock()

    result = await WarmupService._evaluate_sender_day(db, sender, date.today())
    assert result["decision"] == "completed"
    assert sender.warm_up_status == "warm"
    assert sender.daily_limit == 50
    print("PASS: test_warmup_completion")
