# GTMR Email Service — UI Control Center

Lightweight, zero-build web UI inside `ui/` connected to all GTMR Email Service API endpoints.

## Tabs
1. **Overview & Stats** — Health check, aggregate stats, queue counters, timezone-aware `day-stats`, `range-stats`, and `day-emails`.
2. **Emails & AI Gen** — Generate AI drafts, list/filter drafts, inspect metadata/tracking, edit subject/body, approve/reject/send, regenerate (sync & async polling), delete.
3. **Senders & Rotation** — Create/edit/delete SMTP/IMAP senders, auto-detect provider presets, verify credentials, test SMTP/IMAP, check DNS (SPF/DKIM/DMARC/MX), assign/unassign campaign senders, view rotation stats.
4. **Warmup (P2P)** — Start/pause/resume warmup, configure strategy/limits/reply rate, inspect live stats & schedules, view `warm_up_logs`, trigger test dispatch/IMAP rescue/day advance.
5. **Templates** — Create/edit/toggle/delete templates, discover campaign `{{variables}}`, run static & AI previews, copy templates across campaigns.
6. **Documents** — Upload attachments, edit/download/delete, test `ai-select` relevance matching.
7. **Policy & Guardrails** — Edit campaign/org policy JSON, apply presets, copy policies, manage suppressions, inspect domain health snapshots.
8. **Queues & Jobs** — Start/stop/scan/clear generation queue, sweep approve queue, start/stop/scan send queue, pause/resume client sending, inspect & retry failed send jobs.
9. **Tracking Tester** — Test open pixel, click redirect, internal tracking event ingestion, and visitor location logging.

## How to Run
1. Start the FastAPI backend (default port `8001`):
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload
   ```
2. Serve the `ui/` folder (from project root):
   ```bash
   python -m http.server 3000 --directory ui
   ```
3. Open `http://localhost:3000` in your browser, paste a valid JWT Bearer token in the top bar, and click **Connect**.
