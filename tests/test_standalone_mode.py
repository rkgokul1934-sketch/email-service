"""Unit tests for Option B: Standalone Leads, Manual Draft, IMAP Reply Stop, and Core-API Fallbacks."""
import asyncio
import unittest
import uuid
from datetime import datetime, timezone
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
            b"In-Reply-To: <msg-123@acme.dev>\r\n"
            b"References: <msg-123@acme.dev>\r\n"
            b"\r\n"
        )
        parsed = WarmupService._parse_inbound_reply_headers(raw_reply, "alex@acme.dev")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["from_email"], "lead1@acme.com")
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
                db.add(EmailSendJob(
                    client_id=self.client_id,
                    email_draft_id=uuid.uuid4(),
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
            ("there", "Hi there,"),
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


if __name__ == "__main__":
    unittest.main()
