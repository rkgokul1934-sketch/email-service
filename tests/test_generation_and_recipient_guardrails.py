"""Unit tests for generation-time spam checks, prompt hygiene, and recipient guardrails."""
import asyncio
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.ai_provider import _FORMATTING_RULES
from app.database import Base, _adapt_models_for_sqlite
from app.models.email_send_job import EmailSendJob
from app.services.email_sender_service import EmailSenderService
from app.services.email_service import EmailService
from app.services.spam_checker_service import SpamCheckerService


class TestGenerationAndRecipientGuardrails(unittest.TestCase):
    def test_prompt_rules_avoid_spam_triggers_and_enforce_https(self):
        self.assertNotIn("100% free", _FORMATTING_RULES.split("NEVER")[0].lower())
        self.assertIn("https://", _FORMATTING_RULES.lower())
        self.assertIn("shortener", _FORMATTING_RULES.lower())
        self.assertIn("re:", _FORMATTING_RULES.lower())

    def test_spam_checker_flags_http_and_unresolved_placeholders(self):
        res_http = SpamCheckerService.analyze_email(
            subject="Workflow idea for Acme",
            body="Hi Sam,\n\nSee http://acme.example.com/demo for details.\n\nBest,\nAlex",
        )
        self.assertTrue(any("http://" in w for w in res_http["warnings"]))

        res_ph = SpamCheckerService.analyze_email(
            subject="Hello {{first_name}}",
            body="Hi {{first_name}},\n\nI saw [Company Name] is growing.\n\nBest,\nAlex",
        )
        self.assertFalse(res_ph["passed"])
        self.assertTrue(any("placeholder" in r.lower() for r in res_ph["blocking_reasons"]))

        # Nested [brackets] inside {[ai: ...]} must both parse as an AI block and flag if unresolved
        from app.core.ai_provider import _parse_ai_blocks
        raw_nested = "{[ai: help Acme with [custom SaaS] without metrics]}"
        parsed = _parse_ai_blocks(raw_nested)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["original"], raw_nested)

        res_nested_ai = SpamCheckerService.analyze_email(
            subject="Thought for Acme",
            body=f"Hi there,\n\n{raw_nested}\n\nBest,\nAlex",
        )
        self.assertFalse(res_nested_ai["passed"])
        self.assertTrue(any("placeholder" in r.lower() for r in res_nested_ai["blocking_reasons"]))

    def test_validate_email_content_blocks_placeholders_allows_markdown_links(self):
        ok_valid, reason_ok = EmailService.validate_email_content(
            "Workflow note for Acme",
            "Hi Jordan,\n\nCheck [our overview](https://acme.example.com/overview) when free.\n\nBest,\nAlex",
        )
        self.assertTrue(ok_valid, reason_ok)

        bad_valid, reason_bad = EmailService.validate_email_content(
            "Idea for {{company_name}}",
            "Hi Jordan,\n\nQuick note.\n\nBest,\nAlex",
        )
        self.assertFalse(bad_valid)
        self.assertIn("placeholder", reason_bad.lower())

    def test_generate_email_runs_spam_check_and_auto_rewrites(self):
        _adapt_models_for_sqlite()
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def _run():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            spammy_reply = {
                "subject": "RE: ACT NOW!! 100% FREE GUARANTEED MONEY!!!",
                "body": "Hi Sarah,\n\nCLICK HERE for RISK-FREE CASH BONUS at https://bit.ly/abc!!!\n\nBest,\nAlex",
                "tone_used": "professional",
                "confidence_score": 88,
            }
            clean_reply = {
                "subject": "Thought on Acme's onboarding flow",
                "body": (
                    "Hi Sarah,\n\n"
                    "Noticed Acme expanded into three regions this quarter. Would a 15-minute chat make sense?\n\n"
                    "Best,\nAlex"
                ),
                "tone_used": "professional",
                "confidence_score": 90,
            }

            from app.core.ai_provider import bedrock_ai as real_ai
            with patch("app.services.email_service.gtmr_client") as mock_gtmr, \
                 patch.object(type(real_ai), "is_configured", new_callable=PropertyMock, return_value=True), \
                 patch.object(real_ai, "generate_outreach_email", new=AsyncMock(side_effect=[spammy_reply, clean_reply])) as mock_gen, \
                 patch("app.api.policy.get_effective_policy", new=AsyncMock(return_value={})):
                mock_gtmr.get_record = AsyncMock(return_value={"data": {"name": "Sarah", "email": "sarah@acme.com"}})
                mock_gtmr.get_soul = AsyncMock(return_value={"company_name": "GTMR"})
                mock_gtmr.get_lead_summary = AsyncMock(return_value=None)
                mock_gtmr.get_sender_profile = AsyncMock(return_value={"name": "Alex", "company_name": "GTMR", "email": "alex@gtmr.ai"})
                mock_gtmr.get_sender_identity = AsyncMock(return_value={"name": "Alex"})
                mock_gtmr.get_sender_name = AsyncMock(return_value="Alex")
                mock_gtmr.get_sender_info = AsyncMock(return_value={})
                mock_gtmr.get_notes = AsyncMock(return_value=[])
                mock_gtmr.get_activity_notes = AsyncMock(return_value=[])
                mock_gtmr.get_pipeline_stage = AsyncMock(return_value="cold")

                async with SessionLocal() as db:
                    res = await EmailService.generate_email(
                        db=db,
                        project_id=uuid.uuid4(),
                        client_id=uuid.uuid4(),
                        record_id=uuid.uuid4(),
                        user_id=uuid.uuid4(),
                        include_website_content=False,
                        include_activity_notes=False,
                    )
                    await db.commit()
                    draft = res["email"]
                    self.assertEqual(mock_gen.await_count, 2)
                    self.assertTrue(draft.ai_metadata["spam_passed"])
                    self.assertLess(draft.ai_metadata["spam_score"], 30)

            await engine.dispose()

        asyncio.run(_run())

    def test_recipient_timezone_and_frequency_follow_up_guardrails(self):
        self.assertEqual(
            EmailSenderService._resolve_recipient_timezone({"country": "USA"}),
            "America/New_York",
        )
        self.assertEqual(
            EmailSenderService._resolve_recipient_timezone({"country": "UK"}),
            "Europe/London",
        )
        self.assertEqual(
            EmailSenderService._resolve_recipient_timezone({"timezone": "Europe/Paris", "country": "US"}),
            "Europe/Paris",
        )

        _adapt_models_for_sqlite()
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def _run():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            client_id = uuid.uuid4()
            project_id = uuid.uuid4()
            now = datetime.now(timezone.utc)

            async with SessionLocal() as db:
                # Consent guardrail
                skip_consent = await EmailSenderService._check_recipient_guardrails(
                    db, client_id, project_id, "lead@acme.com", "cold_outreach",
                    {"name": "Sam"}, {},
                    {"deliverability_guardrails": {"require_recipient_consent": True}},
                )
                self.assertIn("consent", skip_consent.lower())

                # Stop on reply
                skip_reply = await EmailSenderService._check_recipient_guardrails(
                    db, client_id, project_id, "lead@acme.com", "follow_up",
                    {"replied": True}, {},
                    {"deliverability_guardrails": {"stop_on_reply": True}},
                )
                self.assertIn("replied", skip_reply.lower())

                # Cooldown & follow-up cap
                db.add(EmailSendJob(
                    client_id=client_id,
                    email_draft_id=uuid.uuid4(),
                    sender_id=uuid.uuid4(),
                    record_id=uuid.uuid4(),
                    project_id=project_id,
                    recipient_email="lead@acme.com",
                    status="sent",
                    created_at=now - timedelta(hours=6),
                ))
                await db.commit()

                skip_cooldown = await EmailSenderService._check_recipient_guardrails(
                    db, client_id, project_id, "lead@acme.com", "follow_up",
                    {}, {},
                    {"rate_limits": {"min_days_between_recipient_emails": 2}},
                )
                self.assertIn("cooldown", skip_cooldown.lower())

                skip_fu = await EmailSenderService._check_recipient_guardrails(
                    db, client_id, project_id, "lead@acme.com", "follow_up",
                    {}, {},
                    {"rate_limits": {"min_days_between_recipient_emails": 0}, "deliverability_guardrails": {"max_follow_ups": 1}},
                )
                self.assertIn("follow-up cap", skip_fu.lower())

            await engine.dispose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
