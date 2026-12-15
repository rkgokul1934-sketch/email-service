"""Unit tests for EmailRotationService."""
import uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.models.sender_identity import SenderIdentity
from app.models.campaign_sender import CampaignSender
from app.models.email_send_job import EmailSendJob
from app.services.email_rotation_service import EmailRotationService


def make_sender(email: str, domain: str, daily_limit: int = 50, health: int = 100, last_used=None):
    s = SenderIdentity()
    s.id = uuid.uuid4()
    s.client_id = uuid.uuid4()
    s.email = email
    s.domain = domain
    s.display_name = email.split("@")[0].capitalize()
    s.daily_limit = daily_limit
    s.health_score = health
    s.is_active = True
    s.is_verified = True
    s.smtp_status = "connected"
    s.last_used_at = last_used
    s.stats = {}
    s.settings = {}
    return s


@pytest.mark.asyncio
async def test_domain_balanced_strategy():
    """Domain-balanced strategy should alternate between domains."""
    db = AsyncMock()
    s1 = make_sender("alex@domain-a.com", "domain-a.com", last_used=datetime.now(timezone.utc) - timedelta(minutes=10))
    s2 = make_sender("bob@domain-a.com", "domain-a.com", last_used=datetime.now(timezone.utc) - timedelta(minutes=20))
    s3 = make_sender("carol@domain-b.com", "domain-b.com", last_used=datetime.now(timezone.utc) - timedelta(minutes=30))

    # Mock count of sends today for each domain
    # Let domain-a have 5 sends today, domain-b have 1 send today
    async def mock_execute(query):
        mock_res = MagicMock()
        query_str = str(query)
        if "COUNT" in query_str.upper():
            if str(s3.id) in query_str:
                mock_res.scalar.return_value = 1
            else:
                mock_res.scalar.return_value = 5
        return mock_res

    db.execute = mock_execute

    candidates = [s1, s2, s3]
    chosen = await EmailRotationService._apply_strategy(
        db=db,
        candidates=candidates,
        strategy="domain_balanced",
        project_id=uuid.uuid4(),
        policy={},
    )
    # domain-b has fewer sends today, so carol@domain-b.com should be chosen!
    assert chosen.email == "carol@domain-b.com"


@pytest.mark.asyncio
async def test_round_robin_strategy():
    """Round robin strategy picks sender with oldest last_used_at."""
    db = AsyncMock()
    t_now = datetime.now(timezone.utc)
    s1 = make_sender("alex@domain-a.com", "domain-a.com", last_used=t_now - timedelta(minutes=5))
    s2 = make_sender("bob@domain-b.com", "domain-b.com", last_used=t_now - timedelta(minutes=35))
    s3 = make_sender("carol@domain-c.com", "domain-c.com", last_used=t_now - timedelta(minutes=15))

    chosen = await EmailRotationService._apply_strategy(
        db=db,
        candidates=[s1, s2, s3],
        strategy="round_robin",
        project_id=uuid.uuid4(),
        policy={},
    )
    assert chosen.email == "bob@domain-b.com"


@pytest.mark.asyncio
async def test_capacity_weighted_strategy():
    """Capacity weighted strategy picks sender with most remaining daily sends."""
    db = AsyncMock()
    s1 = make_sender("alex@domain-a.com", "domain-a.com", daily_limit=50)
    s2 = make_sender("bob@domain-b.com", "domain-b.com", daily_limit=100)

    # Mock daily counts: s1 has 10 sends (40 left), s2 has 20 sends (80 left)
    async def mock_execute(query):
        mock_res = MagicMock()
        query_str = str(query)
        if str(s1.id) in query_str:
            mock_res.scalar.return_value = 10
        else:
            mock_res.scalar.return_value = 20
        return mock_res

    db.execute = mock_execute

    chosen = await EmailRotationService._apply_strategy(
        db=db,
        candidates=[s1, s2],
        strategy="capacity_weighted",
        project_id=uuid.uuid4(),
        policy={},
    )
    assert chosen.email == "bob@domain-b.com"


@pytest.mark.asyncio
async def test_thread_stickiness_preserves_sender():
    """Thread stickiness should return the original sender who previously sent to this lead."""
    db = AsyncMock()
    client_id = uuid.uuid4()
    project_id = uuid.uuid4()
    record_id = uuid.uuid4()
    original_sender = make_sender("alex@domain-a.com", "domain-a.com")
    original_sender.client_id = client_id

    prior_job = EmailSendJob()
    prior_job.sender_id = original_sender.id
    prior_job.project_id = project_id
    prior_job.record_id = record_id
    prior_job.status = "sent"

    mock_job_res = MagicMock()
    mock_job_res.scalar_one_or_none.return_value = prior_job

    mock_sender_res = MagicMock()
    mock_sender_res.scalar_one_or_none.return_value = original_sender

    call_count = 0
    async def mock_execute(query):
        nonlocal call_count
        call_count += 1
        query_str = str(query)
        if "email_send_jobs" in query_str.lower():
            return mock_job_res
        elif "sender_identities" in query_str.lower():
            return mock_sender_res
        m = MagicMock()
        m.scalar.return_value = 0
        return m

    db.execute = mock_execute

    chosen = await EmailRotationService.select_sender_for_email(
        db=db,
        project_id=project_id,
        client_id=client_id,
        record_id=record_id,
        policy={"rotation": {"thread_stickiness": True}},
        enforce_limits=False,
    )

    assert chosen is not None
    assert chosen.email == "alex@domain-a.com"
