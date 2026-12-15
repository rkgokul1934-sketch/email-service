"""
Seed all 5 email template decks into gtmr_email_dev.db
Using the correct variable names from VARIABLE_GROUPS in TemplateEditor.jsx.
Run: python3 seed_all_templates.py
"""
import uuid, json
from datetime import datetime, timezone
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

DB_URL = "postgresql+asyncpg://gtmr:gtmr_secret@127.0.0.1:5432/email_db_dev"
CLIENT_ID = "88f3135e-12db-40d4-9a50-2fd45bcb2d0f"
USER_ID   = "ba78736a-47be-4a10-8c22-c7883b1921bb"
now = datetime.now(timezone.utc)

def t(name, description, email_type, subject, body, tone, variables):
    return (str(uuid.uuid4()), CLIENT_ID, None, name, description, email_type,
            subject, body, tone, json.dumps(variables), True, True, USER_ID, now, now)

templates = [
    # ── 1. COLD OUTREACH (4 variants) ──────────────────────────────────────
    t("Cold — Pain-Led (Problem First)",
      "Opens by naming a specific operational pain. Best for B2B SaaS companies with visible growth signals.",
      "cold_outreach",
      "{[ai: write a compelling subject hook]} — {{company_name}}",
      "{{greeting}}\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\nI noticed {{company_name}} is scaling fast — that usually means outreach becomes the bottleneck.\n\n{[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}\n{{sender_title}} | {{sender_company}}",
      "professional",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_title", "sender_company"]),

    t("Cold — Insight-Led (Research Signal)",
      "Leads with a specific insight about the company (hiring, funding, product launch). For high-value accounts where custom research pays off.",
      "cold_outreach",
      "Quick thought on {{company_name}}'s direction",
      "{{greeting}}\n\n{[ai: write a 1-sentence intro about {{sender_first_name}}]}\n\nI came across {{company_name}} and noticed you're scaling the {{industry}} side — impressive trajectory.\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}",
      "consultative",
      ["recipient_first_name", "company_name", "industry", "sender_first_name"]),

    t("Cold — Ultra Short (5-Line Max)",
      "Extremely brief cold email under 60 words. For busy C-suite recipients. No fluff, just one sharp hook and a low-commitment ask.",
      "cold_outreach",
      "{[ai: write a compelling subject hook]}",
      "{{greeting}}\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\nWorth a 10-min call {{follow_up_day}}?\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "follow_up_day", "sender_first_name"]),

    t("Cold — Value Proposition (Domain Specific)",
      "Focuses directly on the unique value proposition regarding domain expertise. Useful for highly technical or specialized domains.",
      "cold_outreach",
      "Improving {{company_name}}'s technical operations",
      "{{greeting}}\n\n{[ai: write a 1-sentence intro focusing on domain expertise]}\n\nI've seen many companies in your space struggle with bridging the gap between product and go-to-market.\n\n{[ai: write a specific value proposition focusing on the domain]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{{sender_first_name}}",
      "professional",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    # ── 2. FOLLOW-UP (4 variants) ───────────────────────────────────────────
    t("Follow-Up — Friendly Bump",
      "Warm, non-pushy follow-up sent 3-5 days after first email with no reply. Adds a small new value nugget.",
      "follow_up",
      "Re: {{company_name}} — quick follow-up",
      "{{greeting}}\n\nJust wanted to make sure this didn't get buried!\n\n{[ai: write a brief, friendly follow-up reference]}\n\nHappy to keep it short — {[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    t("Follow-Up — Value Add (New Insight)",
      "Follow-up that brings something genuinely new — a relevant insight. For mid-funnel leads who opened but didn't reply.",
      "follow_up",
      "One more thing on {{company_name}}",
      "{{greeting}}\n\nFollowing up from my last note — I wanted to share one more thought.\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{{sender_first_name}}\n{{sender_title}}",
      "professional",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_title"]),

    t("Follow-Up — Break-Up (Last Attempt)",
      "Final follow-up. Honest respectful break-up email. Leaves door open without being pushy. Highest reply rate when positioned correctly.",
      "follow_up",
      "Closing the loop on {{company_name}}",
      "{{greeting}}\n\nI've reached out a couple of times — don't want to clog your inbox!\n\nI'll take this as not the right time. But if anything changes at {{company_name}}, I'm here.\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    t("Follow-Up — Resource Share",
      "Provides a specific resource, case study, or whitepaper related to their domain. Adds value without explicitly asking for a meeting.",
      "follow_up",
      "Resource for {{company_name}}'s team",
      "{{greeting}}\n\nI was looking into {{company_name}} again and realized this recent case study we published might be highly relevant to your current focus.\n\n{[ai: write a 1-sentence summary of a relevant resource or case study]}\n\nLet me know if you'd like me to send over the full PDF.\n\nBest,\n{{sender_first_name}}",
      "consultative",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    # ── 3. RE-ENGAGEMENT (4 variants) ──────────────────────────────────────
    t("Re-Engagement — Value Refresh (30+ days)",
      "For leads that went cold 30+ days ago. Rekindles interest by showing what's new. Does not reference the silence explicitly.",
      "re_engagement",
      "Things have changed at {{sender_company}}",
      "{{greeting}}\n\n{[ai: acknowledge the time gap warmly]}\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}\n{{sender_title}} | {{sender_company}}",
      "friendly",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_title", "sender_company"]),

    t("Re-Engagement — Direct Check-In",
      "Simple direct check-in for leads that previously showed interest but went silent. Short, honest, human tone.",
      "re_engagement",
      "Still on your radar?",
      "{{greeting}}\n\nIt's been a while — wanted to check in on {{company_name}}.\n\nIs this still something worth exploring?\n\nHappy either way — just didn't want to disappear!\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    t("Re-Engagement — Recent Win",
      "Highlights a recent big win or milestone achieved by your company to spark renewed interest from old leads.",
      "re_engagement",
      "Quick update since we last spoke",
      "{{greeting}}\n\nIt's been a few months, but I wanted to reach out because we recently crossed a major milestone that I thought you'd find interesting.\n\n{[ai: describe a recent company win or product launch]}\n\nIs solving this still a priority for {{company_name}} right now?\n\n{{sender_first_name}}",
      "professional",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    t("Re-Engagement — Simple Query",
      "A 1-sentence re-engagement email asking if they are still prioritizing a specific domain challenge.",
      "re_engagement",
      "Quick question",
      "{{greeting}}\n\nAre you still looking into solutions for {{industry}} operations at {{company_name}}?\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "industry", "sender_first_name"]),

    # ── 4. INTRO (4 variants) ───────────────────────────────────────────────
    t("Intro — Founder to Founder",
      "Peer-level intro email from a founder. Emphasizes mutual respect and shared challenges. Best for startup-to-startup outreach.",
      "intro",
      "Fellow founder — quick note",
      "{{greeting}}\n\n{[ai: write a 1-sentence intro about {{sender_first_name}}]}\n\nBuilding at {{sender_company}} — I know firsthand how hard it is to stay focused on the right things.\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\nEven a 15-min Zoom would be worth it — {[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}\nFounder, {{sender_company}}",
      "casual",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_company"]),

    t("Intro — Warm Professional Introduction",
      "Professional intro email that creates immediate credibility. Positions sender as a referral or trusted voice. High open and reply rates.",
      "intro",
      "Introduction — {{sender_first_name}} from {{sender_company}}",
      "{{greeting}}\n\n{[ai: write a 1-sentence intro about {{sender_first_name}}]}\n\nI've been following {{company_name}}'s work and believe there's a natural fit.\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}\n{{sender_title}} | {{sender_company}}\n{{sender_email}}",
      "professional",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_title", "sender_company", "sender_email"]),

    t("Intro — Mutual Connection",
      "Leverages a mutual connection or shared network to establish immediate trust. Works well when you have a common investor or partner.",
      "intro",
      "Connecting via our network",
      "{{greeting}}\n\nI noticed we share some mutual connections in the {{industry}} space. {[ai: mention the value of a strong network]}\n\nAt {{sender_company}}, we help teams like {{company_name}} streamline their workflow.\n\n{[ai: write a soft, low-friction CTA]}\n\n{{sender_first_name}}",
      "friendly",
      ["recipient_first_name", "company_name", "industry", "sender_first_name", "sender_company"]),

    t("Intro — Shared Audience",
      "Highlights that both companies serve a similar domain or audience, opening the door for partnership or synergy.",
      "intro",
      "Synergy between {{company_name}} & {{sender_company}}",
      "{{greeting}}\n\nI've been admiring {{company_name}}'s approach to the market. It looks like we serve a very similar audience.\n\n{[ai: suggest a potential synergy or mutual benefit]}\n\nWould you be open to an introductory chat next week?\n\n{{sender_first_name}}\n{{sender_company}}",
      "consultative",
      ["recipient_first_name", "company_name", "sender_first_name", "sender_company"]),

    # ── 5. CUSTOM (4 variants) ──────────────────────────────────────────────
    t("Custom — Short & Direct (Under 80 Words)",
      "Ultra-concise email for decision-makers with no time. One clear hook, one ask, no pleasantries. Use when brevity signals confidence.",
      "custom",
      "{[ai: write a compelling subject hook]}",
      "{{greeting}}\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "sender_first_name"]),

    t("Custom — Event / Location Trigger",
      "Triggered by a specific event (conference, meetup, product launch). Highly contextual and timely. Best deployed within 48 hours of the trigger.",
      "custom",
      "After {{met_at_event}} — quick follow-up",
      "{{greeting}}\n\nReally enjoyed connecting at {{met_at_event}} — great energy!\n\n{[ai: write a brief, friendly follow-up reference]}\n\n{[ai: write 1-2 sentence value proposition for {{company_name}}]}\n\n{[ai: write a soft, low-friction CTA]}\n\n{[ai: write a warm, brief closing line]}\n\n{{sender_first_name}}\n{{sender_title}} | {{sender_company}}",
      "friendly",
      ["recipient_first_name", "company_name", "met_at_event", "sender_first_name", "sender_title", "sender_company"]),

    t("Custom — Local Area",
      "Custom outreach based on the recipient's geographic location or local domain presence. Adds a personal, close-to-home touch.",
      "custom",
      "Connecting with local {{industry}} leaders",
      "{{greeting}}\n\nAs someone also operating in the area, I've been following what {{company_name}} is building.\n\n{[ai: write a 1-sentence value proposition tailored to local domain presence]}\n\nIf you're ever around for a coffee, I'd love to swap notes.\n\n{{sender_first_name}}",
      "casual",
      ["recipient_first_name", "company_name", "industry", "sender_first_name"]),

    t("Custom — Seasonal Push",
      "Contextualized around a specific season, quarter-end, or fiscal domain milestone.",
      "custom",
      "Preparing {{company_name}} for Q4",
      "{{greeting}}\n\nAs we head into the end of the year, I know {{industry}} companies are finalizing their Q4 push.\n\n{[ai: write a 1-sentence value proposition about end-of-year efficiency]}\n\n{[ai: write a soft, low-friction CTA]}\n\nBest,\n{{sender_first_name}}",
      "professional",
      ["recipient_first_name", "company_name", "industry", "sender_first_name"]),
]

async def seed():
    engine = create_async_engine(DB_URL, echo=False)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM email_templates"))
        for t in templates:
            await conn.execute(text("""
                INSERT INTO email_templates (id, client_id, project_id, name, description, email_type, subject, body, tone, variables, is_active, is_preset, created_by, created_at, updated_at)
                VALUES (:id, :client_id, :project_id, :name, :description, :email_type, :subject, :body, :tone, CAST(:variables AS JSONB), :is_active, :is_preset, :created_by, :created_at, :updated_at)
            """), {
                "id": uuid.UUID(t[0]), "client_id": uuid.UUID(t[1]), "project_id": uuid.UUID(t[2]) if t[2] else None, 
                "name": t[3], "description": t[4], "email_type": t[5],
                "subject": t[6], "body": t[7], "tone": t[8], "variables": t[9], "is_active": t[10], "is_preset": t[11],
                "created_by": uuid.UUID(t[12]) if t[12] else None, "created_at": t[13], "updated_at": t[14]
            })

asyncio.run(seed())

by_type = {}
for tmpl in templates:
    by_type.setdefault(tmpl[5], []).append(tmpl[3])

print(f"\n✅ Seeded {len(templates)} templates across {len(by_type)} decks:\n")
for etype, names in by_type.items():
    print(f"  📁 {etype} ({len(names)} templates):")
    for n in names:
        print(f"     • {n}")
print("\nDone!")
