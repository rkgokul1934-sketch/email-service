"""
GTMR Email Service - Email Generation Service
AI-powered email generation. Fetches lead context from GTMR API.
"""
import logging
import asyncio
import re
import hashlib
import urllib.parse
import uuid
from datetime import datetime, timezone, date
from typing import Dict, Any, Optional, List
from uuid import UUID

from sqlalchemy import select, func, text, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models.email_draft import EmailDraft
from app.models.email_send_job import EmailSendJob
from app.models.email_tracking_event import EmailTrackingEvent
from app.models.email_template import EmailTemplate
from app.models.campaign_sender import CampaignSender
from app.models.sender_identity import SenderIdentity
from app.gtmr_client import gtmr_client
from app.core.ai_provider import bedrock_ai, _substitute_vars, _split_sender_name

logger = logging.getLogger(__name__)


class EmailService:
    """Generates hyper-personalized outreach emails for leads."""

    @staticmethod
    def inject_website_tracking_links(body: str, tracking_id: UUID) -> str:
        """Rewrite markdown [Text](url) and HTML <a href="url"> to platform click tracking URLs."""
        if not body or not tracking_id:
            return body

        from app.config import settings
        base_url = (
            (None if getattr(settings, "STANDALONE_MODE", True) else getattr(settings, "GTMR_API_URL", None))
            or getattr(settings, "BASE_URL", None)
            or "http://localhost:8001"
        )
        base_no_api = base_url.replace("/api/v1", "").rstrip("/")

        def _make_tracked_url(url: str) -> str:
            if not url or url.startswith(("mailto:", "tel:", "#", f"{base_no_api}/api/v1/t/")):
                return url
            link_hash = hashlib.md5(url.encode()).hexdigest()[:8]
            encoded_url = urllib.parse.quote(url, safe="")
            return f"{base_no_api}/api/v1/t/c/{tracking_id}/{link_hash}?url={encoded_url}"

        # 1. Rewrite Markdown links [Label](url)
        def _md_replacer(match):
            label = match.group(1)
            url = match.group(2)
            return f"[{label}]({_make_tracked_url(url)})"

        body = re.sub(r'\[([^\]]+)\]\((https?://[^\s\)]+)\)', _md_replacer, body)

        # 2. Rewrite HTML links <a href="url">
        def _html_replacer(match):
            prefix = match.group(1)
            url = match.group(2)
            suffix = match.group(3)
            return f'{prefix}{_make_tracked_url(url)}{suffix}'

        body = re.sub(r'(<a\s+[^>]*href=["\'])(https?://[^"\']+)(["\'])', _html_replacer, body)
        return body

    @staticmethod
    async def generate_email(
        db: AsyncSession,
        project_id: UUID,
        client_id: UUID,
        record_id: UUID,
        user_id: UUID,
        token: str = None,
        email_type: str = "cold_outreach",
        tone: str = "professional",
        custom_prompt: str = "",
        body_instruction: str = "",
        include_website_content: bool = True,
        include_activity_notes: bool = True,
        max_prior_emails: int = 10,
    ) -> Dict[str, Any]:
        """Main method — gathers all inputs via GTMR API, calls AI, stores draft."""

        # 1. Fetch record and soul concurrently from GTMR (with standalone LocalLead fallback)
        used_local_lead = False
        local_lead = None
        record_data, soul = await asyncio.gather(
            gtmr_client.get_record(str(project_id), str(record_id), token),
            gtmr_client.get_soul(str(project_id), token)
        )
        if not record_data:
            from app.models.local_lead import LocalLead
            local_lead = (await db.execute(
                select(LocalLead).where(LocalLead.id == record_id, LocalLead.client_id == client_id).limit(1)
            )).scalar_one_or_none()
            if local_lead:
                used_local_lead = True
                record_data = {
                    "data": {
                        "name": local_lead.name,
                        "email": local_lead.email,
                        "company_name": local_lead.company_name,
                        "country": local_lead.country,
                        "timezone": local_lead.timezone,
                        "replied": local_lead.replied,
                        "consent": local_lead.consent,
                        **(local_lead.custom_fields or {}),
                    }
                }
        if not record_data:
            raise ValueError("Record not found")
        if not soul:
            from app.services.soul_service import SoulService
            soul = await SoulService.resolve_standalone_soul(db, client_id)

        lead_data = record_data.get("data", {})
        lead_summary = lead_data.get("_soul_summary")

        # Fetch website pages next (if needed)
        pages = []
        if include_website_content:
            fc = lead_data.get("_firecrawl", {})
            website_id = fc.get("firecrawl_website_id")
            if website_id:
                pages = await gtmr_client.get_website_pages(website_id, token)

        # 2. Gather remaining context tasks concurrently
        async def fetch_website_content():
            if not pages:
                return ""
            page_tasks = [gtmr_client.get_page_content(p.get("id"), token) for p in pages[:6]]
            page_results = await asyncio.gather(*page_tasks)
            content_parts = []
            for p, page_data in zip(pages[:6], page_results):
                if page_data:
                    md = page_data.get("markdown", "")
                    if md:
                        content_parts.append(f"## {page_data.get('title', 'Page')}\n{md[:1500]}")
            return "\n\n---\n\n".join(content_parts)

        # Build list of external REST tasks
        tasks = [
            fetch_website_content(),
            gtmr_client.get_notes(str(project_id), str(record_id), token) if include_activity_notes else asyncio.sleep(0, result=[]),
            gtmr_client.get_sender_profile(token)
        ]

        # Execute REST API requests concurrently
        results = await asyncio.gather(*tasks)
        website_content = results[0]
        activity_notes = results[1] or []
        sender_profile = results[2] or {}

        # Standalone auto-audit: inspect lead's website look/behavior & business needs before drafting
        website_audit = lead_data.get("_website_audit") if isinstance(lead_data.get("_website_audit"), dict) else None
        if include_website_content and local_lead is not None and (not website_audit or not website_content):
            try:
                from app.services.lead_website_analyzer import LeadWebsiteAnalyzer
                website_audit, analyzed_text = await LeadWebsiteAnalyzer.ensure_lead_audit(
                    db=db, lead=local_lead, soul=soul
                )
                if analyzed_text and not website_content:
                    website_content = analyzed_text
                if not lead_summary and isinstance(local_lead.custom_fields, dict):
                    lead_summary = local_lead.custom_fields.get("_soul_summary")
            except Exception as audit_err:
                logger.warning(f"Lead website auto-audit skipped (non-fatal) for {record_id}: {audit_err}")

        # Run database queries sequentially to prevent concurrent AsyncSession usage
        prior_emails = await EmailService._get_prior_emails(db, record_id, max_prior_emails)
        next_version = await EmailService._get_next_version(db, record_id)
        engagement_signal, clicked_urls, engagement_hint = (None, [], "")
        neg_state = (
            local_lead.custom_fields.get("_neg_followup_state")
            if local_lead is not None and isinstance(local_lead.custom_fields, dict)
            else None
        )
        if prior_emails and email_type in ("follow_up", "re_engagement"):
            engagement_signal, clicked_urls, engagement_hint = (
                await EmailService._build_followup_engagement_context(
                    db=db,
                    record_id=record_id,
                    client_id=client_id,
                    lead_data=lead_data,
                    neg_state=neg_state,
                )
            )
        effective_custom_prompt = "\n\n".join(filter(None, [custom_prompt, engagement_hint]))

        # Select rotated sender identity for this lead/campaign
        recipient_email = (
            lead_data.get("email")
            or lead_data.get("Email")
            or lead_data.get("work_email")
            or lead_data.get("contact_email")
            or ""
        )
        from app.services.email_rotation_service import EmailRotationService
        db_sender = await EmailRotationService.select_sender_for_email(
            db=db,
            project_id=project_id,
            client_id=client_id,
            recipient_email=recipient_email,
            record_id=record_id,
            enforce_limits=False,  # Generating draft; don't block draft creation on today's send caps
        )

        if db_sender:
            sender_name = db_sender.display_name or "The Team"
            sender_email = db_sender.email or ""
            sender_company = (soul.get("company_name") or "").strip()
            sender_title = "Outreach Specialist"
            logger.info(f"Using rotated database sender: {sender_name} <{sender_email}> (domain={db_sender.domain})")
        else:
            sender_name = sender_profile.get("full_name") or sender_profile.get("name") or "The Team"
            sender_company = (soul.get("company_name") or sender_profile.get("client_name") or "").strip()
            sender_email = sender_profile.get("email") or ""
            sender_title = "Outreach Specialist"
            logger.info(f"No database sender configured, using fallback profile: {sender_name}")

        # Pipeline stage
        pipeline_stage = lead_data.get("_pipeline_stage_id", "")

        if next_version == 1 and email_type == "follow_up":
            email_type = "cold_outreach"
        elif next_version > 1 and email_type == "cold_outreach":
            email_type = "follow_up"

        # ── Template Selection ────────────────────────────────────────────────
        # 1. Query active templates for this campaign + email_type.
        # 2. AI picks the best one based on template descriptions + lead context.
        # 3. If template found → use template-based generation.
        # 4. If none → fall back to free-form AI (current behavior).
        email_data = None
        tpl_result = await db.execute(
            select(EmailTemplate).where(
                EmailTemplate.client_id == client_id,
                EmailTemplate.is_active == True,
                or_(
                    EmailTemplate.project_id == project_id,
                    EmailTemplate.project_id == None,
                ),
                EmailTemplate.email_type == email_type,
            ).order_by(
                # Campaign-specific templates first
                EmailTemplate.project_id.desc().nullslast()
            )
        )
        active_templates = tpl_result.scalars().all()
        
        template_name = None
        chosen_tpl = None  # Will be set if a template is found; used at draft creation for attachment wiring
        resolved_subject = ""
        resolved_body = ""

        if active_templates:
            # Convert to plain dicts for AI selection
            tpl_dicts = [
                {"id": str(t.id), "name": t.name, "description": t.description or ""}
                for t in active_templates
            ]

            # AI picks the best template (returns id; if only 1, returns it directly)
            chosen_id = await bedrock_ai.select_best_template(
                templates=tpl_dicts,
                lead_data=lead_data,
                soul=soul,
                email_type=email_type,
            )
            chosen_tpl = next((t for t in active_templates if str(t.id) == chosen_id), active_templates[0])
            template_name = chosen_tpl.name
            logger.info(f"Using template '{chosen_tpl.name}' (id={chosen_tpl.id}) for record {record_id}")

            # Apply optional per-template sender company & person name overrides (e.g. Gokul from Tech / Automation)
            from app.api.templates import apply_template_company_override, apply_template_sender_override
            tpl_company_name = ((chosen_tpl.document_config or {}).get("company_name") or "").strip()
            tpl_sender_name = ((chosen_tpl.document_config or {}).get("sender_name") or "").strip()
            soul, sender_company, company_instr = apply_template_company_override(
                soul, sender_company, tpl_company_name
            )
            sender_name, tpl_body_for_render, sender_instr = apply_template_sender_override(
                sender_name, tpl_sender_name, chosen_tpl.body or "", effective_company=sender_company
            )

            # Resolve {{var}} tokens in template before passing to AI
            # This ensures sender_first_name, company_name etc. are real values,
            # so the AI and _post_process_body safety net see a fully resolved scaffold.
            sender_first, sender_last = _split_sender_name(sender_name)
            # Build substitution context — include company_name alias for CRM fields like column00
            company_name_val = (
                lead_data.get("company_name")
                or lead_data.get("company")
                or lead_data.get("column00")
                or ""
            )
            # Recipient greeting & name helpers (person first name -> company team -> there)
            from app.core.ai_provider import build_recipient_greeting
            lead_name = (
                lead_data.get("name") or lead_data.get("contact_name") or
                lead_data.get("first_name") or ""
            ).strip()
            lead_first, computed_greeting = build_recipient_greeting(
                {**lead_data, "company_name": company_name_val}
            )
            # Extract company URLs from soul / settings
            company_urls = soul.get("company_urls") or {}
            main_website = company_urls.get("website") or soul.get("website_url") or ""
            demo_url = company_urls.get("demo") or (f"{main_website.rstrip('/')}/demo" if main_website else "")
            pricing_url = company_urls.get("pricing") or (f"{main_website.rstrip('/')}/pricing" if main_website else "")
            about_url = company_urls.get("about") or (f"{main_website.rstrip('/')}/about" if main_website else "")
            booking_url = company_urls.get("booking") or ""

            subst_ctx = {
                **{k: v for k, v in lead_data.items() if not k.startswith("_") and v is not None},
                "company_name": company_name_val,   # ensure {{company_name}} always resolves
                # Sender variables — all common aliases
                "sender_name":       sender_name,
                "sender_full_name":  sender_name,    # alias: templates sometimes use {{sender_full_name}}
                "sender_first_name": sender_first,
                "sender_last_name":  sender_last,
                "sender_company":    sender_company,
                "sender_email":      sender_email,
                "sender_title":      sender_title,
                # Recipient helpers
                "recipient_first_name": lead_first,
                "recipient_name":        lead_name or "there",
                "greeting":              computed_greeting,
                # Company URL variables
                "demo_url":              demo_url,
                "pricing_url":           pricing_url,
                "about_url":             about_url,
                "website_url":           main_website,
                "company_website":       main_website,
                "booking_url":           booking_url,
                # Lead website audit variables
                "website_status":        (website_audit or {}).get("quality_status", ""),
                "website_score":         str((website_audit or {}).get("score", "")),
                "website_issues":        "; ".join((website_audit or {}).get("issues_found") or []),
                "website_improvements":  "; ".join((website_audit or {}).get("suggested_improvements") or []),
                "business_needs":        "; ".join((website_audit or {}).get("identified_needs") or []),
                "outreach_angle":        (website_audit or {}).get("outreach_angle", ""),
            }
            resolved_subject = _substitute_vars(chosen_tpl.subject or "", subst_ctx)
            resolved_body    = _substitute_vars(tpl_body_for_render, subst_ctx)

            # Replied follow-ups (negative closure or positive reply) use dedicated reply-safe
            # scaffolds so cold/unopened CTA & "No Thanks" lines never leak into reply emails.
            if engagement_signal in ("negative_closure", "reengaged_reply"):
                tpl_lines = [ln.strip() for ln in (tpl_body_for_render or "").splitlines() if ln.strip()]
                tpl_signoff = tpl_lines[-1] if tpl_lines else ""
                if tpl_sender_name:
                    reply_signoff = tpl_sender_name
                elif tpl_signoff and "{{" not in tpl_signoff and "{[" not in tpl_signoff and len(tpl_signoff) <= 40:
                    reply_signoff = tpl_signoff
                else:
                    reply_signoff = sender_first or "The Team"
                if engagement_signal == "negative_closure":
                    resolved_subject = _substitute_vars(
                        "{[ai: write a 3-5 word polite closing subject for {{company_name}}; no dashes or exclamation marks]}",
                        subst_ctx,
                    )
                    resolved_body = _substitute_vars(
                        "{{greeting}}\n\n"
                        "{[ai: write 1-2 brief respectful sentences thanking them for letting you know and confirming you will not follow up with more emails]}\n\n"
                        "{[ai: write 1 concise optional reference sentence sharing a single matched verified HTTPS URL from COMPANY SOUL catalog_items for {{company_name}} in case priorities ever change later, plus a brief warm closing sentence; NO meeting ask and NO No Thanks line]}\n\n"
                        f"Best regards,\n{reply_signoff}",
                        subst_ctx,
                    )
                else:
                    resolved_subject = _substitute_vars(
                        "{[ai: write a 3-6 word direct subject responding to their reply for {{company_name}}; no dashes or exclamation marks]}",
                        subst_ctx,
                    )
                    resolved_body = _substitute_vars(
                        "{{greeting}}\n\n"
                        "{[ai: write 1 warm sentence thanking them for reaching back out and directly addressing what they wrote in their reply]}\n\n"
                        "{[ai: write 1-2 concise sentences connecting their inquiry to our matched offering for {{company_name}} with a single verified HTTPS URL from COMPANY SOUL catalog_items]}\n\n"
                        "Would a quick 15-minute call this week work to go through this together?\n\n"
                        f"Best regards,\n{reply_signoff}",
                        subst_ctx,
                    )

            # Read template-level body_instruction from document_config (stored there to avoid migration)
            tpl_body_instruction = (chosen_tpl.document_config or {}).get("body_instruction", "") or ""
            # If caller also passed a body_instruction (e.g. from regenerate request), combine both
            combined_body_instruction = " | ".join(filter(None, [tpl_body_instruction, body_instruction, company_instr, sender_instr]))

            # Template-based generation
            email_data = await bedrock_ai.generate_outreach_email(
                soul=soul,
                lead_data=lead_data,
                lead_summary=lead_summary,
                website_content=website_content,
                prior_emails=prior_emails,
                activity_notes=activity_notes,
                email_type=email_type,
                tone=chosen_tpl.tone or tone,
                custom_prompt=effective_custom_prompt,
                body_instruction=combined_body_instruction,
                pipeline_stage=str(pipeline_stage),
                sender_name=sender_name,
                sender_company=sender_company,
                sender_email=sender_email,
                sender_title=sender_title,
                template_subject=resolved_subject,
                template_body=resolved_body,
                website_audit=website_audit,
            )

        if not email_data:
            # No active template — free-form AI generation (original behavior)
            logger.info(f"No active template found for project={project_id}, type={email_type}. Using free-form AI.")
            email_data = await bedrock_ai.generate_outreach_email(
                soul=soul,
                lead_data=lead_data,
                lead_summary=lead_summary,
                website_content=website_content,
                prior_emails=prior_emails,
                activity_notes=activity_notes,
                email_type=email_type,
                tone=tone,
                custom_prompt=effective_custom_prompt,
                pipeline_stage=str(pipeline_stage),
                sender_name=sender_name,
                sender_company=sender_company,
                sender_email=sender_email,
                sender_title=sender_title,
                website_audit=website_audit,
            )

        # Version and email_type determined at start

        # 6. Pre-send Spam Linter check at generation time (with 1 auto-rewrite if flagged)
        from app.services.spam_checker_service import SpamCheckerService
        gen_policy = {}
        try:
            from app.api.policy import get_effective_policy
            gen_policy = await get_effective_policy(str(client_id), project_id=str(project_id))
        except Exception:
            gen_policy = {}

        subj_candidate = email_data.get("subject", "No subject generated")
        body_candidate = email_data.get("body", "No body generated")
        spam_res = SpamCheckerService.analyze_email(
            subject=subj_candidate,
            body=body_candidate,
            policy=gen_policy,
            email_type=email_type,
        )

        if not spam_res["passed"] and bedrock_ai.is_configured:
            feedback = "; ".join((spam_res.get("blocking_reasons") or []) + (spam_res.get("warnings") or []))
            retry_prompt = (
                f"{effective_custom_prompt}\n" if effective_custom_prompt else ""
            ) + f"STRICT ANTI-SPAM REWRITE: Fix these spam issues without promotional words or fake Re:/Fwd:: {feedback}"
            try:
                retry_data = await bedrock_ai.generate_outreach_email(
                    soul=soul,
                    lead_data=lead_data,
                    lead_summary=lead_summary,
                    website_content=website_content,
                    prior_emails=prior_emails,
                    activity_notes=activity_notes,
                    email_type=email_type,
                    tone=chosen_tpl.tone if chosen_tpl is not None and chosen_tpl.tone else tone,
                    custom_prompt=retry_prompt,
                    body_instruction=combined_body_instruction if chosen_tpl is not None else body_instruction,
                    pipeline_stage=str(pipeline_stage),
                    sender_name=sender_name,
                    sender_company=sender_company,
                    sender_email=sender_email,
                    sender_title=sender_title,
                    template_subject=resolved_subject if chosen_tpl is not None else "",
                    template_body=resolved_body if chosen_tpl is not None else "",
                    website_audit=website_audit,
                )
                if retry_data and retry_data.get("body"):
                    retry_spam = SpamCheckerService.analyze_email(
                        subject=retry_data.get("subject", subj_candidate),
                        body=retry_data.get("body", body_candidate),
                        policy=gen_policy,
                        email_type=email_type,
                    )
                    if retry_spam["spam_score"] <= spam_res["spam_score"]:
                        email_data = retry_data
                        spam_res = retry_spam
                        subj_candidate = email_data.get("subject", subj_candidate)
                        body_candidate = email_data.get("body", body_candidate)
            except Exception as _retry_err:
                logger.warning(f"Spam-rewrite retry failed (non-fatal): {_retry_err}")

        # 7. Store draft (clean body preserved; link rewriting & pixel injected authoritatively at SMTP dispatch)
        draft_tracking_id = uuid.uuid4()
        raw_body = body_candidate

        draft = EmailDraft(
            project_id=project_id,
            record_id=record_id,
            client_id=client_id,
            version=next_version,
            email_type=email_type,
            subject=subj_candidate,
            body=raw_body,
            tone=email_data.get("tone_used", tone),
            prompt=custom_prompt or None,
            context_snapshot={
                "soul_level": soul.get("_level", "company"),
                "had_website_content": bool(website_content),
                "had_lead_summary": lead_summary is not None,
                "prior_emails_count": len(prior_emails),
                "activity_notes_count": len(activity_notes),
                "pipeline_stage": str(pipeline_stage),
                "tracking_id": str(draft_tracking_id),
                "standalone": used_local_lead,
                "recipient_email": lead_data.get("email", ""),
                "recipient_name": lead_data.get("name", ""),
                "engagement_signal": engagement_signal,
                "clicked_urls": clicked_urls,
            },
            ai_metadata={
                "personalization_notes": email_data.get("personalization_notes", ""),
                "suggested_send_time": email_data.get("suggested_send_time", ""),
                "confidence_score": email_data.get("confidence_score", 0),
                "template_name": template_name,
                "tracking_id": str(draft_tracking_id),
                "spam_score": spam_res["spam_score"],
                "spam_risk_level": spam_res["risk_level"],
                "spam_passed": spam_res["passed"],
                "spam_warnings": spam_res["warnings"],
                "website_quality": (website_audit or {}).get("quality_status"),
                "website_score": (website_audit or {}).get("score"),
                "engagement_signal": engagement_signal,
                "clicked_urls": clicked_urls,
            },
            status="draft",
            created_by=user_id,
            template_id=chosen_tpl.id if chosen_tpl is not None else None,
            sender_id=db_sender.id if db_sender else None,
        )

        db.add(draft)
        if local_lead is not None and engagement_signal in ("negative_closure", "reengaged_click", "reengaged_reply"):
            cf = dict(local_lead.custom_fields or {})
            nst = dict(cf.get("_neg_followup_state") or {})
            nst["stage"] = "closure_drafted" if engagement_signal == "negative_closure" else "reengaged_drafted"
            nst["draft_id"] = str(draft.id) if draft.id else ""
            nst["drafted_at"] = datetime.now(timezone.utc).isoformat()
            cf["_neg_followup_state"] = nst
            local_lead.custom_fields = cf
            flag_modified(local_lead, "custom_fields")
        await db.flush()

        # (AI tokens are now automatically logged by the AOP decorator @auto_bill_ai_tokens)

        return {
            "email": draft,
            "credits_consumed": 0,
            "context_summary": {
                "soul_level": soul.get("_level", "company"),
                "website_pages_used": bool(website_content),
                "lead_summary_available": lead_summary is not None,
                "prior_emails_in_context": len(prior_emails),
                "version": next_version,
            },
        }

    @staticmethod
    async def list_emails(db: AsyncSession, project_id: UUID, client_id: UUID, record_id: UUID) -> Dict:
        result = await db.execute(
            select(EmailDraft)
            .where(EmailDraft.record_id == record_id, EmailDraft.project_id == project_id, EmailDraft.client_id == client_id)
            .order_by(EmailDraft.version.asc())
        )
        drafts = result.scalars().all()
        draft_ids = [d.id for d in drafts]

        jobs_map = {}
        if draft_ids:
            jobs_q = select(EmailSendJob).where(
                EmailSendJob.email_draft_id.in_(draft_ids),
                EmailSendJob.client_id == client_id,
            )
            jobs = (await db.execute(jobs_q)).scalars().all()
            _STATUS_PRIORITY = {
                "sent": 0, "sending": 1, "queued": 2,
                "retry": 3, "scheduled": 4, "failed": 5, "bounced": 6,
            }
            for j in jobs:
                existing = jobs_map.get(j.email_draft_id)
                if existing is None or (
                    _STATUS_PRIORITY.get(j.status, 99) < _STATUS_PRIORITY.get(existing.status, 99)
                ):
                    jobs_map[j.email_draft_id] = j

        job_ids = [j.id for j in jobs_map.values()]
        tracking_map = {}
        track_conds = []
        if draft_ids:
            track_conds.append(EmailTrackingEvent.email_draft_id.in_(draft_ids))
        if job_ids:
            track_conds.append(EmailTrackingEvent.send_job_id.in_(job_ids))

        if track_conds:
            tracking_q = select(
                EmailTrackingEvent.email_draft_id,
                EmailTrackingEvent.send_job_id,
                EmailTrackingEvent.event_type,
                func.count().label("cnt"),
            ).where(
                or_(*track_conds)
            ).group_by(
                EmailTrackingEvent.email_draft_id,
                EmailTrackingEvent.send_job_id,
                EmailTrackingEvent.event_type,
            )
            rows = (await db.execute(tracking_q)).all()
            for row in rows:
                for k in (row.email_draft_id, row.send_job_id):
                    if k is None:
                        continue
                    if k not in tracking_map:
                        tracking_map[k] = {"opens": 0, "clicks": 0, "bounces": 0}
                    if row.event_type == "open":
                        tracking_map[k]["opens"] = row.cnt
                    elif row.event_type == "click":
                        tracking_map[k]["clicks"] = row.cnt
                    elif row.event_type in ("bounce", "hard_bounce", "soft_bounce"):
                        tracking_map[k]["bounces"] += row.cnt

        enriched = []
        for d in drafts:
            job = jobs_map.get(d.id)
            stats = tracking_map.get(d.id) or (tracking_map.get(job.id, {}) if job else {})
            vloc = None
            if job and getattr(job, "metadata_", None) and isinstance(job.metadata_, dict):
                vloc = job.metadata_.get("visitor_location")

            enriched.append({
                "id": d.id,
                "project_id": d.project_id,
                "record_id": d.record_id,
                "version": d.version,
                "email_type": d.email_type,
                "subject": d.subject,
                "body": d.body,
                "tone": d.tone,
                "prompt": d.prompt,
                "status": d.status,
                "ai_metadata": d.ai_metadata or {},
                "context_snapshot": d.context_snapshot or {},
                "sent_at": d.sent_at or (job.sent_at if job else None),
                "created_by": d.created_by,
                "created_at": d.created_at,
                "updated_at": d.updated_at,
                "opens": stats.get("opens", 0),
                "clicks": stats.get("clicks", 0),
                "bounces": stats.get("bounces", 0),
                "tracking_id": str(job.tracking_id or job.id) if job else None,
                "visitor_location": vloc,
                "send_status": job.status if job else None,
                "send_error": (job.error_message or "") if job else "",
            })

        return {"emails": enriched, "total": len(enriched), "record_id": str(record_id)}

    @staticmethod
    async def get_day_stats(
        db: AsyncSession,
        client_id: UUID,
        target_date: date,
        project_id: Optional[UUID] = None,
        timezone_name: str = "UTC",
    ) -> dict:
        """
        Return accurate per-status email counts for a specific calendar day.

        Each status uses its own authoritative timestamp field so that a draft
        created on a previous day but *sent* today is counted on today's sent
        tally — regardless of how many total drafts exist in the database.

        timezone_name: IANA name (e.g. 'Asia/Kolkata'). Timestamps are
        converted from their stored UTC value into this timezone before the
        DATE() grouping is applied.
        """
        pid_filter = "AND project_id = :pid" if project_id else ""
        params: dict = {
            "cid": str(client_id),
            "d": target_date,        # pass date object — asyncpg requires date, not str
            "tz": timezone_name,
        }
        if project_id:
            params["pid"] = str(project_id)

        q = text(f"""
            SELECT
                COUNT(*) FILTER (
                    WHERE status = 'sent'
                    AND DATE(sent_at AT TIME ZONE 'UTC' AT TIME ZONE :tz) = CAST(:d AS date)
                ) AS sent,
                COUNT(*) FILTER (
                    WHERE status = 'approved'
                    AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)
                ) AS approved,
                COUNT(*) FILTER (
                    WHERE status = 'rejected'
                    AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)
                ) AS rejected,
                COUNT(*) FILTER (
                    WHERE status = 'draft'
                    AND DATE(created_at AT TIME ZONE :tz) = CAST(:d AS date)
                ) AS drafted
            FROM email_drafts
            WHERE client_id = :cid {pid_filter}
        """)
        row = (await db.execute(q, params)).first()
        return {
            "sent":     int(row.sent)     if row else 0,
            "approved": int(row.approved) if row else 0,
            "rejected": int(row.rejected) if row else 0,
            "drafted":  int(row.drafted)  if row else 0,
        }

    @staticmethod
    async def get_range_stats(
        db: AsyncSession,
        client_id: UUID,
        start_date: date,
        end_date: date,
        project_id: Optional[UUID] = None,
        timezone_name: str = "UTC",
    ) -> dict:
        """
        Return accurate per-day email stats for a date range.

        Uses PostgreSQL generate_series so every calendar day in the range
        appears in the result, even days with zero activity.
        Timestamps are converted from UTC to timezone_name before DATE() grouping.
        """
        pid_filter = "AND ed.project_id = :pid" if project_id else ""
        params: dict = {
            "cid": str(client_id),
            "start": start_date,     # pass date objects — asyncpg requires date, not str
            "end": end_date,
            "tz": timezone_name,
        }
        if project_id:
            params["pid"] = str(project_id)

        q = text(f"""
            WITH days AS (
                SELECT generate_series(CAST(:start AS date), CAST(:end AS date), '1 day'::interval)::date AS d
            )
            SELECT
                days.d                                                                AS date,
                COUNT(ed.id) FILTER (
                    WHERE ed.status = 'sent'
                    AND DATE(ed.sent_at AT TIME ZONE 'UTC' AT TIME ZONE :tz) = days.d
                )                                                                     AS sent,
                COUNT(ed.id) FILTER (
                    WHERE ed.status = 'approved'
                    AND DATE(ed.updated_at AT TIME ZONE :tz) = days.d
                )                                                                     AS approved,
                COUNT(ed.id) FILTER (
                    WHERE ed.status = 'rejected'
                    AND DATE(ed.updated_at AT TIME ZONE :tz) = days.d
                )                                                                     AS rejected,
                COUNT(ed.id) FILTER (
                    WHERE ed.status = 'draft'
                    AND DATE(ed.created_at AT TIME ZONE :tz) = days.d
                )                                                                     AS drafted
            FROM days
            LEFT JOIN email_drafts ed
                ON  ed.client_id = :cid {pid_filter}
                AND (
                    (ed.status = 'sent'     AND DATE(ed.sent_at     AT TIME ZONE 'UTC' AT TIME ZONE :tz) = days.d) OR
                    (ed.status = 'approved' AND DATE(ed.updated_at  AT TIME ZONE :tz) = days.d) OR
                    (ed.status = 'rejected' AND DATE(ed.updated_at  AT TIME ZONE :tz) = days.d) OR
                    (ed.status = 'draft'    AND DATE(ed.created_at  AT TIME ZONE :tz) = days.d)
                )
            GROUP BY days.d
            ORDER BY days.d
        """)
        rows = (await db.execute(q, params)).all()
        result: dict = {}
        for row in rows:
            result[row.date.isoformat()] = {
                "date":     row.date.isoformat(),
                "sent":     int(row.sent),
                "approved": int(row.approved),
                "rejected": int(row.rejected),
                "drafted":  int(row.drafted),
            }
        return result

    @staticmethod
    async def get_day_emails(
        db: AsyncSession,
        client_id: UUID,
        target_date: date,
        project_id: Optional[UUID] = None,
        status: Optional[str] = None,
        timezone_name: str = "UTC",
        page: int = 1,
        page_size: int = 50,
        token: str = "",
    ) -> dict:
        """
        Return paginated emails for a specific calendar day and optional status/project filter.
        Uses server-side raw SQL date filtering matching get_day_stats 1:1.
        """
        target_status = "draft" if status == "drafted" else status

        pid_clause = "AND project_id = :pid" if project_id else ""

        if target_status == "sent":
            date_clause = "status = 'sent' AND DATE(sent_at AT TIME ZONE 'UTC' AT TIME ZONE :tz) = CAST(:d AS date)"
            order_clause = "sent_at DESC"
        elif target_status == "approved":
            date_clause = "status = 'approved' AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)"
            order_clause = "updated_at DESC"
        elif target_status == "rejected":
            date_clause = "status = 'rejected' AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)"
            order_clause = "updated_at DESC"
        elif target_status == "draft":
            date_clause = "status = 'draft' AND DATE(created_at AT TIME ZONE :tz) = CAST(:d AS date)"
            order_clause = "created_at DESC"
        elif target_status:
            date_clause = "status = :st"
            order_clause = "created_at DESC"
        else:
            date_clause = """(
                (status = 'sent'     AND DATE(sent_at AT TIME ZONE 'UTC' AT TIME ZONE :tz) = CAST(:d AS date)) OR
                (status = 'approved' AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)) OR
                (status = 'rejected' AND DATE(updated_at AT TIME ZONE :tz) = CAST(:d AS date)) OR
                (status = 'draft'    AND DATE(created_at AT TIME ZONE :tz) = CAST(:d AS date))
            )"""
            order_clause = "created_at DESC"

        sql_params: dict = {
            "cid": str(client_id),
            "d": target_date,
            "tz": timezone_name,
            "limit": page_size,
            "offset": (page - 1) * page_size,
        }
        if project_id:
            sql_params["pid"] = str(project_id)
        if target_status and target_status not in ("sent", "approved", "rejected", "draft"):
            sql_params["st"] = target_status

        count_sql = text(f"""
            SELECT COUNT(*) FROM email_drafts
            WHERE client_id = :cid {pid_clause} AND {date_clause}
        """)
        total = (await db.execute(count_sql, sql_params)).scalar() or 0

        fetch_sql = text(f"""
            SELECT id FROM email_drafts
            WHERE client_id = :cid {pid_clause} AND {date_clause}
            ORDER BY {order_clause}
            LIMIT :limit OFFSET :offset
        """)
        id_rows = (await db.execute(fetch_sql, sql_params)).all()
        draft_ids = [r.id for r in id_rows]

        drafts = []
        if draft_ids:
            drafts_q = select(EmailDraft).where(EmailDraft.id.in_(draft_ids))
            drafts_res = await db.execute(drafts_q)
            draft_objs = {d.id: d for d in drafts_res.scalars().all()}
            # Preserve original SQL ordering
            drafts = [draft_objs[did] for did in draft_ids if did in draft_objs]

        jobs_map = {}
        if draft_ids:
            jobs_q = select(EmailSendJob).where(
                EmailSendJob.email_draft_id.in_(draft_ids),
                EmailSendJob.client_id == client_id,
            )
            jobs = (await db.execute(jobs_q)).scalars().all()
            _STATUS_PRIORITY = {
                "sent": 0, "sending": 1, "queued": 2,
                "retry": 3, "scheduled": 4, "failed": 5, "bounced": 6,
            }
            for j in jobs:
                existing = jobs_map.get(j.email_draft_id)
                if existing is None or (
                    _STATUS_PRIORITY.get(j.status, 99) < _STATUS_PRIORITY.get(existing.status, 99)
                ):
                    jobs_map[j.email_draft_id] = j

        record_ids = list({str(d.record_id) for d in drafts})
        record_names, record_emails = await EmailService._resolve_record_contacts(db, drafts, record_ids, token)

        results = []
        for d in drafts:
            job = jobs_map.get(d.id)
            results.append({
                "id": str(d.id),
                "record_id": str(d.record_id),
                "record_name": record_names.get(str(d.record_id), "Lead"),
                "project_id": str(d.project_id),
                "version": d.version,
                "email_type": d.email_type,
                "subject": d.subject,
                "body": d.body,
                "tone": d.tone,
                "status": d.status,
                "created_at": d.created_at.isoformat() if d.created_at else None,
                "sent_at": d.sent_at.replace(tzinfo=timezone.utc).isoformat() if d.sent_at else (
                    job.sent_at.replace(tzinfo=timezone.utc).isoformat() if job and getattr(job, 'sent_at', None) else None
                ),
                "recipient_email": (job.recipient_email if job else None) or record_emails.get(str(d.record_id)),
                "recipient_name": record_names.get(str(d.record_id)),
                "send_status": job.status if job else None,
                "send_error": (job.error_message or "") if job else "",
            })

        return {
            "emails": results,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @staticmethod
    async def get_all_emails_with_stats(
        db: AsyncSession, client_id: UUID, token: str,
        project_id: Optional[UUID] = None,
        status: Optional[str] = None, email_type: Optional[str] = None,
        page: int = 1, page_size: int = 50
    ) -> Dict:
        base = select(EmailDraft).where(EmailDraft.client_id == client_id)
        if project_id:
            base = base.where(EmailDraft.project_id == project_id)
        if status == "bounced":
            base = (
                base.join(EmailSendJob, EmailSendJob.email_draft_id == EmailDraft.id, isouter=True)
                .where(
                    or_(
                        EmailDraft.status == "bounced",
                        and_(
                            EmailDraft.status == "approved",
                            EmailSendJob.status == "failed",
                        )
                    )
                )
            )
        elif status:
            base = base.where(EmailDraft.status == status)
        if email_type:
            base = base.where(EmailDraft.email_type == email_type)

        count_q = select(func.count()).select_from(base.subquery())
        total = (await db.execute(count_q)).scalar() or 0

        if status == "sent":
            base = base.order_by(EmailDraft.sent_at.desc())
        elif status == "approved":
            base = base.order_by(EmailDraft.updated_at.desc())
        else:
            base = base.order_by(EmailDraft.created_at.desc())

        drafts_q = base.offset(
            (page - 1) * page_size
        ).limit(page_size)
        drafts = (await db.execute(drafts_q)).scalars().all()

        draft_ids = [d.id for d in drafts]
        jobs_map = {}
        if draft_ids:
            jobs_q = select(EmailSendJob).where(
                EmailSendJob.email_draft_id.in_(draft_ids),
                EmailSendJob.client_id == client_id,
            )
            jobs = (await db.execute(jobs_q)).scalars().all()
            # When duplicate workers exist, a draft may have >1 EmailSendJob row.
            # Always keep the job with the most favorable status so the UI shows
            # the real outcome, not a stale 'queued' or 'failed' ghost job.
            _STATUS_PRIORITY = {
                "sent": 0, "sending": 1, "queued": 2,
                "retry": 3, "scheduled": 4, "failed": 5, "bounced": 6,
            }
            for j in jobs:
                existing = jobs_map.get(j.email_draft_id)
                if existing is None or (
                    _STATUS_PRIORITY.get(j.status, 99) < _STATUS_PRIORITY.get(existing.status, 99)
                ):
                    jobs_map[j.email_draft_id] = j

        job_ids = [j.id for j in jobs_map.values()]
        tracking_map = {}
        track_conds = []
        if draft_ids:
            track_conds.append(EmailTrackingEvent.email_draft_id.in_(draft_ids))
        if job_ids:
            track_conds.append(EmailTrackingEvent.send_job_id.in_(job_ids))

        if track_conds:
            tracking_q = select(
                EmailTrackingEvent.email_draft_id,
                EmailTrackingEvent.send_job_id,
                EmailTrackingEvent.event_type,
                func.count().label("cnt"),
            ).where(
                or_(*track_conds)
            ).group_by(
                EmailTrackingEvent.email_draft_id,
                EmailTrackingEvent.send_job_id,
                EmailTrackingEvent.event_type,
            )
            rows = (await db.execute(tracking_q)).all()
            for row in rows:
                for k in (row.email_draft_id, row.send_job_id):
                    if k is None:
                        continue
                    if k not in tracking_map:
                        tracking_map[k] = {"opens": 0, "clicks": 0, "replies": 0, "bounces": 0, "unsubscribes": 0}
                    if row.event_type == "open":
                        tracking_map[k]["opens"] = row.cnt
                    elif row.event_type == "click":
                        tracking_map[k]["clicks"] = row.cnt
                    elif row.event_type == "reply":
                        tracking_map[k]["replies"] = row.cnt
                    elif row.event_type in ("bounce", "hard_bounce", "soft_bounce"):
                        tracking_map[k]["bounces"] += row.cnt
                    elif row.event_type == "unsubscribe":
                        tracking_map[k]["unsubscribes"] = row.cnt

        record_ids = list({str(d.record_id) for d in drafts})
        record_names, record_emails = await EmailService._resolve_record_contacts(db, drafts, record_ids, token)

        # Collect senders for drafts and jobs to expose outbound email & domain
        all_sender_ids = list({d.sender_id for d in drafts if getattr(d, 'sender_id', None)} | {j.sender_id for j in jobs_map.values() if j.sender_id})
        senders_map = {}
        if all_sender_ids:
            s_q = select(SenderIdentity).where(SenderIdentity.id.in_(all_sender_ids))
            s_res = await db.execute(s_q)
            for s in s_res.scalars().all():
                senders_map[s.id] = s

        results = []
        for d in drafts:
            job = jobs_map.get(d.id)
            job_tracking = tracking_map.get(d.id) or (tracking_map.get(job.id, {}) if job else {})
            active_sender_id = (job.sender_id if job and job.sender_id else None) or getattr(d, 'sender_id', None)
            snd = senders_map.get(active_sender_id)
            results.append({
                "id": str(d.id),
                "record_id": str(d.record_id),
                "record_name": record_names.get(str(d.record_id), "Unknown Lead"),
                "project_id": str(d.project_id),
                "version": d.version,
                "email_type": d.email_type,
                "subject": d.subject,
                "body": d.body,
                "tone": d.tone,
                "status": d.status,
                "sender_id": str(active_sender_id) if active_sender_id else None,
                "sender_email": snd.email if snd else None,
                "sender_domain": (snd.domain or (snd.email.split("@")[1] if snd and "@" in snd.email else "")) if snd else None,
                "created_at": d.created_at.isoformat() if d.created_at else None,
                "sent_at": d.sent_at.replace(tzinfo=timezone.utc).isoformat() if d.sent_at else (
                    job.sent_at.replace(tzinfo=timezone.utc).isoformat() if job and getattr(job, 'sent_at', None) else None
                ),
                "recipient_email": (job.recipient_email if job else None) or record_emails.get(str(d.record_id)),
                "recipient_name": record_names.get(str(d.record_id)),
                "send_status": job.status if job else None,
                "send_error": (job.error_message or "") if job else "",
                "tracking_id": str(job.tracking_id or job.id) if job else None,
                "tracking_pixel_base_url": d.ai_metadata.get("tracking_pixel_base_url") if isinstance(d.ai_metadata, dict) else None,
                "opens": job_tracking.get("opens", 0),
                "clicks": job_tracking.get("clicks", 0),
                "replies": max(
                    job_tracking.get("replies", 0),
                    1 if job and isinstance(getattr(job, "metadata_", None), dict) and job.metadata_.get("replied") else 0,
                ),
                "bounces": job_tracking.get("bounces", 0),
                "unsubscribes": job_tracking.get("unsubscribes", 0),
                "visitor_location": (job.metadata_.get("visitor_location") if job and getattr(job, "metadata_", None) and isinstance(job.metadata_, dict) else None),
                "ai_metadata": d.ai_metadata if isinstance(d.ai_metadata, dict) else {},
                "context_snapshot": d.context_snapshot if isinstance(d.context_snapshot, dict) else {}
            })

        # Calculate global statistics
        total_drafts_q = select(func.count()).where(EmailDraft.client_id == client_id)
        if project_id:
            total_drafts_q = total_drafts_q.where(EmailDraft.project_id == project_id)
        total_drafts = (await db.execute(total_drafts_q)).scalar() or 0

        total_sent_q = select(func.count()).where(
            EmailDraft.client_id == client_id,
            EmailDraft.status == "sent"
        )
        if project_id:
            total_sent_q = total_sent_q.where(EmailDraft.project_id == project_id)
        total_sent = (await db.execute(total_sent_q)).scalar() or 0

        total_approved_q = select(func.count()).where(
            EmailDraft.client_id == client_id,
            EmailDraft.status == "approved"
        )
        if project_id:
            total_approved_q = total_approved_q.where(EmailDraft.project_id == project_id)
        total_approved = (await db.execute(total_approved_q)).scalar() or 0

        total_opens = 0
        total_clicks = 0
        total_replies = 0
        total_bounces = 0
        
        agg_q = select(
            EmailTrackingEvent.event_type,
            func.count(func.distinct(EmailTrackingEvent.send_job_id)).label("cnt"),
        ).join(
            EmailSendJob, EmailTrackingEvent.send_job_id == EmailSendJob.id
        ).where(
            EmailSendJob.client_id == client_id,
            EmailSendJob.status == "sent"
        )
        
        if project_id:
            agg_q = agg_q.where(EmailSendJob.project_id == project_id)
            
        agg_q = agg_q.group_by(EmailTrackingEvent.event_type)
        
        for row in (await db.execute(agg_q)).all():
            if row.event_type == "open":
                total_opens = row.cnt
            elif row.event_type == "click":
                total_clicks = row.cnt
            elif row.event_type == "reply":
                total_replies = row.cnt
            elif row.event_type in ("bounce", "hard_bounce", "soft_bounce"):
                total_bounces += row.cnt

        # Calculate rate denominator strictly from sent send jobs
        sent_jobs_q = select(func.count(EmailSendJob.id)).where(
            EmailSendJob.client_id == client_id,
            EmailSendJob.status == "sent"
        )
        if project_id:
            sent_jobs_q = sent_jobs_q.where(EmailSendJob.project_id == project_id)
        total_sent_jobs = (await db.execute(sent_jobs_q)).scalar() or 0
        rate_denom = total_sent_jobs if total_sent_jobs > 0 else total_sent

        return {
            "emails": results,
            "total": total,
            "page": page,
            "page_size": page_size,
            "stats": {
                "total_emails": total_drafts,
                "total_draft": total_drafts,
                "total_sent": total_sent,
                "total_tracked": rate_denom,
                "total_untracked": max(0, total_sent - rate_denom),
                "total_approved": total_approved,
                "total_queued": 0,
                "total_opens": total_opens,
                "total_clicks": total_clicks,
                "total_replies": total_replies,
                "total_bounces": total_bounces,
                "open_rate": min(100.0, round(total_opens / rate_denom * 100, 1)) if rate_denom > 0 else 0.0,
                "click_rate": min(100.0, round(total_clicks / rate_denom * 100, 1)) if rate_denom > 0 else 0.0,
                "reply_rate": min(100.0, round(total_replies / rate_denom * 100, 1)) if rate_denom > 0 else 0.0,
                "bounce_rate": min(100.0, round(total_bounces / rate_denom * 100, 1)) if rate_denom > 0 else 0.0,
            }
        }

    @staticmethod
    async def _resolve_record_contacts(
        db: AsyncSession, drafts: list, record_ids: List[str], token: Optional[str]
    ) -> tuple[Dict[str, str], Dict[str, str]]:
        """Resolve lead display names & emails from LocalLead, draft snapshots, and Core API fallback."""
        record_names: Dict[str, str] = {}
        record_emails: Dict[str, str] = {}
        if not record_ids:
            return record_names, record_emails

        from app.models.local_lead import LocalLead
        uuid_ids = []
        for rid in record_ids:
            try:
                uuid_ids.append(uuid.UUID(str(rid)))
            except Exception:
                pass
        if uuid_ids:
            local_leads = (await db.execute(
                select(LocalLead).where(LocalLead.id.in_(uuid_ids))
            )).scalars().all()
            for ld in local_leads:
                record_names[str(ld.id)] = ld.name or ld.email
                record_emails[str(ld.id)] = ld.email

        for d in drafts:
            rid_str = str(d.record_id)
            snap = d.context_snapshot if isinstance(d.context_snapshot, dict) else {}
            if rid_str not in record_emails and snap.get("recipient_email"):
                record_emails[rid_str] = snap["recipient_email"]
            if rid_str not in record_names and (snap.get("recipient_name") or snap.get("recipient_email")):
                record_names[rid_str] = snap.get("recipient_name") or snap.get("recipient_email")

        missing_ids = [rid for rid in record_ids if rid not in record_emails]
        if missing_ids and token:
            try:
                bulk_data = await gtmr_client.get_bulk_records(missing_ids, token)
                for r in bulk_data:
                    record_names[str(r["id"])] = r.get("name", "Unknown")
                    record_emails[str(r["id"])] = r.get("email", "")
            except Exception as exc:
                logger.debug(f"Bulk Core-API lead lookup skipped/failed: {exc}")

        return record_names, record_emails

    @staticmethod
    async def get_email(db: AsyncSession, email_id: UUID, client_id: UUID) -> Optional[EmailDraft]:
        result = await db.execute(
            select(EmailDraft).where(EmailDraft.id == email_id, EmailDraft.client_id == client_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def validate_email_content(subject: str, body: str) -> tuple[bool, str]:
        """
        Validates that the email draft has:
        1. A valid non-empty subject (not placeholder)
        2. A valid non-empty body (not placeholder)
        3. A personalized greeting/salutation at the start of the body
        4. A closing signature block at the end of the body
        """
        if not subject or not subject.strip():
            return False, "Subject is empty"
        
        clean_subj = subject.strip().lower()
        if clean_subj in ("no subject generated", "no subject", "subject line here"):
            return False, f"Subject contains placeholder: '{subject}'"
            
        if not body or not body.strip():
            return False, "Body is empty"
            
        clean_body = body.strip().lower()
        if clean_body in ("no body generated", "no body", "full email body here"):
            return False, f"Body contains placeholder: '{body}'"

        import re as _re
        # Guard against unresolved template/personalization placeholders (skip valid [Label](url) markdown links)
        stripped_for_placeholders = _re.sub(r"\[[^\]]+\]\(https?://[^\)]+\)", "", f"{subject}\n{body}")
        placeholder_match = _re.search(
            r"(\{\{[^}]+\}\}|\{\[ai:[^\]]+\]\}|\[(?:your|first|last|full|company|lead|sender|insert)[^\]]*\])",
            stripped_for_placeholders,
            flags=_re.IGNORECASE,
        )
        if placeholder_match:
            return False, f"Unresolved personalization placeholder detected: '{placeholder_match.group(0)}'"
            
        # Check for greeting/salutation at the start
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if not lines:
            return False, "Body is empty"
            
        first_line = lines[0].lower()
        greetings = ("hi", "hello", "dear", "hey", "greetings", "good morning", "good afternoon", "good evening")
        
        has_greeting = False
        for g in greetings:
            if first_line == g:
                has_greeting = True
                break
            if first_line.startswith(g) and len(first_line) > len(g) and first_line[len(g)] in (" ", ",", "!", ".", "-", ":"):
                has_greeting = True
                break
                
        if not has_greeting:
            return False, f"Greeting missing or invalid. First line starts with: '{lines[0][:30]}'"
            
        # Check for signature block towards the end (last 4 lines or last 300 characters)
        closings = (
            "best,", "best regards,", "regards,", "sincerely,", "thanks,", "thank you,",
            "warmly,", "cheers,", "warm regards,", "kind regards,",
            "best regards", "best", "regards", "sincerely", "thanks", "thank you",
            "warmly", "cheers", "warm regards", "kind regards"
        )
        has_closing = False
        
        last_lines = [line.lower() for line in lines[-4:]]
        for line in last_lines:
            for c in closings:
                if line == c:
                    has_closing = True
                    break
                if line.startswith(c) and len(line) > len(c) and line[len(c)] in (" ", ",", "!", ".", "-", ":"):
                    has_closing = True
                    break
            if has_closing:
                break
                
        if not has_closing:
            last_chunk = clean_body[-300:]
            for c in closings:
                idx = last_chunk.find(c)
                while idx != -1:
                    left_ok = (idx == 0 or last_chunk[idx - 1] in " \n\r\t.,!?-")
                    right_end = idx + len(c)
                    right_ok = (right_end == len(last_chunk) or last_chunk[right_end] in " \n\r\t.,!?-")
                    if left_ok and right_ok:
                        has_closing = True
                        break
                    idx = last_chunk.find(c, idx + 1)
                if has_closing:
                    break
                    
        if not has_closing:
            return False, "Signature block / closing remark missing (e.g. 'Best,', 'Best regards,')"
            
        return True, ""

    @staticmethod
    async def update_status(
        db: AsyncSession, email_id: UUID, client_id: UUID, new_status: str,
        token: str = None,
    ) -> EmailDraft:
        draft = await EmailService.get_email(db, email_id, client_id)
        if not draft:
            raise ValueError("Email draft not found")
        valid = {
            "draft": ["approved", "sent", "rejected"],
            "approved": ["sent", "draft", "bounced"],
            "sent": ["bounced"],
            "bounced": [],
            "rejected": ["approved", "draft"],
        }
        if new_status not in valid.get(draft.status, []):
            raise ValueError(f"Cannot transition from '{draft.status}' to '{new_status}'")

        if new_status == "approved":
            is_valid, err_reason = EmailService.validate_email_content(draft.subject, draft.body)
            if not is_valid:
                raise ValueError(f"Draft validation failed: {err_reason}")

        # When marking as sent, inject analytics tracking (pixel + link rewriting)
        if new_status == "sent" and draft.body:
            try:
                from app.analytics_client import analytics_client
                draft_tid = (
                    (draft.ai_metadata or {}).get("tracking_id")
                    if isinstance(draft.ai_metadata, dict) else None
                ) or (
                    (draft.context_snapshot or {}).get("tracking_id")
                    if isinstance(draft.context_snapshot, dict) else None
                )
                result = await analytics_client.prepare_email(
                    html_body=draft.body,
                    token=token or "",
                    record_id=str(draft.record_id) if draft.record_id else None,
                    project_id=str(draft.project_id) if draft.project_id else None,
                    tracking_id=draft_tid,
                    subject=draft.subject,
                )
                if result and result.get("modified_html"):
                    draft.body = result["modified_html"]
                    logger.info(f"Analytics tracking injected: pixel={result.get('pixel_id')}, links={result.get('links_rewritten', 0)}")
            except Exception as e:
                logger.warning(f"Analytics tracking injection failed (non-fatal): {e}")

        draft.status = new_status
        if new_status == "sent":
            draft.sent_at = datetime.now(timezone.utc)
        await db.flush()
        return draft

    @staticmethod
    async def delete_email(db: AsyncSession, email_id: UUID, client_id: UUID) -> bool:
        draft = await EmailService.get_email(db, email_id, client_id)
        if not draft:
            raise ValueError("Email draft not found")
        if draft.status == "sent":
            raise ValueError("Cannot delete sent emails")
        await db.delete(draft)
        await db.flush()
        return True

    @staticmethod
    async def _get_next_version(db: AsyncSession, record_id: UUID) -> int:
        result = await db.execute(
            select(func.coalesce(func.max(EmailDraft.version), 0)).where(EmailDraft.record_id == record_id)
        )
        return result.scalar() + 1

    @staticmethod
    async def _get_prior_emails(db: AsyncSession, record_id: UUID, max_count: int = 10) -> List[Dict]:
        result = await db.execute(
            select(EmailDraft).where(EmailDraft.record_id == record_id).order_by(EmailDraft.version.asc()).limit(max_count)
        )
        return [
            {"version": e.version, "email_type": e.email_type, "subject": e.subject, "body": e.body, "tone": e.tone, "status": e.status, "sent_at": e.sent_at.replace(tzinfo=timezone.utc).isoformat() if e.sent_at else None}
            for e in result.scalars().all()
        ]

    @staticmethod
    async def _build_followup_engagement_context(
        db: AsyncSession,
        record_id: UUID,
        client_id: UUID,
        lead_data: Dict[str, Any],
        neg_state: Optional[Dict[str, Any]] = None,
    ) -> tuple[str, List[str], str]:
        """Inspect prior open/click/re-engagement tracking state to give follow-up AI prompts a distinct trigger angle."""
        comp = (
            lead_data.get("company_name")
            or lead_data.get("company")
            or lead_data.get("column00")
            or "their team"
        )
        if isinstance(neg_state, dict):
            stage = neg_state.get("stage")
            if stage == "closure_pending":
                hint = (
                    f"ENGAGEMENT TRIGGER = SOFT NEGATIVE REPLY CLOSURE (Final 1-Time Note).\n"
                    f"The prospect at {comp} politely declined earlier. Write a brief, respectful 2-3 sentence closing follow-up:\n"
                    f"1. Thank them for letting you know and clearly state you won't bother them with any more follow-up emails.\n"
                    f"2. Share ONE single relevant resource link from our solutions for {comp} in case priorities ever change later.\n"
                    f"3. Do NOT ask for a meeting/call, do NOT include 'No Thanks', and never use em-dashes (—)."
                )
                return ("negative_closure", [], hint)

            if stage in ("reengaged_pending", "reengaged_drafted"):
                trigger = neg_state.get("trigger")
                if trigger == "click":
                    curl = str(neg_state.get("clicked_url") or "").strip()
                    clicked_list = [curl] if curl else []
                    url_note = f" ({curl})" if curl else ""
                    hint = (
                        f"ENGAGEMENT TRIGGER = RE-ENGAGED VIA LINK CLICK{url_note} AFTER EARLIER DECLINE.\n"
                        f"This prospect previously declined, then just explored our link{url_note}. "
                        f"Never mention tracking or say 'I saw you clicked' or bring up that they said no earlier. "
                        f"Open with a helpful operational insight tied directly to the solution on {curl or 'that page'} for {comp}, "
                        f"include that link naturally, and ask if a quick 15-minute walkthrough this week would help. Never use em-dashes (—)."
                    )
                    return ("reengaged_click", clicked_list, hint)
                if trigger == "reply":
                    rsnip = str(neg_state.get("reply_snippet") or "").strip()
                    hint = (
                        f"ENGAGEMENT TRIGGER = RE-ENGAGED VIA NEW POSITIVE REPLY.\n"
                        f"This prospect previously paused outreach, then just replied with renewed interest: '{rsnip}'. "
                        f"Write a warm, direct reply addressing their message for {comp}, include a single verified HTTPS link, and propose a brief 15-minute call. "
                        f"Do NOT include 'No Thanks' opt-out wording, and never use em-dashes (—)."
                    )
                    return ("reengaged_reply", [], hint)

        events = (await db.execute(
            select(EmailTrackingEvent)
            .where(
                EmailTrackingEvent.record_id == record_id,
                EmailTrackingEvent.client_id == client_id,
            )
            .order_by(EmailTrackingEvent.created_at.desc())
            .limit(30)
        )).scalars().all()

        ev_types = {e.event_type for e in events}
        clicked_urls: List[str] = []
        for e in events:
            if e.event_type == "click":
                edata = e.event_data if isinstance(e.event_data, dict) else {}
                u = str(
                    edata.get("link_url")
                    or edata.get("url")
                    or edata.get("target_url")
                    or edata.get("original_url")
                    or ""
                ).strip()
                if u and u not in clicked_urls:
                    clicked_urls.append(u)

        if "click" in ev_types:
            url_note = f" ({', '.join(clicked_urls[:2])})" if clicked_urls else ""
            hint = (
                f"ENGAGEMENT TRIGGER = LINK CLICKED{url_note} (High Intent).\n"
                f"Tailor this follow-up distinctly for a prospect who explored our link{url_note}: "
                f"do NOT use 'Thanks for taking a look' or 'following up on my earlier note' and never say 'I saw you clicked' or mention tracking. "
                f"Instead, open directly with a sharp operational observation or industry challenge tied to that clicked solution for {comp}. "
                f"Then in sentence 2 explain how that specific offering (<Product> ({clicked_urls[0] if clicked_urls else 'matched URL'})) enables concrete capabilities ideal for {comp}'s workflow, "
                f"and end with: 'Would a quick 15-minute walkthrough of <Offering> work for you and your team this week?' Never use em-dashes (—)."
            )
            return ("click", clicked_urls, hint)

        if "open" in ev_types:
            hint = (
                f"ENGAGEMENT TRIGGER = EMAIL OPENED (No Click Yet).\n"
                f"Tailor this follow-up distinctly for a prospect who viewed Email #1 without clicking: "
                f"never say 'I saw you opened', 'noticed you opened', or mention tracking. "
                f"Open warmly like 'Thanks for taking a look at our earlier note, I wanted to follow up with a more specific angle on how we could support {comp}'s operations.' "
                f"Then go beyond Email #1 by detailing concrete custom operational tools or capabilities we build for {comp}'s industry (e.g. portals, dashboards, automation) ending with 'See our work here: <matched URL>', "
                f"and end with: 'Would a quick 15-minute overview this week work for you and your team?' Never use em-dashes (—)."
            )
            return ("open", [], hint)

        hint = (
            f"ENGAGEMENT TRIGGER = UNOPENED (Buried in Inbox).\n"
            f"Tailor this follow-up distinctly for a prospect who did not open Email #1: "
            f"write a noticeably fresh, curiosity-driven short subject line (without Re:), "
            f"open with a brief low-friction bump noting our earlier email may have been buried in a busy inbox, give one concise tailored value hook "
            f"for {comp} with our matched custom-tailored solution URL, and end with: 'Would a quick 15-minute overview this week work for you and your team?' Never use em-dashes (—)."
        )
        return ("unopened", [], hint)
