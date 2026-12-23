"""Unit tests for Option B: Standalone Leads, Manual Draft, IMAP Reply Stop, and Core-API Fallbacks."""
import asyncio
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.auth import _hash_password, _issue_access_token
from app.database import Base, _adapt_models_for_sqlite, get_db
from app.main import app
from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.local_lead import LocalLead
from app.models.local_user import LocalUser
from app.models.sender_identity import SenderIdentity
from app.services.email_sender_service import EmailSenderService
from app.services.email_service import EmailService
from app.services.warmup_service import WarmupService


class TestStandaloneMode(unittest.TestCase):
    def setUp(self):
        _adapt_models_for_sqlite()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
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

        self.client_id = uuid.uuid4()
        self.user_id = uuid.uuid4()
        user = LocalUser(
            id=self.user_id,
            client_id=self.client_id,
            email="admin@local.dev",
            name="Admin",
            role="admin",
            password_hash=_hash_password("pass123"),
        )
        token = _issue_access_token(user)
        self.headers = {"Authorization": f"Bearer {token}"}

    def tearDown(self):
        app.dependency_overrides.clear()
        asyncio.run(self.engine.dispose())

    def test_leads_crud_import_and_manual_draft_api(self):
        # 1. Bulk import with duplicate deduplication
        imp = self.client.post(
            "/api/v1/email-service/api/leads/import",
            headers=self.headers,
            json={
                "leads": [
                    {"email": "Alice@Acme.com", "name": "Alice", "company_name": "Acme", "country": "USA"},
                    {"email": "alice@acme.com", "name": "Alice Dup"},
                ]
            },
        )
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["imported"], 1)
        self.assertEqual(imp.json()["skipped"], 1)

        # 1b. Update lead email & details via PATCH
        listed = self.client.get("/api/v1/email-service/api/leads/", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        lead_id = listed.json()["leads"][0]["id"]
        bad_patch = self.client.patch(
            f"/api/v1/email-service/api/leads/{lead_id}",
            headers=self.headers,
            json={"email": "not-an-email"},
        )
        self.assertEqual(bad_patch.status_code, 400)
        ok_patch = self.client.patch(
            f"/api/v1/email-service/api/leads/{lead_id}",
            headers=self.headers,
            json={"email": "alice@acme.io", "name": "Alice Updated", "company_name": "Acme IO"},
        )
        self.assertEqual(ok_patch.status_code, 200)
        self.assertEqual(ok_patch.json()["lead"]["email"], "alice@acme.io")
        self.assertEqual(ok_patch.json()["lead"]["name"], "Alice Updated")

        # 2. Spammy manual draft blocked on auto_approve
        with patch("app.api.policy.get_effective_policy", new=AsyncMock(return_value={})):
            spam_res = self.client.post(
                "/api/v1/email-service/api/emails/manual-draft",
                headers=self.headers,
                json={
                    "recipient_email": "alice@acme.com",
                    "subject": "ACT NOW!! 100% FREE GUARANTEED MONEY!!!",
                    "body": "Hi Alice,\n\nCLICK HERE for CASH BONUS at https://bit.ly/x!!!\n\nBest,\nAdmin",
                    "auto_approve": True,
                },
            )
            self.assertEqual(spam_res.status_code, 400)
            self.assertIn("Spam guardrail blocked", spam_res.json()["detail"])

            # 3. Clean manual draft approved cleanly
            ok_res = self.client.post(
                "/api/v1/email-service/api/emails/manual-draft",
                headers=self.headers,
                json={
                    "recipient_email": "alice@acme.com",
                    "recipient_name": "Alice",
                    "company_name": "Acme",
                    "country": "USA",
                    "subject": "Thought on Acme onboarding",
                    "body": "Hi Alice,\n\nSharing a brief workflow idea for Acme.\n\nBest,\nAdmin",
                    "auto_approve": True,
                },
            )
            self.assertEqual(ok_res.status_code, 200)
            payload = ok_res.json()
            self.assertEqual(payload["email"]["status"], "approved")
            self.assertTrue(payload["spam_check"]["passed"])
            self.assertTrue(payload["email"]["context_snapshot"]["standalone"])

    def test_scan_for_sendable_uses_local_lead_without_core_api(self):
        async def _run():
            lead_id = uuid.uuid4()
            project_id = uuid.uuid4()
            sender_id = uuid.uuid4()
            async with self.SessionLocal() as db:
                db.add(SenderIdentity(
                    id=sender_id,
                    client_id=self.client_id,
                    email="alex@acme.dev",
                    domain="acme.dev",
                    smtp_host="smtp.acme.dev",
                    smtp_username="alex@acme.dev",
                    smtp_password_encrypted="enc",
                    is_active=True,
                    is_verified=True,
                ))
                db.add(LocalLead(
                    id=lead_id,
                    client_id=self.client_id,
                    project_id=project_id,
                    email="sarah@gmail.com",
                    name="Sarah",
                    company_name="Beta",
                    country="IN",
                ))
                db.add(EmailDraft(
                    client_id=self.client_id,
                    project_id=project_id,
                    record_id=lead_id,
                    email_type="cold_outreach",
                    subject="Note on Beta workflow",
                    body="Hi Sarah,\n\nHappy to share a short note.\n\nBest,\nAlex",
                    status="approved",
                    sender_id=sender_id,
                    context_snapshot={"standalone": True},
                ))
                await db.commit()

            with patch("app.services.email_sender_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailSenderService, "_get_policy", new=AsyncMock(return_value={"deliverability_guardrails": {"verify_recipient_mx": False}})), \
                 patch.object(EmailSenderService, "_check_sender_guardrails", new=AsyncMock(return_value=None)), \
                 patch.object(EmailSenderService, "get_redis", new=AsyncMock(return_value=AsyncMock())), \
                 patch("app.services.email_sender_service.gtmr_client") as mock_gtmr:
                # Fail loudly if gtmr_client were called
                mock_gtmr.get_service_token = AsyncMock(side_effect=AssertionError("Should not call Core API"))
                enqueued = await EmailSenderService.scan_for_sendable()
                self.assertEqual(enqueued, 1)

            async with self.SessionLocal() as db:
                jobs = (await db.execute(select(EmailSendJob))).scalars().all()
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0].recipient_email, "sarah@gmail.com")

        asyncio.run(_run())

    def test_imap_reply_detection_marks_lead_replied_and_stops_followups(self):
        raw_reply = (
            b"From: Lead One <lead1@acme.com>\r\n"
            b"Subject: Re: Quick note\r\n"
            b"Message-ID: <reply-1@acme.com>\r\n"
            b"In-Reply-To: <msg-123@acme.dev>\r\n"
            b"References: <msg-123@acme.dev>\r\n"
            b"\r\n"
        )
        parsed = WarmupService._parse_inbound_reply_headers(raw_reply, "alex@acme.dev")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["from_email"], "lead1@acme.com")
        self.assertEqual(parsed["message_id"], "<reply-1@acme.com>")
        self.assertIn("<msg-123@acme.dev>", parsed["ref_ids"])

        # Auto-submitted OOO should be ignored
        raw_ooo = (
            b"From: Lead One <lead1@acme.com>\r\n"
            b"Auto-Submitted: auto-replied\r\n"
            b"In-Reply-To: <msg-123@acme.dev>\r\n\r\n"
        )
        self.assertIsNone(WarmupService._parse_inbound_reply_headers(raw_ooo, "alex@acme.dev"))

        async def _run():
            lead_id = uuid.uuid4()
            project_id = uuid.uuid4()
            draft_id = uuid.uuid4()
            sender = SenderIdentity(
                id=uuid.uuid4(),
                client_id=self.client_id,
                email="alex@acme.dev",
                domain="acme.dev",
                smtp_host="smtp.acme.dev",
                smtp_username="alex@acme.dev",
                smtp_password_encrypted="enc",
            )
            async with self.SessionLocal() as db:
                db.add(sender)
                db.add(LocalLead(
                    id=lead_id,
                    client_id=self.client_id,
                    project_id=project_id,
                    email="lead1@acme.com",
                    name="Lead One",
                ))
                db.add(EmailDraft(
                    id=draft_id,
                    client_id=self.client_id,
                    project_id=project_id,
                    record_id=lead_id,
                    email_type="cold_outreach",
                    subject="Quick note",
                    body="Hi Lead,\n\nQuick note.",
                    status="sent",
                    sender_id=sender.id,
                ))
                db.add(EmailSendJob(
                    client_id=self.client_id,
                    email_draft_id=draft_id,
                    sender_id=sender.id,
                    record_id=lead_id,
                    project_id=project_id,
                    recipient_email="lead1@acme.com",
                    status="sent",
                    sent_at=datetime.now(timezone.utc),
                    smtp_response={"success": True, "message_id": "<msg-123@acme.dev>"},
                ))
                await db.commit()

                ok = await WarmupService.process_inbound_reply(db, sender, parsed)
                # Two additional separate replies on the same thread + 1 duplicate re-scan of reply-2
                parsed_2 = {**parsed, "message_id": "<reply-2@acme.com>"}
                parsed_3 = {**parsed, "message_id": "<reply-3@acme.com>"}
                await WarmupService.process_inbound_reply(db, sender, parsed_2)
                await WarmupService.process_inbound_reply(db, sender, parsed_2)  # duplicate re-scan ignored
                await WarmupService.process_inbound_reply(db, sender, parsed_3)
                await db.commit()
                self.assertTrue(ok)

                lead = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertTrue(lead.replied)

                skip_reason = await EmailSenderService._check_recipient_guardrails(
                    db, self.client_id, project_id, "lead1@acme.com", "follow_up",
                    {}, {}, {"deliverability_guardrails": {"stop_on_reply": True}},
                )
                self.assertIn("replied", skip_reason.lower())

        asyncio.run(_run())
        all_res = self.client.get("/api/v1/email-service/api/emails/all", headers=self.headers)
        self.assertEqual(all_res.status_code, 200)
        self.assertEqual(all_res.json()["emails"][0]["replies"], 3)
        stats_res = self.client.get("/api/v1/email-service/api/emails/stats", headers=self.headers)
        self.assertEqual(stats_res.status_code, 200)
        self.assertEqual(stats_res.json()["stats"]["total_replies"], 1)
        self.assertEqual(stats_res.json()["stats"]["reply_rate"], 100.0)

    def test_generate_email_falls_back_to_local_lead_when_core_unavailable(self):
        async def _run():
            lead_id = uuid.uuid4()
            project_id = uuid.uuid4()
            async with self.SessionLocal() as db:
                db.add(LocalLead(
                    id=lead_id,
                    client_id=self.client_id,
                    project_id=project_id,
                    email="sam@beta.com",
                    name="Sam",
                    company_name="Beta",
                ))
                await db.commit()

            from app.core.ai_provider import bedrock_ai as real_ai
            with patch("app.services.email_service.gtmr_client") as mock_gtmr, \
                 patch.object(type(real_ai), "is_configured", new_callable=PropertyMock, return_value=True), \
                 patch.object(real_ai, "generate_outreach_email", new=AsyncMock(return_value={
                     "subject": "Thought for Beta",
                     "body": "Hi Sam,\n\nQuick idea for Beta.\n\nBest,\nAlex",
                     "confidence_score": 88,
                 })), \
                 patch("app.api.policy.get_effective_policy", new=AsyncMock(return_value={})):
                mock_gtmr.get_record = AsyncMock(return_value=None)
                mock_gtmr.get_soul = AsyncMock(return_value=None)
                mock_gtmr.get_lead_summary = AsyncMock(return_value=None)
                mock_gtmr.get_sender_profile = AsyncMock(return_value={"name": "Alex"})
                mock_gtmr.get_sender_identity = AsyncMock(return_value={"name": "Alex"})
                mock_gtmr.get_sender_name = AsyncMock(return_value="Alex")
                mock_gtmr.get_sender_info = AsyncMock(return_value={})
                mock_gtmr.get_notes = AsyncMock(return_value=[])
                mock_gtmr.get_activity_notes = AsyncMock(return_value=[])
                mock_gtmr.get_pipeline_stage = AsyncMock(return_value="cold")

                async with self.SessionLocal() as db:
                    res = await EmailService.generate_email(
                        db=db,
                        project_id=project_id,
                        client_id=self.client_id,
                        record_id=lead_id,
                        user_id=self.user_id,
                        include_website_content=False,
                        include_activity_notes=False,
                    )
                    self.assertEqual(res["email"].subject, "Thought for Beta")
                    self.assertTrue(res["email"].ai_metadata["spam_passed"])

        asyncio.run(_run())

    def test_post_process_body_preserves_custom_company_signoff(self):
        from app.core.ai_provider import _post_process_body
        body = "Hi there,\n\nThoughtful insight.\n\nBest,\nAnnular Technologies"
        out = _post_process_body(body, lead_first_name="there", sender_first_name="gokul", sender_company="")
        self.assertEqual(out.count("Best,"), 1)
        self.assertNotIn("gokul", out)

    def test_greeting_prefers_person_name_then_company_team_then_there(self):
        from app.api.templates import _build_substitution_context
        from app.core.ai_provider import build_recipient_greeting

        self.assertEqual(
            build_recipient_greeting({"name": "Raji Kumar", "company_name": "Tech"}),
            ("Raji", "Hi Raji,"),
        )
        self.assertEqual(
            build_recipient_greeting({"name": "", "company_name": "Health Call Clinic"}),
            ("there", "Hi Health Call Clinic team,"),
        )
        self.assertEqual(
            build_recipient_greeting({"name": "", "company_name": "RSN Finance Consultancy | Accounting firms in Dubai"}),
            ("there", "Hi RSN Finance Consultancy team,"),
        )
        self.assertEqual(
            build_recipient_greeting({"name": "", "company_name": ""}),
            ("team", "Hi team,"),
        )
        ctx = _build_substitution_context({"name": "", "company_name": "Peniel Technology LLC"})
        self.assertEqual(ctx["greeting"], "Hi Peniel Technology LLC team,")

        # Extract real person from contact_decision_maker while ignoring generic 'Executive Leadership'
        self.assertEqual(
            build_recipient_greeting({
                "name": "",
                "company_name": "Health Call Clinic",
                "contact_decision_maker": "Dr. Minhaz Hussain (Director)",
            }),
            ("Dr. Minhaz", "Hi Dr. Minhaz,"),
        )
        self.assertEqual(
            build_recipient_greeting({
                "name": "",
                "company_name": "Peniel Technology LLC",
                "contact_decision_maker": "Executive Leadership",
            }),
            ("there", "Hi Peniel Technology LLC team,"),
        )

        from app.api.leads import _rows_to_lead_items
        items, bad = _rows_to_lead_items([
            ["email", "company_name", "contact_decision_maker"],
            ["a@clinic.ae", "Health Call Clinic", "Dr. Minhaz Hussain (Director)"],
            ["b@peniel.ae", "Peniel Technology LLC", "Executive Leadership"],
        ])
        self.assertEqual(bad, 0)
        self.assertEqual(items[0].name, "Dr. Minhaz Hussain")
        self.assertEqual(items[1].name, "")

    def test_documents_upload_and_templates_preview_work_locally(self):
        import io
        from app.models.email_template import EmailTemplate

        # 1. Documents upload succeeds when gtmr_client.get_projects returns []
        with patch("app.gtmr_client.gtmr_client.get_projects", new=AsyncMock(return_value=[])), \
             patch("app.api.documents.UPLOAD_ROOT", "./uploads_test_tmp"):
            import shutil
            try:
                up = self.client.post(
                    "/api/v1/email-service/api/documents/upload",
                    headers=self.headers,
                    data={"name": "Deck", "description": "Brochure", "project_ids": str(uuid.uuid4())},
                    files={"file": ("deck.pdf", io.BytesIO(b"%PDF-1.4 test"), "application/pdf")},
                )
                self.assertEqual(up.status_code, 200, up.text)
                self.assertEqual(up.json()["original_filename"], "deck.pdf")
            finally:
                shutil.rmtree("./uploads_test_tmp", ignore_errors=True)

        # 2. Templates /variables and /preview resolve from LocalLead without Core API
        async def _setup_tpl():
            lead_id = uuid.uuid4()
            tpl_id = uuid.uuid4()
            proj_id = uuid.uuid4()
            async with self.SessionLocal() as db:
                db.add(LocalLead(
                    id=lead_id,
                    client_id=self.client_id,
                    project_id=proj_id,
                    email="elena@acme.io",
                    name="Elena Vance",
                    company_name="Acme IO",
                    custom_fields={"industry": "FinTech"},
                ))
                db.add(EmailTemplate(
                    id=tpl_id,
                    client_id=self.client_id,
                    name="Local Tpl",
                    subject="Idea for {{company_name}}",
                    body="Hi {{first_name}}, saw {{company_name}} in {{industry}}.\n\nBest,\n{{sender_name}}",
                    variables=["company_name", "first_name", "industry", "sender_name"],
                    is_active=True,
                ))
                await db.commit()
            return str(proj_id), str(lead_id), str(tpl_id)

        proj_id, lead_id, tpl_id = asyncio.run(_setup_tpl())
        with patch("app.api.templates.gtmr_client.get_service_token", new=AsyncMock(return_value=None)):
            vars_res = self.client.get("/api/v1/email-service/api/templates/variables", headers=self.headers)
            self.assertEqual(vars_res.status_code, 200)
            keys = {v["key"] for v in vars_res.json()["variables"]}
            self.assertIn("company_name", keys)
            self.assertIn("industry", keys)

            pv = self.client.post(
                f"/api/v1/email-service/api/templates/{tpl_id}/preview",
                headers=self.headers,
                json={"project_id": proj_id, "record_id": lead_id},
            )
            self.assertEqual(pv.status_code, 200, pv.text)
            self.assertEqual(pv.json()["rendered_subject"], "Idea for Acme IO")
            self.assertIn("FinTech", pv.json()["rendered_body"])

            # 3. Template create/update persists document_config + body_instruction
            doc_id = str(uuid.uuid4())
            created_tpl = self.client.post(
                "/api/v1/email-service/api/templates/",
                headers=self.headers,
                json={
                    "name": "Deck Outreach",
                    "description": "Includes deck",
                    "email_type": "cold_outreach",
                    "tone": "consultative",
                    "subject": "{[ai: question for {{company_name}}]}",
                    "body": "{{greeting}}\n\n{[ai: pitch for {{company_name}}]}",
                    "body_instruction": "Full detailed explanation",
                    "document_config": {
                        "always_attach": [doc_id],
                        "ai_select_enabled": True,
                        "ai_pool": [doc_id],
                        "ai_max_attachments": 2,
                    },
                },
            )
            self.assertEqual(created_tpl.status_code, 200, created_tpl.text)
            cfg = created_tpl.json()["document_config"]
            self.assertEqual(cfg["body_instruction"], "Full detailed explanation")
            self.assertEqual(cfg["always_attach"], [doc_id])
            self.assertTrue(cfg["ai_select_enabled"])

    def test_sqlite_queue_fallbacks_and_local_tracking_base_url(self):
        from datetime import timedelta
        from app.core.local_redis import LocalMemoryRedis
        from app.services.email_queue_service import EmailQueueService

        async def _run():
            lead_id = uuid.uuid4()
            proj_id = uuid.uuid4()
            sender_id = uuid.uuid4()
            draft_id = uuid.uuid4()
            job_id = uuid.uuid4()
            tid = uuid.uuid4()
            mem_r = LocalMemoryRedis()

            async with self.SessionLocal() as db:
                db.add(LocalLead(
                    id=lead_id, client_id=self.client_id, project_id=proj_id,
                    email="r@example.com", name="R Lead",
                ))
                db.add(LocalLead(
                    id=uuid.uuid4(), client_id=self.client_id, project_id=proj_id,
                    email="new_unemailed@example.com", name="New Lead",
                ))
                db.add(EmailDraft(
                    id=uuid.uuid4(), client_id=self.client_id, project_id=proj_id,
                    record_id=uuid.uuid4(), email_type="cold_outreach",
                    subject="Stale", body="Hi R,\n\nTest\n\nBest,\nA",
                    status="draft", ai_metadata={"confidence_score": 40},
                    created_at=datetime.now(timezone.utc) - timedelta(days=10),
                ))
                db.add(SenderIdentity(
                    id=sender_id, client_id=self.client_id,
                    email="alex@acme.dev", domain="acme.dev",
                    smtp_host="smtp.acme.dev", smtp_username="alex@acme.dev",
                    smtp_password_encrypted="enc", is_active=True, is_verified=True,
                ))
                db.add(EmailDraft(
                    id=draft_id, client_id=self.client_id, project_id=proj_id,
                    record_id=lead_id, email_type="cold_outreach",
                    subject="Check tracking",
                    body="Hi R,\n\nSee [Demo](https://acme.dev/demo).\n\nBest,\nAlex",
                    status="approved", sender_id=sender_id,
                    context_snapshot={"standalone": True},
                ))
                db.add(EmailSendJob(
                    id=job_id, client_id=self.client_id, project_id=proj_id,
                    email_draft_id=draft_id, sender_id=sender_id, record_id=lead_id,
                    recipient_email="r@example.com", tracking_id=tid, status="queued",
                ))
                await db.commit()

                names, emails = await EmailService._resolve_record_contacts(
                    db, [SimpleNamespace(record_id=lead_id, context_snapshot={})], [str(lead_id)], None
                )
                self.assertEqual(names[str(lead_id)], "R Lead")
                self.assertEqual(emails[str(lead_id)], "r@example.com")

            # Test SQLite queue fallbacks
            with patch("app.services.email_queue_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailQueueService, "get_redis", new=AsyncMock(return_value=mem_r)), \
                 patch("app.services.email_queue_service.gtmr_client.get_projects", new=AsyncMock(return_value=[])):
                low_ids = await EmailQueueService.scan_low_confidence_drafts()
                self.assertEqual(len(low_ids), 1)
                rej = await EmailQueueService.auto_reject_stale_drafts(stale_after_days=7)
                self.assertEqual(rej, 1)
                scanned = await EmailQueueService.scan_for_eligible()
                self.assertEqual(scanned, 1)

            # Test standalone process_one routes pixel & click to BASE_URL instead of dev.gtmer.ai
            captured = {}

            def _fake_smtp(sender, recipient_email, subject, html_body, plain_body="", attachments=None, **kwargs):
                captured["html"] = html_body
                return {"success": True, "message_id": "<local-test@acme.dev>", "attachments_count": 0}

            with patch("app.services.email_sender_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailSenderService, "get_redis", new=AsyncMock(return_value=mem_r)), \
                 patch.object(EmailSenderService, "_get_policy", new=AsyncMock(return_value={"tracking": {"open_tracking": True, "click_tracking": True, "unsubscribe_link": True}})), \
                 patch.object(EmailSenderService, "_check_rate_limits", new=AsyncMock(return_value=None)), \
                 patch.object(EmailSenderService, "_send_smtp", side_effect=_fake_smtp):
                await EmailSenderService.process_one()
                self.assertIn(f"http://localhost:8001/api/v1/email-service/t/o/{tid}.png", captured["html"])
                self.assertIn(f"http://localhost:8001/api/v1/email-service/t/c/{tid}/", captured["html"])
                self.assertNotIn("dev.gtmer.ai", captured["html"])

        asyncio.run(_run())

    def test_document_selector_uses_bedrock_ai_when_configured(self):
        from app.services.document_selector import DocumentSelector
        from app.core.ai_provider import ChatResult, bedrock_ai

        doc = SimpleNamespace(
            id=uuid.uuid4(),
            name="Healthcare Case Study",
            original_filename="healthcare.pdf",
            content_type="application/pdf",
            description="Patient workflow ROI",
            tags=["healthcare"],
            use_when="Attach for healthcare enterprise leads",
            file_size=2048,
        )

        async def _run():
            fake_res = ChatResult(
                text='```json\n{"selections": [{"document_index": 0, "confidence": 0.92, "reason": "Matches healthcare enterprise"}]}\n```'
            )
            with patch.object(type(bedrock_ai), "is_configured", new_callable=lambda: property(lambda self: True)), \
                 patch.object(bedrock_ai, "chat_with_usage", new=AsyncMock(return_value=fake_res)) as mock_chat:
                res = await DocumentSelector.select_documents(
                    email_subject="Patient workflow idea",
                    email_body="Hi team, sharing healthcare case study.",
                    recipient_data={"industry": "healthcare"},
                    candidates=[doc],
                    max_attachments=2,
                )
                self.assertEqual(mock_chat.await_count, 1)
                self.assertEqual(len(res["selected"]), 1)
                self.assertEqual(res["selected"][0]["name"], "Healthcare Case Study")
                self.assertAlmostEqual(res["selected"][0]["confidence"], 0.92)

        asyncio.run(_run())

    def test_leads_import_file_xlsx_and_csv(self):
        import io
        import zipfile

        # Build minimal .xlsx with sharedStrings + inlineStr + extra custom column
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<si><t>Email</t></si><si><t>Name</t></si><si><t>Company</t></si><si><t>Country</t></si><si><t>Industry</t></si>'
                '<si><t>priya@xlstest.io</t></si><si><t>Priya</t></si><si><t>Acme XLS</t></si><si><t>IN</t></si><si><t>Fintech</t></si>'
                '</sst>',
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c><c r="E1" t="s"><v>4</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>5</v></c><c r="B2" t="s"><v>6</v></c><c r="C2" t="s"><v>7</v></c><c r="D2" t="s"><v>8</v></c><c r="E2" t="s"><v>9</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>priya@xlstest.io</t></is></c></row>'
                '<row r="4"><c r="A4" t="inlineStr"><is><t>bad-email</t></is></c></row>'
                '</sheetData></worksheet>',
            )

        r_xlsx = self.client.post(
            "/api/v1/email-service/api/leads/import-file",
            headers=self.headers,
            files={"file": ("leads.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(r_xlsx.status_code, 200, r_xlsx.text)
        body = r_xlsx.json()
        self.assertEqual(body["imported"], 1)
        self.assertEqual(body["skipped"], 2)  # duplicate row + invalid row
        self.assertEqual(body["invalid"], 1)

        csv_bytes = b"Email,Name,Company,Country\nraj@csvtest.io,Raj,Beta,USA\n"
        r_csv = self.client.post(
            "/api/v1/email-service/api/leads/import-file",
            headers=self.headers,
            files={"file": ("leads.csv", csv_bytes, "text/csv")},
        )
        self.assertEqual(r_csv.status_code, 200, r_csv.text)
        self.assertEqual(r_csv.json()["imported"], 1)

        csv_biz = (
            b"Verified / Business Email,Company,Country\n"
            b"info@timetraining.ae,Time Training,United Arab Emirates\n"
            b"you@company.com,Placeholder,UAE\n"
            b"N/A,Missing,UAE\n"
        )
        r_biz = self.client.post(
            "/api/v1/email-service/api/leads/import-file",
            headers=self.headers,
            files={"file": ("uae_leads.csv", csv_biz, "text/csv")},
        )
        self.assertEqual(r_biz.status_code, 200, r_biz.text)
        self.assertEqual(r_biz.json()["imported"], 1)
        self.assertEqual(r_biz.json()["invalid"], 2)

        r_list = self.client.get("/api/v1/email-service/api/leads/", headers=self.headers)
        emails = {l["email"]: l for l in r_list.json()["leads"]}
        self.assertIn("priya@xlstest.io", emails)
        self.assertEqual(emails["priya@xlstest.io"]["custom_fields"].get("industry"), "Fintech")
        self.assertIn("raj@csvtest.io", emails)
        self.assertIn("info@timetraining.ae", emails)
        self.assertNotIn("you@company.com", emails)

    def test_sending_window_hhmm_and_uae_timezone(self):
        from datetime import datetime
        import pytz
        from app.services.email_sender_service import EmailSenderService

        self.assertEqual(
            EmailSenderService._resolve_recipient_timezone(
                {"country": "United Arab Emirates"}, fallback_tz="Asia/Kolkata"
            ),
            "Asia/Dubai",
        )
        self.assertEqual(
            EmailSenderService._resolve_recipient_timezone(
                {"country": "Dubai"}, fallback_tz="Asia/Kolkata"
            ),
            "Asia/Dubai",
        )

        policy = {
            "sending_windows": {
                "enabled": True,
                "timezone": "Asia/Dubai",
                "excluded_dates": [],
                "windows": [{"days": ["wed"], "start": "10:30", "end": "16:30"}],
            }
        }
        dubai = pytz.timezone("Asia/Dubai")

        class _FakeDateTime(datetime):
            fake_now = None

            @classmethod
            def now(cls, tz=None):
                return cls.fake_now.astimezone(tz) if tz else cls.fake_now

        with patch("app.services.email_sender_service.datetime", _FakeDateTime):
            _FakeDateTime.fake_now = dubai.localize(datetime(2026, 12, 16, 10, 29))  # Wed 10:29 Dubai
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = dubai.localize(datetime(2026, 12, 16, 10, 30))  # Wed 10:30 Dubai
            self.assertTrue(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = dubai.localize(datetime(2026, 12, 16, 16, 29))  # Wed 16:29 Dubai
            self.assertTrue(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = dubai.localize(datetime(2026, 12, 16, 16, 30))  # Wed 16:30 Dubai
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))

    def test_sending_window_overnight_rollover(self):
        from datetime import datetime
        import pytz
        from app.services.email_sender_service import EmailSenderService

        ny = pytz.timezone("America/New_York")
        policy = {
            "sending_windows": {
                "enabled": True,
                "timezone": "America/New_York",
                "excluded_dates": ["2026-12-25"],
                "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:30", "end": "07:30"}],
            }
        }

        class _FakeDateTime(datetime):
            fake_now = None

            @classmethod
            def now(cls, tz=None):
                return cls.fake_now.astimezone(tz) if tz else cls.fake_now

        with patch("app.services.email_sender_service.datetime", _FakeDateTime):
            # Friday 23:00 EST -> allowed; Saturday 03:00 EST (Friday night tail) -> allowed
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 18, 23, 0))
            self.assertTrue(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 19, 3, 0))
            self.assertTrue(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 19, 7, 30))
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))
            # Saturday 23:00 & Monday 03:00 (Sunday night disabled) -> blocked
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 19, 23, 0))
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 21, 3, 0))
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))
            # Monday 22:30 EST -> allowed
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 21, 22, 30))
            self.assertTrue(EmailSenderService._is_within_sending_window(policy))
            # Tail of excluded Friday (2026-12-25 23:00 -> Sat 2026-12-26 03:00) -> blocked
            _FakeDateTime.fake_now = ny.localize(datetime(2026, 12, 26, 3, 0))
            self.assertFalse(EmailSenderService._is_within_sending_window(policy))

    def test_suppression_notes_and_email_send_error_exposed(self):
        from app.models.email_suppression import EmailSuppression

        async def _seed():
            draft_id = uuid.uuid4()
            rec_id = uuid.uuid4()
            proj_id = uuid.uuid4()
            async with self.SessionLocal() as db:
                db.add(EmailSuppression(
                    client_id=self.client_id,
                    email="gokul@annulartechnologies.com",
                    reason="bounce",
                    source="imap_dsn",
                    notes="smtp; 550 Sender verify failed",
                ))
                db.add(EmailDraft(
                    id=draft_id,
                    client_id=self.client_id,
                    project_id=proj_id,
                    record_id=rec_id,
                    version=1,
                    email_type="cold_outreach",
                    subject="Hello",
                    body="Hi there,\n\nTest\n\nBest,\nTeam",
                    tone="professional",
                    status="bounced",
                ))
                db.add(EmailSendJob(
                    id=uuid.uuid4(),
                    email_draft_id=draft_id,
                    sender_id=uuid.uuid4(),
                    record_id=rec_id,
                    project_id=proj_id,
                    recipient_email="gokul@annulartechnologies.com",
                    status="bounced",
                    error_message="smtp; 550 Sender verify failed",
                    client_id=self.client_id,
                ))
                await db.commit()

        asyncio.run(_seed())
        sup_res = self.client.get("/api/v1/email-service/api/policy/suppressions", headers=self.headers)
        self.assertEqual(sup_res.status_code, 200, sup_res.text)
        sups = sup_res.json()["suppressions"]
        self.assertEqual(len(sups), 1)
        self.assertEqual(sups[0]["source"], "imap_dsn")
        self.assertEqual(sups[0]["notes"], "smtp; 550 Sender verify failed")

        with patch("app.services.email_service.gtmr_client.get_service_token", new=AsyncMock(return_value=None)):
            em_res = self.client.get("/api/v1/email-service/api/emails/all", headers=self.headers)
        self.assertEqual(em_res.status_code, 200, em_res.text)
        emails = em_res.json()["emails"]
        self.assertEqual(len(emails), 1)
        self.assertEqual(emails[0]["send_error"], "smtp; 550 Sender verify failed")

    def test_policy_persists_in_db_across_redis_reset(self):
        from app.core.local_redis import _MEM_SINGLETON

        payload = {
            "auto_approve": {"enabled": False, "mode": "ai_review", "min_confidence_score": 80},
            "sending_windows": {
                "enabled": True,
                "timezone": "Asia/Dubai",
                "excluded_dates": [],
                "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "10:30", "end": "16:30"}],
            },
            "deliverability_guardrails": {"require_dns_verification": True, "use_recipient_timezone": False},
        }
        put_res = self.client.put("/api/v1/email-service/api/policy/", headers=self.headers, json=payload)
        self.assertEqual(put_res.status_code, 200, put_res.text)

        # Simulate backend restart / in-memory Redis clear
        _MEM_SINGLETON._kv.clear()

        get_res = self.client.get("/api/v1/email-service/api/policy/", headers=self.headers)
        self.assertEqual(get_res.status_code, 200, get_res.text)
        data = get_res.json()
        self.assertTrue(data["sending_windows"]["enabled"])
        self.assertEqual(data["sending_windows"]["timezone"], "Asia/Dubai")
        self.assertEqual(data["sending_windows"]["windows"][0]["start"], "10:30")
        self.assertTrue(data["deliverability_guardrails"]["require_dns_verification"])
        self.assertFalse(data["deliverability_guardrails"]["use_recipient_timezone"])

    def test_multi_account_template_and_queue_isolation(self):
        from app.config import settings

        other_client_id = uuid.uuid4()
        other_user = LocalUser(
            id=uuid.uuid4(),
            client_id=other_client_id,
            email="other@local.dev",
            name="Other",
            role="admin",
            password_hash=_hash_password("pass123"),
        )
        other_headers = {"Authorization": f"Bearer {_issue_access_token(other_user)}"}

        # 1. Templates must stay isolated per client_id even when DEBUG=True
        with patch.object(settings, "DEBUG", True):
            r_a = self.client.post(
                "/api/v1/email-service/api/templates/",
                headers=self.headers,
                json={"name": "Account A Template", "subject": "Hi A", "body": "Body A"},
            )
            self.assertEqual(r_a.status_code, 200, r_a.text)
            tpl_a_id = r_a.json()["id"]

            r_b = self.client.post(
                "/api/v1/email-service/api/templates/",
                headers=other_headers,
                json={"name": "Account B Template", "subject": "Hi B", "body": "Body B"},
            )
            self.assertEqual(r_b.status_code, 200, r_b.text)
            tpl_b_id = r_b.json()["id"]

            list_a = self.client.get("/api/v1/email-service/api/templates/", headers=self.headers)
            list_b = self.client.get("/api/v1/email-service/api/templates/", headers=other_headers)
            self.assertEqual([t["id"] for t in list_a.json()["templates"]], [tpl_a_id])
            self.assertEqual([t["id"] for t in list_b.json()["templates"]], [tpl_b_id])

            cross_get = self.client.get(f"/api/v1/email-service/api/templates/{tpl_a_id}", headers=other_headers)
            self.assertEqual(cross_get.status_code, 404)

        # 2. Send queue jobs, sender health, stats, retry, and pause must be isolated by client_id
        proj_a = uuid.uuid4()
        proj_b = uuid.uuid4()
        sender_a = uuid.uuid4()
        sender_b = uuid.uuid4()
        job_a = uuid.uuid4()
        job_b = uuid.uuid4()

        async def _seed_queue():
            async with self.SessionLocal() as db:
                db.add(SenderIdentity(
                    id=sender_a,
                    client_id=self.client_id,
                    email="sender-a@example.com",
                    display_name="Sender A",
                    smtp_host="smtp.example.com",
                    smtp_port=587,
                    smtp_username="sender-a@example.com",
                    smtp_password_encrypted="enc",
                    domain="example.com",
                    is_active=True,
                ))
                db.add(SenderIdentity(
                    id=sender_b,
                    client_id=other_client_id,
                    email="sender-b@example.org",
                    display_name="Sender B",
                    smtp_host="smtp.example.org",
                    smtp_port=587,
                    smtp_username="sender-b@example.org",
                    smtp_password_encrypted="enc",
                    domain="example.org",
                    is_active=True,
                ))
                db.add(EmailSendJob(
                    id=job_a,
                    client_id=self.client_id,
                    email_draft_id=uuid.uuid4(),
                    sender_id=sender_a,
                    record_id=uuid.uuid4(),
                    project_id=proj_a,
                    recipient_email="lead-a@example.com",
                    status="failed",
                    error_message="err A",
                ))
                db.add(EmailSendJob(
                    id=job_b,
                    client_id=other_client_id,
                    email_draft_id=uuid.uuid4(),
                    sender_id=sender_b,
                    record_id=uuid.uuid4(),
                    project_id=proj_b,
                    recipient_email="lead-b@example.org",
                    status="failed",
                    error_message="err B",
                ))
                await db.commit()

        asyncio.run(_seed_queue())

        with patch("app.api.send_queue.AsyncSessionFactory", self.SessionLocal), \
             patch("app.services.email_sender_service.AsyncSessionFactory", self.SessionLocal):
            jobs_a = self.client.get("/api/v1/email-service/api/send-queue/jobs", headers=self.headers)
            self.assertEqual(jobs_a.status_code, 200, jobs_a.text)
            self.assertEqual([j["recipient_email"] for j in jobs_a.json()["jobs"]], ["lead-a@example.com"])

            health_a = self.client.get("/api/v1/email-service/api/send-queue/health", headers=self.headers)
            self.assertEqual(health_a.status_code, 200, health_a.text)
            self.assertEqual([s["email"] for s in health_a.json()["senders"]], ["sender-a@example.com"])

            cb_a = self.client.get("/api/v1/email-service/api/send-queue/senders/health", headers=self.headers)
            self.assertEqual(cb_a.status_code, 200, cb_a.text)
            self.assertEqual([s["email"] for s in cb_a.json()["senders"]], ["sender-a@example.com"])

            stats_a = self.client.get("/api/v1/email-service/api/send-queue/stats", headers=self.headers)
            self.assertEqual(stats_a.status_code, 200, stats_a.text)
            self.assertEqual(stats_a.json()["total_failed"], 1)

            cross_retry = self.client.post(f"/api/v1/email-service/api/send-queue/retry/{job_b}", headers=self.headers)
            self.assertEqual(cross_retry.status_code, 404)

            cross_pause = self.client.post(
                f"/api/v1/email-service/api/send-queue/pause/{other_client_id}",
                headers=self.headers,
            )
            self.assertEqual(cross_pause.status_code, 403)

    def test_per_login_soul_analyze_and_no_gtmr_or_hi_there(self):
        from app.core.ai_provider import _post_process_body, bedrock_ai, build_recipient_greeting

        # 1. Decision maker custom column and company greeting resolution
        self.assertEqual(
            build_recipient_greeting({
                "name": "",
                "company_name": "Health Call Clinic",
                "decision_maker_ceo_md_founder": "Dr. Minhaz Hussain (Director)",
            }),
            ("Dr. Minhaz", "Hi Dr. Minhaz,"),
        )
        dedup_signoff = _post_process_body(
            "Hi Set Hub team,\n\nQuick note about Dubai workflows.",
            lead_first_name="there",
            sender_first_name="Annular Technologies",
            sender_company="Annular Technologies",
            greeting_line="Hi Set Hub team,",
        )
        self.assertEqual(dedup_signoff.count("Annular Technologies"), 1)
        self.assertIn("Best regards,\nAnnular Technologies", dedup_signoff)
        self.assertNotIn("GTMR", dedup_signoff)

        # 2. Per-login Soul separation and URL analyze endpoint
        other_user = LocalUser(
            id=uuid.uuid4(),
            client_id=uuid.uuid4(),
            email="second-login@local.dev",
            name="Second Login",
            role="admin",
            password_hash=_hash_password("pass123"),
        )
        other_headers = {"Authorization": f"Bearer {_issue_access_token(other_user)}"}

        fake_html = """
        <html>
          <head>
            <title>Annular Technologies | Custom Software</title>
            <meta name="description" content="Custom software, cloud engineering, and workflow automation." />
          </head>
          <body>
            <h1>Engineering tailored software for growing teams</h1>
            <a href="/about">About</a>
            <p>We help healthcare and consulting businesses replace manual spreadsheets.</p>
          </body>
        </html>
        """

        class _FakeResp:
            def __init__(self, url, text):
                self.status_code = 200
                self.url = url
                self.text = text
                self.headers = {"content-type": "text/html"}

        class _FakeHttpClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                return _FakeResp(url, fake_html)

        with patch("app.services.soul_service.httpx.AsyncClient", _FakeHttpClient), \
             patch("app.services.soul_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]), \
             patch.object(bedrock_ai, "chat", new=AsyncMock(return_value='{"company_name":"Annular Technologies","tagline":"Tailored software","summary":"We build custom software.","services":"Web & cloud software","value_proposition":"Replace manual workflows","target_audience":"SMEs","tone":"consultative"}')):
            res_analyze = self.client.post(
                "/api/v1/email-service/api/soul/analyze",
                headers=self.headers,
                json={"website_url": "https://annulartek.com", "save": True},
            )
        self.assertEqual(res_analyze.status_code, 200, res_analyze.text)
        body_a = res_analyze.json()
        self.assertTrue(body_a["exists"])
        self.assertEqual(body_a["company_name"], "Annular Technologies")

        # Account B remains completely empty / separate
        res_b = self.client.get("/api/v1/email-service/api/soul/", headers=other_headers)
        self.assertEqual(res_b.status_code, 200, res_b.text)
        self.assertFalse(res_b.json()["exists"])
        self.assertEqual(res_b.json()["company_name"], "")

        # 3. Free-form EmailService.generate_email uses saved LocalSoul, decision-maker/company greeting, and NO GTMR
        proj_id = uuid.uuid4()
        lead_id = uuid.uuid4()

        async def _seed_and_generate():
            async with self.SessionLocal() as db:
                db.add(SenderIdentity(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    email="testemail@annulartek.com",
                    display_name="Annular Technologies",
                    smtp_host="smtp.gmail.com",
                    smtp_port=587,
                    smtp_username="testemail@annulartek.com",
                    smtp_password_encrypted="enc",
                    domain="annulartek.com",
                    is_active=True,
                    is_verified=True,
                ))
                db.add(LocalLead(
                    id=lead_id,
                    client_id=self.client_id,
                    project_id=proj_id,
                    email="ops@sethub.ae",
                    name="",
                    company_name="Set Hub",
                ))
                await db.commit()

                captured_prompts = []

                async def _fake_chat(messages, **kwargs):
                    captured_prompts.append(messages[0]["content"])
                    return SimpleNamespace(text='{"subject":"Dubai operations workflow","body":"Hi there,\\n\\nSet Hub handles fast company setups in Dubai.\\n\\nWould a quick chat make sense?\\n\\nBest,\\nAnnular Technologies","tone_used":"professional","personalization_notes":"Used company","suggested_send_time":"","confidence_score":88}')

                with patch("app.services.email_service.gtmr_client.get_record", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_soul", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_sender_profile", new=AsyncMock(return_value={})), \
                     patch("app.services.email_service.gtmr_client.get_notes", new=AsyncMock(return_value=[])), \
                     patch.object(bedrock_ai, "chat_with_usage", side_effect=_fake_chat):
                    gen = await EmailService.generate_email(
                        db=db,
                        project_id=proj_id,
                        record_id=lead_id,
                        client_id=self.client_id,
                        user_id=self.user_id,
                        token="",
                        email_type="cold_outreach",
                    )

                self.assertIn("Annular Technologies", captured_prompts[0])
                self.assertNotIn("GTMR", captured_prompts[0])
                self.assertTrue(gen["email"].body.startswith("Hi Set Hub team,"))
                self.assertNotIn("GTMR", gen["email"].body)

        asyncio.run(_seed_and_generate())

    def test_lead_website_analyzer_two_branches_and_endpoints(self):
        from app.core.ai_provider import bedrock_ai
        from app.models.email_template import EmailTemplate
        from app.models.local_soul import LocalSoul
        from app.services.lead_website_analyzer import LeadWebsiteAnalyzer

        bad_html = """
        <html><head><title>Old Clinic</title></head>
        <body><h1>Clinic</h1><p>Short page.</p></body></html>
        """
        good_html = """
        <html>
          <head>
            <title>Apex Logistics | UAE Freight Automation</title>
            <meta name="viewport" content="width=device-width, initial-scale=1.0" />
            <meta name="description" content="Enterprise customs clearance and cold-chain fleet logistics across Dubai and Abu Dhabi." />
          </head>
          <body>
            <header><nav><a href="/about">About</a><a href="/contact">Book Consultation</a></nav></header>
            <h1>Automated Cold-Chain Logistics Across the UAE</h1>
            <p>Apex Logistics operates temperature-monitored fleets, customs portals, and real-time warehouse dispatch for pharma and retail distributors across the Emirates.</p>
          </body>
        </html>
        """

        async def _run():
            async with self.SessionLocal() as db:
                db.add(LocalSoul(
                    client_id=self.client_id,
                    company_name="Annular Technologies",
                    website_url="https://annulartek.com",
                    summary="Custom web, mobile, and workflow automation engineering.",
                    services="UI/UX redesign, web performance, custom portals, automation",
                ))
                proj_id = uuid.uuid4()
                db.add(EmailTemplate(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    project_id=proj_id,
                    name="Smart Branch Tpl",
                    subject="{[ai: short subject for {{company_name}}]}",
                    body="{{greeting}}\n\n{[ai: opening based on website audit]}\n\n{[ai: pitch Annular Technologies]}\n\nBest regards,\nAnnular Technologies",
                    is_active=True,
                ))
                bad_lead = LocalLead(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    project_id=proj_id,
                    email="owner@oldclinic.ae",
                    name="",
                    company_name="Old Clinic",
                    custom_fields={"website": "https://oldclinic.ae"},
                )
                good_lead = LocalLead(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    project_id=proj_id,
                    email="ops@apexlogistics.ae",
                    name="Tariq Ali",
                    company_name="Apex Logistics",
                    custom_fields={"website": "https://apexlogistics.ae"},
                )
                db.add(bad_lead)
                db.add(good_lead)
                await db.commit()

                async def _fake_pw(url):
                    if "oldclinic" in url:
                        return {
                            "method": "playwright",
                            "timed_out": False,
                            "status_code": 200,
                            "final_url": "http://oldclinic.ae",
                            "is_https": False,
                            "load_ms": 12311,
                            "ttfbMs": 1450,
                            "totalTransferKb": 4200,
                            "resourceCount": 95,
                            "renderBlockingScripts": 6,
                            "js_errors_count": 2,
                            "mobile_overflow": True,
                            "brokenImages": 2,
                            "totalImages": 152,
                            "h1": "Clinic",
                            "hasViewportMeta": False,
                            "wordCount": 12,
                            "hasForm": False,
                            "hasCta": False,
                            "hasNav": False,
                            "desktopOverflow": True,
                            "html": bad_html,
                        }
                    return {
                        "method": "playwright",
                        "status_code": 200,
                        "final_url": "https://apexlogistics.ae",
                        "is_https": True,
                        "load_ms": 850,
                        "js_errors_count": 0,
                        "mobile_overflow": False,
                        "brokenImages": 0,
                        "h1": "Automated Cold-Chain Logistics Across the UAE",
                        "hasViewportMeta": True,
                        "wordCount": 240,
                        "hasForm": True,
                        "hasCta": True,
                        "hasNav": True,
                        "desktopOverflow": False,
                        "html": good_html,
                    }

                class _FakeResp:
                    def __init__(self, url):
                        self.status_code = 200
                        self.url = url
                        self.text = good_html
                        self.headers = {"content-type": "text/html"}

                class _FakeHttp:
                    def __init__(self, *args, **kwargs):
                        pass
                    async def __aenter__(self):
                        return self
                    async def __aexit__(self, *args):
                        return False
                    async def get(self, url, **kwargs):
                        return _FakeResp(url)

                captured_prompts = []

                async def _fake_chat(messages, **kwargs):
                    txt = messages[0]["content"]
                    captured_prompts.append(txt)
                    if "<<<FILL_1>>>" in txt:
                        return SimpleNamespace(text="<<<FILL_1>>>\nQuick website idea for you\n<<<FILL_2>>>\nNoticed mobile layout and speed delays on your site.\n<<<FILL_3>>>\nAnnular Technologies modernizes web UX and booking flows.")
                    if "oldclinic" in txt:
                        return SimpleNamespace(text='{"quality_status":"needs_improvement","score":35,"issues_found":["Not using HTTPS","Mobile horizontal overflow"],"suggested_improvements":["Add HTTPS and responsive mobile layout"],"business_summary":"Local healthcare clinic in UAE.","identified_needs":["Mobile booking portal"],"outreach_angle":"Highlight mobile UX and SSL fixes."}')
                    return SimpleNamespace(text='{"quality_status":"good","score":88,"issues_found":[],"suggested_improvements":[],"business_summary":"UAE cold-chain logistics and customs portal provider.","identified_needs":["Automated warehouse dispatch portal","Live shipment tracking API"],"outreach_angle":"Pitch custom dispatch and tracking automation for their fleet."}')

                async def _fake_chat_str(messages, **kwargs):
                    return (await _fake_chat(messages, **kwargs)).text

                with patch("app.services.lead_website_analyzer._inspect_with_playwright", side_effect=_fake_pw), \
                     patch("app.services.lead_website_analyzer.httpx.AsyncClient", _FakeHttp), \
                     patch("app.services.soul_service.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]), \
                     patch("app.services.email_service.gtmr_client.get_record", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_soul", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_sender_profile", new=AsyncMock(return_value={})), \
                     patch("app.services.email_service.gtmr_client.get_notes", new=AsyncMock(return_value=[])), \
                     patch.object(bedrock_ai, "chat", side_effect=_fake_chat_str), \
                     patch.object(bedrock_ai, "chat_with_usage", side_effect=_fake_chat):
                    gen_bad = await EmailService.generate_email(
                        db=db, project_id=proj_id, record_id=bad_lead.id,
                        client_id=self.client_id, user_id=self.user_id, token="", email_type="cold_outreach",
                    )
                    gen_good = await EmailService.generate_email(
                        db=db, project_id=proj_id, record_id=good_lead.id,
                        client_id=self.client_id, user_id=self.user_id, token="", email_type="cold_outreach",
                    )

                self.assertEqual(gen_bad["email"].ai_metadata["website_quality"], "needs_improvement")
                self.assertLess(gen_bad["email"].ai_metadata["website_score"], 70)
                self.assertEqual(gen_good["email"].ai_metadata["website_quality"], "good")
                self.assertTrue(any("BRANCH A" in p and "12.3s" in p and "152 images" in p for p in captured_prompts))
                self.assertTrue(any("BRANCH B" in p and "Automated warehouse dispatch portal" in p for p in captured_prompts))
                await db.commit()
                return str(bad_lead.id)

        bad_lead_id = asyncio.run(_run())

        # Cached audit returned through leads list and exposes performance telemetry + fixes
        list_res = self.client.get("/api/v1/email-service/api/leads/", headers=self.headers)
        self.assertEqual(list_res.status_code, 200)
        audits = {ld["id"]: ld["website_audit"] for ld in list_res.json()["leads"]}
        bad_audit = audits[bad_lead_id]
        self.assertEqual(bad_audit["quality_status"], "needs_improvement")
        self.assertLess(bad_audit["performance_score"], 65)
        self.assertEqual(bad_audit["load_ms"], 12311)
        self.assertEqual(bad_audit["total_images"], 152)
        self.assertTrue(any("slow webpage load performance" in x.lower() for x in bad_audit["issues_found"]))
        self.assertTrue(any("webp" in x.lower() or "caching" in x.lower() for x in bad_audit["suggested_improvements"]))

    def test_pure_standalone_isolation_soft_bounce_and_dns_blip_protection(self):
        from app.analytics_client import analytics_client
        from app.core.local_redis import LocalMemoryRedis
        from app.gtmr_client import gtmr_client
        from app.models.email_suppression import EmailSuppression
        from app.services.domain_health_service import DomainHealthService
        from app.services.email_queue_service import EmailQueueService

        async def _run():
            # 1. Standalone external clients make zero HTTP calls
            with patch("httpx.AsyncClient") as http_mock:
                self.assertIsNone(await gtmr_client.get_record("p", "r"))
                self.assertEqual(await gtmr_client.get_projects(), [])
                self.assertIsNone(await analytics_client.prepare_email("<p>x</p>", "tok"))
                self.assertFalse(await analytics_client.register_identity_map("t", "p", "c"))
                http_mock.assert_not_called()

            # 2. Soft 452 bounce does not permanently suppress, while hard 550 does; and queue skips suppressed
            async with self.SessionLocal() as db:
                sender = SenderIdentity(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    email="sender@annulartek.com",
                    display_name="Annular Technologies",
                    smtp_host="smtp.gmail.com",
                    smtp_port=587,
                    smtp_username="sender@annulartek.com",
                    smtp_password_encrypted="enc",
                    domain="annulartek.com",
                    is_active=True,
                    is_verified=True,
                    dns_records={
                        "spf": {"found": True, "value": "v=spf1 ~all"},
                        "dkim": {"found": True, "selector": "google", "value": "v=DKIM1"},
                        "dmarc": {"found": True, "policy": "quarantine", "value": "v=DMARC1; p=quarantine"},
                        "mx": {"found": True, "servers": ["smtp.google.com"]},
                    },
                    stats={"breach_reset_at": datetime.now(timezone.utc).isoformat()},
                )
                db.add(sender)

                proj = uuid.uuid4()
                d_soft = EmailDraft(id=uuid.uuid4(), client_id=self.client_id, project_id=proj, record_id=uuid.uuid4(), email_type="cold_outreach", subject="Soft", body="Hi", status="sent")
                j_soft = EmailSendJob(id=uuid.uuid4(), client_id=self.client_id, project_id=proj, email_draft_id=d_soft.id, sender_id=sender.id, record_id=d_soft.record_id, recipient_email="quota@example.com", status="sent")
                db.add(d_soft); db.add(j_soft)
                await db.commit()

                await WarmupService.process_bounce_dsn(db, sender, {
                    "bounced_email": "quota@example.com",
                    "diagnostic_code": "smtp; 452-4.2.2 The recipient's inbox is out of storage space OverQuotaTemp",
                })
                await db.commit()

                soft_sup = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "quota@example.com")
                )).scalar_one_or_none()
                self.assertIsNone(soft_sup)

                # Hard bounce suppresses and standalone scanner skips suppressed leads
                await WarmupService.process_bounce_dsn(db, sender, {
                    "bounced_email": "bad@example.com",
                    "diagnostic_code": "smtp; 550-No Such User Here",
                })
                db.add(LocalLead(id=uuid.uuid4(), client_id=self.client_id, project_id=proj, email="bad@example.com", company_name="BadCo"))
                db.add(LocalLead(id=uuid.uuid4(), client_id=self.client_id, project_id=proj, email="good@example.com", company_name="GoodCo"))
                await db.commit()

                # DNS blip (all-fail on previously verified sender) preserves verified state & high score
                all_fail_dns = {
                    "domain": "annulartek.com",
                    "records": {"spf": {"found": False}, "dkim": {"found": False}, "dmarc": {"found": False}, "mx": {"found": False, "servers": []}},
                    "spf_status": "fail", "dkim_status": "missing", "dmarc_status": "fail", "mx_found": False,
                }
                clean_dnsbl = {"blacklist_status": "clean", "listed_on": [], "checked_zones": [], "smtp_ip": "1.2.3.4"}
                with patch.object(DomainHealthService, "check_dns_records", AsyncMock(return_value=all_fail_dns)), \
                     patch.object(DomainHealthService, "check_dnsbl_blacklists", AsyncMock(return_value=clean_dnsbl)):
                    res_health = await DomainHealthService.check_sender_domain(db, sender, save_snapshot=False)
                self.assertEqual(res_health["health_score"], 100.0)

            mem_r = LocalMemoryRedis()
            with patch("app.services.email_queue_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailQueueService, "get_redis", new=AsyncMock(return_value=mem_r)):
                enq = await EmailQueueService.scan_for_eligible(client_id=str(self.client_id))
                self.assertEqual(enq, 1)  # bad@example.com skipped, only good@example.com enqueued
                await EmailQueueService.complete("rec-a", True, "done", client_id=str(self.client_id))
                await EmailQueueService.complete("rec-b", True, "other", client_id=str(uuid.uuid4()))

                stats_mine = await EmailQueueService.get_stats(client_id=str(self.client_id))
                self.assertEqual(stats_mine["total_completed"], 1)
                logs_mine = await EmailQueueService.get_log(client_id=str(self.client_id))
                self.assertEqual([l["record_id"] for l in logs_mine], ["rec-a"])

        asyncio.run(_run())

    def test_soul_catalog_extraction_and_70_20_10_page_matching(self):
        from app.core.ai_provider import _format_website_audit_section
        from app.models.local_soul import LocalSoul
        from app.services.lead_website_analyzer import (
            LeadWebsiteAnalyzer,
            _match_catalog_to_pages,
            _split_design_and_speed_issues,
        )
        from app.services.soul_service import SoulService

        # 1. Saving catalog_items via PUT /api/soul/ preserves them and exposes them to AI prompt dict
        save_res = self.client.put(
            "/api/v1/email-service/api/soul/",
            headers=self.headers,
            json={
                "company_name": "Annular Technologies",
                "website_url": "https://annulartechnologies.com/",
                "services": "Product Engineering, AI QA Automation, Animal Welfare Platforms",
                "catalog_items": [
                    {
                        "name": "Prani",
                        "category": "case_study",
                        "url": "https://annulartechnologies.com/prani/",
                        "short_description": "Animal welfare and pet care platform engineered by Annular Technologies.",
                        "best_for": "animal, pet care, veterinary, wildlife, shelter",
                    },
                    {
                        "name": "Autonest",
                        "category": "product",
                        "url": "https://annulartechnologies.com/autonest/",
                        "short_description": "AI QA automation tool reducing software regression cycles.",
                        "best_for": "qa testing, automation, software testing, saas",
                    },
                ],
            },
        )
        self.assertEqual(save_res.status_code, 200)
        body = save_res.json()
        self.assertEqual(len(body["catalog_items"]), 2)

        async def _check_prompt_and_cache():
            async with self.SessionLocal() as db:
                row = await SoulService.get_soul_row(db, self.client_id)
                prompt_soul = SoulService.to_prompt_dict(row)
                self.assertEqual(len(prompt_soul["catalog_items"]), 2)

                # 2. Match crawled lead pages (e.g. animal care & AI QA pages) to Prani & Autonest
                lead_pages = [
                    {
                        "url": "https://petcare.example.com/",
                        "title": "PetCare Home",
                        "headings": ["Healthy Nutrition"],
                        "text": "Welcome to PetCare",
                    },
                    {
                        "url": "https://petcare.example.com/animal-veterinary-services",
                        "title": "Animal Veterinary Care & Shelter Support",
                        "headings": ["Animal Welfare", "Veterinary Clinics"],
                        "text": "We build digital portals for animal welfare and pet veterinary adoption.",
                    },
                ]
                matches = _match_catalog_to_pages(lead_pages, prompt_soul)
                self.assertTrue(any(m["our_offering"] == "Prani" for m in matches))

                # 3. Design vs speed separation + 70/20/10 prompt section formatting
                design_issues, speed_note = _split_design_and_speed_issues(
                    [
                        "Mobile layout overflows horizontally on 390px phone screens",
                        "Slow initial page load time (4.6s) hurting user experience and SEO",
                    ],
                    load_ms=4600,
                )
                self.assertEqual(design_issues, ["Mobile layout overflows horizontally on 390px phone screens"])
                self.assertIn("4.6s", speed_note)

                audit_section = _format_website_audit_section(
                    {
                        "quality_status": "needs_improvement",
                        "score": 58,
                        "performance_score": 60,
                        "load_ms": 4600,
                        "url": "https://petcare.example.com/",
                        "page_matches": matches,
                        "design_issues": design_issues,
                        "speed_summary": speed_note,
                        "issues_found": [*design_issues, "Slow initial page load time (4.6s)"],
                    },
                    "Annular Technologies",
                )
                self.assertIn("70%", audit_section)
                self.assertIn("20%", audit_section)
                self.assertIn("10%", audit_section)
                self.assertIn("Prani", audit_section)

                # 4. Old v1 cached audits without crawler_version>=2 automatically trigger refresh
                stale_lead = LocalLead(
                    id=uuid.uuid4(),
                    client_id=self.client_id,
                    email="team@petcare.example.com",
                    company_name="PetCare Co",
                    custom_fields={
                        "website": "https://petcare.example.com/",
                        "_website_audit": {
                            "url": "https://petcare.example.com/",
                            "quality_status": "needs_improvement",
                            "analyzed_at": datetime.now(timezone.utc).isoformat(),
                        },
                    },
                )
                db.add(stale_lead)
                await db.commit()
                with patch.object(
                    LeadWebsiteAnalyzer,
                    "analyze_website",
                    new=AsyncMock(return_value=({"crawler_version": 2, "url": "https://petcare.example.com/", "quality_status": "good", "score": 82}, "refreshed")),
                ) as mock_analyze:
                    audit, txt = await LeadWebsiteAnalyzer.ensure_lead_audit(db, stale_lead, soul=prompt_soul)
                    self.assertEqual(mock_analyze.await_count, 1)
                    self.assertEqual(audit["crawler_version"], 2)
                    self.assertEqual(txt, "refreshed")

        asyncio.run(_check_prompt_and_cache())

    def test_standalone_auto_followups_threading_and_no_thanks_optout(self):
        from app.core.local_redis import LocalMemoryRedis
        from app.models.email_suppression import EmailSuppression
        from app.models.email_tracking_event import EmailTrackingEvent
        from app.services.email_queue_service import EmailQueueService

        mem_r = LocalMemoryRedis()
        proj_id = uuid.uuid4()
        sender_id = uuid.uuid4()
        lead_due_id = uuid.uuid4()
        lead_wait_id = uuid.uuid4()
        lead_optout_id = uuid.uuid4()

        # 1. Verify "No Thanks" opt-out parser ignores quoted footer text on a positive reply
        pos_raw = (
            b"Yes, let's schedule a call tomorrow.\r\n\r\n"
            b"On Sun, Dec 20, 2026 Selva wrote:\r\n"
            b"> If this isn't relevant right now, just reply \"No Thanks\".\r\n"
        )
        pos_top = WarmupService._extract_reply_top_text(pos_raw)
        self.assertIn("schedule a call", pos_top.lower())
        self.assertFalse(WarmupService._is_opt_out_reply_text(pos_top))

        opt_raw = (
            b"No Thanks, we handle this in-house.\r\n\r\n"
            b"On Sun, Dec 20, 2026 Selva wrote:\r\n"
            b"> Hi team,\r\n"
        )
        opt_top = WarmupService._extract_reply_top_text(opt_raw)
        self.assertTrue(WarmupService._is_opt_out_reply_text(opt_top))
        self.assertFalse(WarmupService._is_hard_opt_out_reply_text(opt_top))
        self.assertTrue(WarmupService._is_hard_opt_out_reply_text("Unsubscribe, stop emailing me"))

        # Verify real Gmail CRLF multipart + wrapped 2-line "On ... wrote:" + negative comments ("Not interested", "No interested", "already using")
        gmail_neg_raw = (
            b"--0000000000000dbaa40663226bb4\r\n"
            b'Content-Type: text/plain; charset="UTF-8"\r\n'
            b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
            b"No interested\r\n\r\n"
            b"On Sun, 20 Dec, 2026, 12:13 pm Selva | Annular Technologies, <\r\n"
            b"testemail@annulartek.com> wrote:\r\n\r\n"
            b"> Hi rajan,\r\n"
        )
        gmail_top = WarmupService._extract_reply_top_text(gmail_neg_raw)
        self.assertEqual(gmail_top, "No interested")
        self.assertTrue(WarmupService._is_opt_out_reply_text(gmail_top))
        for neg_phrase in ("Not interested", "We are already using another vendor", "Wrong person, stop emailing", "No budget right now"):
            self.assertTrue(WarmupService._is_opt_out_reply_text(neg_phrase), msg=f"Should detect negative: {neg_phrase}")

        async def _run():
            now = datetime.now(timezone.utc)
            async with self.SessionLocal() as db:
                sender = SenderIdentity(
                    id=sender_id, client_id=self.client_id,
                    email="selva@annulartek.com", domain="annulartek.com",
                    display_name="Selva | Annular Technologies",
                    smtp_host="smtp.annulartek.com", smtp_username="selva@annulartek.com",
                    smtp_password_encrypted="enc", is_verified=True, is_active=True,
                )
                db.add(sender)
                db.add(LocalLead(id=lead_due_id, client_id=self.client_id, project_id=proj_id, email="due@acme.com", name="Due Lead"))
                db.add(LocalLead(id=lead_wait_id, client_id=self.client_id, project_id=proj_id, email="wait@acme.com", name="Wait Lead"))
                db.add(LocalLead(id=lead_optout_id, client_id=self.client_id, project_id=proj_id, email="nothanks@acme.com", name="No Thanks Lead"))

                # Sent 3.5 days ago with no reply → due for automatic follow_up
                d_due = uuid.uuid4()
                db.add(EmailDraft(
                    id=d_due, client_id=self.client_id, project_id=proj_id, record_id=lead_due_id,
                    version=1, email_type="cold_outreach", subject="Modern AI platform for Acme",
                    body="Hi Due,\n\nEmail 1 body.", status="sent",
                    sent_at=(now - timedelta(days=3, hours=12)).replace(tzinfo=None),
                    sender_id=sender_id,
                ))
                db.add(EmailSendJob(
                    client_id=self.client_id, email_draft_id=d_due, sender_id=sender_id,
                    record_id=lead_due_id, project_id=proj_id, recipient_email="due@acme.com",
                    status="sent", sent_at=now - timedelta(days=3, hours=12),
                    smtp_response={"success": True, "message_id": "<orig-due@annulartek.com>"},
                ))

                # Sent 1 day ago (unopened) → NOT due yet
                d_wait = uuid.uuid4()
                db.add(EmailDraft(
                    id=d_wait, client_id=self.client_id, project_id=proj_id, record_id=lead_wait_id,
                    version=1, email_type="cold_outreach", subject="Wait subject",
                    body="Hi Wait,\n\nEmail 1.", status="sent",
                    sent_at=(now - timedelta(days=1)).replace(tzinfo=None),
                    sender_id=sender_id,
                ))

                # Opt-out lead sent earlier → replies "No Thanks"
                d_opt = uuid.uuid4()
                db.add(EmailDraft(
                    id=d_opt, client_id=self.client_id, project_id=proj_id, record_id=lead_optout_id,
                    version=1, email_type="cold_outreach", subject="Optout test",
                    body="Hi,\n\nBody.", status="sent",
                    sent_at=(now - timedelta(days=4)).replace(tzinfo=None),
                    sender_id=sender_id,
                ))
                db.add(EmailSendJob(
                    client_id=self.client_id, email_draft_id=d_opt, sender_id=sender_id,
                    record_id=lead_optout_id, project_id=proj_id, recipient_email="nothanks@acme.com",
                    status="sent", sent_at=now - timedelta(days=4),
                    smtp_response={"success": True, "message_id": "<orig-opt@annulartek.com>"},
                ))
                await db.commit()

                # Process hard opt-out inbound reply → suppresses immediately + emits unsubscribe
                await WarmupService.process_inbound_reply(db, sender, {
                    "from_email": "nothanks@acme.com",
                    "subject": "Re: Optout test",
                    "message_id": "<opt-reply-1@acme.com>",
                    "ref_ids": ["<orig-opt@annulartek.com>"],
                    "is_opt_out": True,
                    "reply_snippet": "Unsubscribe, stop emailing me",
                })
                await db.commit()

                sup = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "nothanks@acme.com")
                )).scalar_one_or_none()
                self.assertIsNotNone(sup)
                self.assertEqual(sup.reason, "unsubscribe")

                opt_ev = (await db.execute(
                    select(EmailTrackingEvent).where(EmailTrackingEvent.record_id == lead_optout_id)
                )).scalar_one()
                self.assertEqual(opt_ev.event_type, "unsubscribe")

            # Standalone scanner enqueues ONLY lead_due_id with follow_up
            with patch("app.services.email_queue_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailQueueService, "get_redis", new=AsyncMock(return_value=mem_r)):
                enq = await EmailQueueService.scan_for_eligible(client_id=str(self.client_id))
                self.assertEqual(enq, 1)
                q_item = await EmailQueueService.dequeue()
                self.assertEqual(q_item["record_id"], str(lead_due_id))
                self.assertEqual(q_item["email_type"], "follow_up")

            # Follow-up send attaches In-Reply-To, References, and Re: original subject
            captured = {}

            def _fake_smtp(sender, recipient_email, subject, html_body, plain_body="", attachments=None, **kwargs):
                captured["subject"] = subject
                captured["in_reply_to"] = kwargs.get("in_reply_to")
                captured["references"] = kwargs.get("references")
                return {"success": True, "message_id": "<fu-due@annulartek.com>", "attachments_count": 0}

            async with self.SessionLocal() as db:
                fu_draft_id = uuid.uuid4()
                db.add(EmailDraft(
                    id=fu_draft_id, client_id=self.client_id, project_id=proj_id, record_id=lead_due_id,
                    version=2, email_type="follow_up", subject="Quick check-in",
                    body="Hi Due,\n\nFollowing up on my note.\n\nBest regards,\nSelva", status="approved",
                    sender_id=sender_id, context_snapshot={"standalone": True},
                ))
                db.add(EmailSendJob(
                    client_id=self.client_id, email_draft_id=fu_draft_id, sender_id=sender_id,
                    record_id=lead_due_id, project_id=proj_id, recipient_email="due@acme.com",
                    status="queued",
                ))
                await db.commit()

            with patch("app.services.email_sender_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailSenderService, "get_redis", new=AsyncMock(return_value=mem_r)), \
                 patch.object(EmailSenderService, "_get_policy", new=AsyncMock(return_value={"tracking": {"open_tracking": False, "click_tracking": False}})), \
                 patch.object(EmailSenderService, "_check_rate_limits", new=AsyncMock(return_value=None)), \
                 patch.object(EmailSenderService, "_send_smtp", side_effect=_fake_smtp):
                await EmailSenderService.process_one()
                self.assertEqual(captured["subject"], "Re: Modern AI platform for Acme")
                self.assertEqual(captured["in_reply_to"], "<orig-due@annulartek.com>")
                self.assertEqual(captured["references"], "<orig-due@annulartek.com>")

        asyncio.run(_run())

    def test_soft_negative_closure_stop_and_reengage(self):
        """Soft negative -> 1 closing follow-up -> stop -> ignore open -> re-engage on click or positive reply."""
        from unittest.mock import patch, AsyncMock
        from app.api.tracking import record_tracking_event
        from app.core.local_redis import create_redis_client
        from app.models.email_draft import EmailDraft
        from app.models.email_send_job import EmailSendJob
        from app.models.email_suppression import EmailSuppression
        from app.models.local_lead import LocalLead
        from app.models.sender_identity import SenderIdentity
        from app.services.email_queue_service import EmailQueueService
        from app.services.email_sender_service import EmailSenderService
        from app.services.email_service import EmailService
        from app.services.warmup_service import WarmupService

        async def _run():
            mem_r = create_redis_client("memory://test-neg-reengage")
            await mem_r.delete("gtmr:email_queue", "gtmr:email_processing")
            now = datetime.now(timezone.utc)
            proj_id = uuid.uuid4()
            sender_id = uuid.uuid4()
            lead_id = uuid.uuid4()
            d1_id = uuid.uuid4()
            j1_id = uuid.uuid4()
            tid_1 = uuid.uuid4()

            async with self.SessionLocal() as db:
                sender = SenderIdentity(
                    id=sender_id, client_id=self.client_id,
                    email="rex@annulartek.com", domain="annulartek.com",
                    display_name="Rex | Annular Technologies",
                    smtp_host="smtp.annulartek.com", smtp_username="rex@annulartek.com",
                    smtp_password_encrypted="enc", is_verified=True, is_active=True,
                )
                db.add(sender)
                db.add(LocalLead(
                    id=lead_id, client_id=self.client_id, project_id=proj_id,
                    email="softneg@acme.com", name="Alex", company_name="Acme",
                ))
                db.add(EmailDraft(
                    id=d1_id, client_id=self.client_id, project_id=proj_id, record_id=lead_id,
                    version=1, email_type="cold_outreach", subject="Product pitch",
                    body="Hi Alex,\n\nInitial outreach.", status="sent",
                    sent_at=(now - timedelta(days=1)).replace(tzinfo=None), sender_id=sender_id,
                ))
                db.add(EmailSendJob(
                    id=j1_id, client_id=self.client_id, email_draft_id=d1_id, sender_id=sender_id,
                    record_id=lead_id, project_id=proj_id, recipient_email="softneg@acme.com",
                    status="sent", sent_at=now - timedelta(days=1), tracking_id=tid_1,
                    smtp_response={"success": True, "message_id": "<soft-1@annulartek.com>"},
                ))
                await db.commit()

                # 1. Soft negative reply -> closure_pending, NOT suppressed yet
                with patch("app.services.email_queue_service.EmailQueueService.get_redis", new=AsyncMock(return_value=mem_r)):
                    await WarmupService.process_inbound_reply(db, sender, {
                        "from_email": "softneg@acme.com",
                        "subject": "Re: Product pitch",
                        "message_id": "<soft-reply-1@acme.com>",
                        "ref_ids": ["<soft-1@annulartek.com>"],
                        "is_opt_out": True,
                        "is_hard_opt_out": False,
                        "reply_snippet": "Not interested right now",
                    })
                    await db.commit()

                ld = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertTrue(ld.replied)
                self.assertEqual((ld.custom_fields or {}).get("_neg_followup_state", {}).get("stage"), "closure_pending")
                sup_now = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "softneg@acme.com")
                )).scalar_one_or_none()
                self.assertIsNone(sup_now)

                # Engagement prompt picks negative_closure
                sig, _, hint = await EmailService._build_followup_engagement_context(
                    db=db, record_id=lead_id, client_id=self.client_id,
                    lead_data={"company_name": "Acme"},
                    neg_state=ld.custom_fields.get("_neg_followup_state"),
                )
                self.assertEqual(sig, "negative_closure")
                self.assertIn("SOFT NEGATIVE REPLY CLOSURE", hint)

                # Guardrails allow negative_closure even though replied=True
                skip = await EmailSenderService._check_recipient_guardrails(
                    db=db, client_id=self.client_id, project_id=proj_id,
                    recipient_email="softneg@acme.com", email_type="follow_up",
                    lead_data={"replied": True}, record={}, policy={"deliverability_guardrails": {"stop_on_reply": True}},
                    engagement_signal="negative_closure",
                )
                self.assertIsNone(skip)

                # 2. Send the 1 closure follow-up -> auto-stops & suppresses
                d2_id = uuid.uuid4()
                db.add(EmailDraft(
                    id=d2_id, client_id=self.client_id, project_id=proj_id, record_id=lead_id,
                    version=2, email_type="follow_up", subject="Thanks for letting me know",
                    body="Hi Alex,\n\nThanks for letting me know, won't follow up again.", status="approved",
                    sender_id=sender_id,
                    ai_metadata={"engagement_signal": "negative_closure"},
                    context_snapshot={"standalone": True, "engagement_signal": "negative_closure"},
                ))
                db.add(EmailSendJob(
                    client_id=self.client_id, email_draft_id=d2_id, sender_id=sender_id,
                    record_id=lead_id, project_id=proj_id, recipient_email="softneg@acme.com",
                    status="queued",
                ))
                await db.commit()

            def _ok_smtp(*args, **kwargs):
                return {"success": True, "message_id": "<closure-2@annulartek.com>", "attachments_count": 0}

            with patch("app.services.email_sender_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailSenderService, "get_redis", new=AsyncMock(return_value=mem_r)), \
                 patch.object(EmailSenderService, "_get_policy", new=AsyncMock(return_value={"tracking": {"open_tracking": False, "click_tracking": False}})), \
                 patch.object(EmailSenderService, "_check_rate_limits", new=AsyncMock(return_value=None)), \
                 patch.object(EmailSenderService, "_send_smtp", side_effect=_ok_smtp):
                await EmailSenderService.process_one()

            async with self.SessionLocal() as db:
                ld = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertEqual(ld.custom_fields["_neg_followup_state"]["stage"], "stopped")
                sup_after = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "softneg@acme.com")
                )).scalar_one_or_none()
                self.assertIsNotNone(sup_after)
                self.assertEqual(sup_after.source, "negative_closure_sent")

            # 3. Pixel OPEN does NOT re-trigger stopped lead
            async with self.SessionLocal() as db:
                with patch("app.services.email_queue_service.EmailQueueService.get_redis", new=AsyncMock(return_value=mem_r)):
                    await record_tracking_event(db=db, tracking_id=str(tid_1), event_type="open")
                ld = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertEqual(ld.custom_fields["_neg_followup_state"]["stage"], "stopped")

            with patch("app.services.email_queue_service.AsyncSessionFactory", self.SessionLocal), \
                 patch.object(EmailQueueService, "get_redis", new=AsyncMock(return_value=mem_r)):
                self.assertEqual(await EmailQueueService.scan_for_eligible(client_id=str(self.client_id)), 0)

            # 4. Link CLICK unlocks suppression and marks reengaged_pending
            await mem_r.delete("gtmr:email_queue", "gtmr:email_processing")
            async with self.SessionLocal() as db:
                with patch("app.services.email_queue_service.EmailQueueService.get_redis", new=AsyncMock(return_value=mem_r)):
                    await record_tracking_event(
                        db=db, tracking_id=str(tid_1), event_type="click",
                        link_url="https://annulartechnologies.com/quantem/",
                    )
                sup_clicked = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "softneg@acme.com")
                )).scalar_one_or_none()
                self.assertIsNone(sup_clicked)
                ld = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                nst = ld.custom_fields["_neg_followup_state"]
                self.assertEqual(nst["stage"], "reengaged_pending")
                self.assertEqual(nst["trigger"], "click")

                sig_click, urls_click, _ = await EmailService._build_followup_engagement_context(
                    db=db, record_id=lead_id, client_id=self.client_id,
                    lead_data={"company_name": "Acme"}, neg_state=nst,
                )
                self.assertEqual(sig_click, "reengaged_click")
                self.assertEqual(urls_click, ["https://annulartechnologies.com/quantem/"])

                # 5. Later positive reply also re-engages even from stopped state
                ld.custom_fields = {"_neg_followup_state": {"stage": "stopped"}}
                db.add(EmailSuppression(
                    client_id=self.client_id, email="softneg@acme.com",
                    reason="unsubscribe", source="negative_closure_sent",
                ))
                await db.commit()

                with patch("app.services.email_queue_service.EmailQueueService.get_redis", new=AsyncMock(return_value=mem_r)):
                    await WarmupService.process_inbound_reply(db, sender, {
                        "from_email": "softneg@acme.com",
                        "subject": "Re: Product pitch",
                        "message_id": "<pos-reply-2@acme.com>",
                        "ref_ids": ["<soft-1@annulartek.com>"],
                        "is_opt_out": False,
                        "reply_snippet": "Actually let's schedule a call this week",
                    })
                    await db.commit()

                sup_pos = (await db.execute(
                    select(EmailSuppression).where(EmailSuppression.email == "softneg@acme.com")
                )).scalar_one_or_none()
                self.assertIsNone(sup_pos)
                ld = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertEqual(ld.custom_fields["_neg_followup_state"]["stage"], "reengaged_pending")
                self.assertEqual(ld.custom_fields["_neg_followup_state"]["trigger"], "reply")

        asyncio.run(_run())

    def test_policy_followup_automation_and_replied_format(self):
        """Policy exposes follow_up_automation settings, enforces timings/toggles, and strips No Thanks from replied follow-ups."""
        from app.api.policy import _get_redis
        from app.core.ai_provider import bedrock_ai
        from app.core.local_redis import create_redis_client
        from app.models.email_draft import EmailDraft
        from app.models.email_template import EmailTemplate
        from app.models.local_soul import LocalSoul
        from app.services.email_queue_service import EmailQueueService

        mem_r = create_redis_client("memory://test-policy-followup")
        with patch("app.api.policy._get_redis", new=AsyncMock(return_value=mem_r)):
            get_res = self.client.get("/api/v1/email-service/api/policy/", headers=self.headers)
            self.assertEqual(get_res.status_code, 200)
            pol = get_res.json()
            self.assertIn("follow_up_automation", pol)
            self.assertEqual(pol["follow_up_automation"]["after_no_open_days"], 3)
            self.assertTrue(pol["follow_up_automation"]["negative_closure_enabled"])

            # Tighten after_no_open_days to 1 and verify _evaluate_standalone_followup honors it
            pol["follow_up_automation"]["after_no_open_days"] = 1
            pol["follow_up_automation"]["negative_closure_enabled"] = False
            put_res = self.client.put("/api/v1/email-service/api/policy/", headers=self.headers, json=pol)
            self.assertEqual(put_res.status_code, 200)

        async def _run():
            now = datetime.now(timezone.utc)
            proj_id = uuid.uuid4()
            sender_id = uuid.uuid4()
            lead_timed_id = uuid.uuid4()
            lead_neg_id = uuid.uuid4()

            async with self.SessionLocal() as db:
                db.add(LocalSoul(
                    client_id=self.client_id,
                    website_url="https://annulartechnologies.com",
                    company_name="Annular Technologies",
                    tone="consultative",
                    summary="Custom AI & Android MDM.",
                    extracted_data={"catalog_items": [{"name": "Quantem", "url": "https://annulartechnologies.com/quantem/", "type": "product", "description": "Android MDM"}]},
                ))
                db.add(EmailTemplate(
                    client_id=self.client_id,
                    name="Rex Follow-Up — Tailored Solutions & 15m Overview",
                    email_type="follow_up",
                    subject="{[ai: follow-up subj for {{company_name}}]}",
                    body="{{greeting}}\n\n{[ai: write opening]}\n\nIf this isn't relevant to you, just a \"No Thanks\" would be appreciated.\n\nBest regards,\nRex",
                    is_active=True,
                ))
                db.add(SenderIdentity(
                    id=sender_id, client_id=self.client_id,
                    email="rex@annulartek.com", domain="annulartek.com",
                    display_name="Rex | Annular Technologies",
                    smtp_host="smtp.annulartek.com", smtp_username="rex@annulartek.com",
                    smtp_password_encrypted="enc", is_verified=True, is_active=True,
                ))
                lead_timed = LocalLead(
                    id=lead_timed_id, client_id=self.client_id, project_id=proj_id,
                    email="timed@acme.com", name="Sam", company_name="Acme",
                    custom_fields={"_website_audit": {"url": "https://acme.com", "crawler_version": 2, "analyzed_at": now.isoformat(), "quality_status": "good"}},
                )
                db.add(lead_timed)
                d1_id = uuid.uuid4()
                db.add(EmailDraft(
                    id=d1_id, client_id=self.client_id, project_id=proj_id, record_id=lead_timed_id,
                    version=1, email_type="cold_outreach", subject="Initial pitch",
                    body="Hi Sam,\n\nInitial pitch.", status="sent",
                    sent_at=(now - timedelta(days=1, hours=6)).replace(tzinfo=None), sender_id=sender_id,
                ))
                lead_neg = LocalLead(
                    id=lead_neg_id, client_id=self.client_id, project_id=proj_id,
                    email="replyfmt@acme.com", name="Priya", company_name="Acme", replied=True,
                    custom_fields={
                        "_neg_followup_state": {"stage": "closure_pending", "snippet": "Not interested right now"},
                        "_website_audit": {"url": "https://acme.com", "crawler_version": 2, "analyzed_at": now.isoformat(), "quality_status": "good"},
                    },
                )
                db.add(lead_neg)
                db.add(EmailDraft(
                    id=uuid.uuid4(), client_id=self.client_id, project_id=proj_id, record_id=lead_neg_id,
                    version=1, email_type="cold_outreach", subject="Initial pitch",
                    body="Hi Priya,\n\nInitial pitch.", status="sent",
                    sent_at=(now - timedelta(days=1)).replace(tzinfo=None), sender_id=sender_id,
                ))
                await db.commit()

                with patch("app.api.policy._get_redis", new=AsyncMock(return_value=mem_r)):
                    # 1.5 days old is due because policy overrode after_no_open_days to 1
                    dec_timed = await EmailQueueService._evaluate_standalone_followup(db, lead_timed)
                    self.assertIsNotNone(dec_timed)
                    self.assertEqual(dec_timed[0], "follow_up")
                    # closure_pending is blocked when policy negative_closure_enabled=False
                    self.assertIsNone(await EmailQueueService._evaluate_standalone_followup(db, lead_neg))

                # Generate closure draft directly and verify Rex Follow-Up template's "No Thanks" is stripped
                async def _fake_fill(messages, **kwargs):
                    p = messages[0]["content"]
                    self.assertNotIn('just a "No Thanks"', p)
                    return SimpleNamespace(text=(
                        "<<<FILL_1>>>\nThanks for letting me know\n"
                        "<<<FILL_2>>>\nThanks for letting me know, I completely understand and will not follow up again.\n"
                        "<<<FILL_3>>>\nIn case priorities change, here is our Quantem overview: https://annulartechnologies.com/quantem/ . Wishing you all the best."
                    ))

                with patch("app.services.email_service.gtmr_client.get_record", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_soul", new=AsyncMock(return_value=None)), \
                     patch("app.services.email_service.gtmr_client.get_sender_profile", new=AsyncMock(return_value={})), \
                     patch("app.services.email_service.gtmr_client.get_notes", new=AsyncMock(return_value=[])), \
                     patch.object(bedrock_ai, "chat_with_usage", side_effect=_fake_fill):
                    gen_close = await EmailService.generate_email(
                        db=db, project_id=proj_id, client_id=self.client_id, record_id=lead_neg_id,
                        user_id=self.user_id, token="", email_type="follow_up",
                    )
                    self.assertNotIn("No Thanks", gen_close["email"].body)
                    self.assertTrue(gen_close["email"].body.rstrip().endswith("Rex"))

                    # Also verify positive re-engaged reply follow-up excludes "No Thanks"
                    lead_neg.custom_fields["_neg_followup_state"] = {
                        "stage": "reengaged_pending",
                        "trigger": "reply",
                        "reply_snippet": "Yes, send pricing details",
                    }
                    await db.commit()

                    async def _fake_reply_fill(messages, **kwargs):
                        p = messages[0]["content"]
                        self.assertNotIn('just a "No Thanks"', p)
                        return SimpleNamespace(text=(
                            "<<<FILL_1>>>\nDetails on Quantem for Acme\n"
                            "<<<FILL_2>>>\nThanks for reaching back out regarding pricing for Acme.\n"
                            "<<<FILL_3>>>\nYou can review Quantem's device management setup at https://annulartechnologies.com/quantem/ ."
                        ))

                    bedrock_ai.chat_with_usage.side_effect = _fake_reply_fill
                    gen_rep = await EmailService.generate_email(
                        db=db, project_id=proj_id, client_id=self.client_id, record_id=lead_neg_id,
                        user_id=self.user_id, token="", email_type="follow_up",
                    )
                    self.assertNotIn("No Thanks", gen_rep["email"].body)
                    self.assertIn("Would a quick 15-minute call this week", gen_rep["email"].body)
                    self.assertTrue(gen_rep["email"].body.rstrip().endswith("Rex"))

        asyncio.run(_run())

    def test_auto_website_analysis_on_lead_upload(self):
        from app.api.leads import _analyze_uploaded_leads_bg, _schedule_uploaded_lead_analysis, upsert_local_lead
        from app.services.lead_website_analyzer import LeadWebsiteAnalyzer
        from app.services.email_queue_service import EmailQueueService
        from app.services.soul_service import SoulService

        async def _run():
            async with self.SessionLocal() as db:
                lead = await upsert_local_lead(
                    db=db,
                    client_id=self.client_id,
                    project_id=None,
                    email="ceo@widgetcorp.io",
                    name="Maya",
                    company_name="WidgetCorp",
                    custom_fields={"website": "https://widgetcorp.io"},
                )
                await db.commit()
                lead_id = lead.id

            fake_audit = {
                "url": "https://widgetcorp.io",
                "analyzed_at": datetime.now(timezone.utc).isoformat(),
                "crawler_version": 2,
                "score": 68,
                "quality_status": "needs_improvement",
                "business_summary": "WidgetCorp builds cloud widgets.",
                "identified_needs": ["Mobile nav simplification"],
                "outreach_angle": "Pitch engineering modernization",
            }
            with patch.object(SoulService, "resolve_standalone_soul", new=AsyncMock(return_value={"company_name": "Annular"})), \
                 patch.object(LeadWebsiteAnalyzer, "analyze_website", new=AsyncMock(return_value=(fake_audit, "WidgetCorp pages"))) as mock_an:
                cnt = await _analyze_uploaded_leads_bg(self.client_id, [lead_id], session_factory=self.SessionLocal)
                self.assertEqual(cnt, 1)
                self.assertEqual(mock_an.await_count, 1)

                # Running again without website change should use cached _website_audit
                cnt2 = await _analyze_uploaded_leads_bg(self.client_id, [lead_id], session_factory=self.SessionLocal)
                self.assertEqual(cnt2, 1)
                self.assertEqual(mock_an.await_count, 1)

            async with self.SessionLocal() as db:
                refreshed = (await db.execute(select(LocalLead).where(LocalLead.id == lead_id))).scalar_one()
                self.assertEqual(refreshed.custom_fields["_website_audit"]["score"], 68)
                self.assertEqual(refreshed.custom_fields["_soul_summary"]["website_quality"], "needs_improvement")
                # When not running in live server lifespan, scheduler safely skips
                self.assertFalse(_schedule_uploaded_lead_analysis(self.client_id, [refreshed]))

                # Updating website clears stale cache so re-analysis runs
                updated = await upsert_local_lead(
                    db=db,
                    client_id=self.client_id,
                    project_id=None,
                    email="ceo@widgetcorp.io",
                    custom_fields={"website": "https://new-widgetcorp.io"},
                )
                await db.commit()
                self.assertNotIn("_website_audit", updated.custom_fields or {})

                with patch.object(EmailQueueService, "_running", True), \
                     patch("app.api.leads._analyze_uploaded_leads_bg", new=AsyncMock(return_value=1)) as mock_bg:
                    scheduled = _schedule_uploaded_lead_analysis(self.client_id, [updated])
                    self.assertTrue(scheduled)
                    await asyncio.sleep(0)
                    self.assertEqual(mock_bg.await_count, 1)

        asyncio.run(_run())

    def test_distinct_followup_prompts_for_click_open_and_unopened(self):
        from app.models.email_tracking_event import EmailTrackingEvent
        from app.core.ai_provider import bedrock_ai

        async def _run():
            proj_id = uuid.uuid4()
            captured_prompts = []

            async def _fake_gen(**kwargs):
                captured_prompts.append(kwargs.get("custom_prompt", ""))
                return {
                    "subject": "Tailored follow-up angle",
                    "body": "Hi team,\n\nFollowing up with a tailored note.\n\nBest regards,\nRex",
                    "tone_used": "professional",
                    "personalization_notes": "signal-specific",
                    "confidence_score": 88,
                }

            signals_seen = []
            clicked_urls_seen = []
            scenarios = [
                ("unopened", None, {}),
                ("open", "open", {}),
                ("click", "click", {"link_url": "https://annulartechnologies.com/quantem/"}),
            ]

            for label, ev_type, ev_data in scenarios:
                rid = uuid.uuid4()
                did = uuid.uuid4()
                async with self.SessionLocal() as db:
                    db.add(LocalLead(
                        id=rid, client_id=self.client_id, project_id=proj_id,
                        email=f"{label}@acme.com", name="Kavitha", company_name="Wipro",
                    ))
                    db.add(EmailDraft(
                        id=did, client_id=self.client_id, project_id=proj_id, record_id=rid,
                        version=1, email_type="cold_outreach", subject="Initial note",
                        body="Hi Kavitha,\n\nInitial pitch.\n\nBest regards,\nRex", status="sent",
                    ))
                    if ev_type:
                        db.add(EmailTrackingEvent(
                            client_id=self.client_id, send_job_id=uuid.uuid4(),
                            email_draft_id=did, record_id=rid,
                            event_type=ev_type, event_data=ev_data,
                        ))
                    await db.commit()

                    with patch.object(bedrock_ai, "generate_outreach_email", new=AsyncMock(side_effect=_fake_gen)):
                        res = await EmailService.generate_email(
                            db=db,
                            project_id=proj_id,
                            client_id=self.client_id,
                            record_id=rid,
                            user_id=self.user_id,
                            email_type="follow_up",
                            include_website_content=False,
                            include_activity_notes=False,
                        )
                    draft = res["email"]
                    signals_seen.append(draft.ai_metadata.get("engagement_signal"))
                    clicked_urls_seen.append(draft.ai_metadata.get("clicked_urls"))

            self.assertEqual(signals_seen, ["unopened", "open", "click"])
            self.assertEqual(clicked_urls_seen[2], ["https://annulartechnologies.com/quantem/"])
            self.assertIn("ENGAGEMENT TRIGGER = UNOPENED", captured_prompts[0])
            self.assertIn("ENGAGEMENT TRIGGER = EMAIL OPENED", captured_prompts[1])
            self.assertIn("ENGAGEMENT TRIGGER = LINK CLICKED", captured_prompts[2])
            self.assertIn("https://annulartechnologies.com/quantem/", captured_prompts[2])

            from app.core.ai_provider import _scrub_artifacts, _sanitize_subject
            scrubbed = _scrub_artifacts(
                "Hi team,\n\nQuick note — tailored for a 15-minute chat – see https://annulartechnologies.com/product-engineering/ now."
            )
            self.assertNotIn("—", scrubbed)
            self.assertNotIn("–", scrubbed)
            self.assertIn("15-minute", scrubbed)
            self.assertIn("https://annulartechnologies.com/product-engineering/", scrubbed)
            subj_clean = _sanitize_subject("Android MDM — tailored for 15-minute setup")
            self.assertNotIn("—", subj_clean)
            self.assertIn("15-minute", subj_clean)

        asyncio.run(_run())

    def test_replies_list_endpoint_separates_interested_and_opt_out(self):
        from app.models.email_suppression import EmailSuppression
        from app.models.email_tracking_event import EmailTrackingEvent

        async def _seed():
            proj_id = uuid.uuid4()
            r_pos = uuid.uuid4()
            r_neg = uuid.uuid4()
            d_pos = uuid.uuid4()
            d_neg = uuid.uuid4()
            j_pos = uuid.uuid4()
            j_neg = uuid.uuid4()
            async with self.SessionLocal() as db:
                db.add(LocalLead(id=r_pos, client_id=self.client_id, project_id=proj_id, email="yes@acme.com", name="Kavitha", company_name="Wipro", replied=True))
                db.add(LocalLead(id=r_neg, client_id=self.client_id, project_id=proj_id, email="no@acme.com", name="Rajan", company_name="ZTech", replied=True))
                db.add(EmailDraft(id=d_pos, client_id=self.client_id, project_id=proj_id, record_id=r_pos, version=1, email_type="cold_outreach", subject="Wipro AI Engineering", body="Hi Kavitha,\n\nPitch.\n\nBest,\nRex", status="sent"))
                db.add(EmailDraft(id=d_neg, client_id=self.client_id, project_id=proj_id, record_id=r_neg, version=1, email_type="cold_outreach", subject="ZTech MDM", body="Hi Rajan,\n\nPitch.\n\nBest,\nRex", status="sent"))
                db.add(EmailSendJob(id=j_pos, client_id=self.client_id, email_draft_id=d_pos, sender_id=uuid.uuid4(), record_id=r_pos, project_id=proj_id, recipient_email="yes@acme.com", status="sent"))
                db.add(EmailSendJob(id=j_neg, client_id=self.client_id, email_draft_id=d_neg, sender_id=uuid.uuid4(), record_id=r_neg, project_id=proj_id, recipient_email="no@acme.com", status="sent"))
                db.add(EmailSuppression(client_id=self.client_id, email="no@acme.com", reason="unsubscribe", source="reply_opt_out", notes="Not interested"))
                db.add(EmailTrackingEvent(client_id=self.client_id, send_job_id=j_pos, email_draft_id=d_pos, record_id=r_pos, event_type="reply", event_data={"source": "imap_reply", "from_email": "yes@acme.com", "reply_snippet": "Yes let's schedule a call"}))
                db.add(EmailTrackingEvent(client_id=self.client_id, send_job_id=j_neg, email_draft_id=d_neg, record_id=r_neg, event_type="unsubscribe", event_data={"source": "reply_opt_out", "from_email": "no@acme.com", "reply_snippet": "Not interested"}))
                await db.commit()

        asyncio.run(_seed())
        res_pos = self.client.get("/api/v1/email-service/api/emails/replies?sentiment=interested", headers=self.headers)
        self.assertEqual(res_pos.status_code, 200, res_pos.text)
        data_pos = res_pos.json()
        self.assertEqual(data_pos["interested_count"], 1)
        self.assertEqual(data_pos["opt_out_count"], 1)
        self.assertEqual(len(data_pos["replies"]), 1)
        self.assertEqual(data_pos["replies"][0]["from_email"], "yes@acme.com")
        self.assertEqual(data_pos["replies"][0]["reply_snippet"], "Yes let's schedule a call")

        res_all = self.client.get("/api/v1/email-service/api/emails/replies?sentiment=all", headers=self.headers)
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(len(res_all.json()["replies"]), 2)


if __name__ == "__main__":
    unittest.main()
