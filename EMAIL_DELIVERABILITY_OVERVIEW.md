# Email Deliverability & Anti-Spam Protection Guide

Keeping outreach emails out of the Spam folder requires more than writing good copy. Modern inbox providers (such as Gmail, Microsoft Outlook, and Yahoo) evaluate **what you write**, **who you send to**, **how your domain is configured**, and **how recipients respond**.

Our email platform protects your sender reputation automatically through **six integrated protection layers** that work together before, during, and after every send.

---

## 1. Pre-Send Content & Spam Risk Review
Before any email is approved or sent, it is automatically scanned for patterns that commonly trigger spam filters:
- **Subject Line & Formatting Checks:** Flags overly long subjects, excessive capital letters, repeated exclamation marks, or misleading `Re:` / `Fwd:` prefixes on first-touch emails.
- **High-Risk Phrase Detection:** Scans for aggressive promotional language (e.g., *"act now"*, *"100% free"*, *"guaranteed"*) as well as any custom blocked words configured for your campaign.
- **Link & Image Hygiene:** Counts every link and image in the final formatted email, flags shortened or mismatched URLs, and enforces your campaign's maximum link and image limits.
- **Automatic Quality Gate:** Assigns a clear spam risk score (`Low`, `Medium`, or `High`). Emails above your threshold are held or automatically rewritten before they ever leave your mailbox.

---

## 2. One-Click Unsubscribe & Sender Compliance
Making it effortless for uninterested recipients to opt out prevents them from clicking **"Report Spam"**, which is one of the fastest ways to damage domain reputation:
- **Inbox-Native Unsubscribe Button:** Every outgoing email includes standard one-click unsubscribe headers required by Gmail and Yahoo, allowing mail apps to display a built-in **Unsubscribe** option at the top of the message.
- **Optional Footer Link:** Campaigns can include a clean opt-out link at the bottom of both HTML and plain-text emails (or turn the footer off for smaller, 1-to-1 outreach).
- **Instant Suppression:** When someone unsubscribes, they are immediately added to your suppression list so future follow-ups and campaigns skip them automatically.

---

## 3. Domain Authentication & Blacklist Monitoring
Inbox providers only trust senders whose domain identity is properly verified and clean:
- **Authentication Checks (SPF, DKIM, DMARC, MX):** Verifies that your sending domains are properly authorized to send mail and configured to prevent spoofing.
- **Blacklist Monitoring:** Checks your sending domains and mail servers against major public spam blacklists on an ongoing schedule and on demand.
- **Automatic Safety Pause:** Tracks 24-hour bounce and complaint rates per mailbox. If a mailbox exceeds safe limits or appears on a blacklist, sending from that mailbox is paused automatically with a cooldown period so a single issue cannot harm the rest of your accounts.

---

## 4. Pre-Send Recipient Verification (Bounce Prevention)
Sending to invalid or dead email addresses causes hard bounces, which signal poor list quality to spam filters:
- **Format & Typo Filtering:** Catches malformed addresses before any email is generated or queued.
- **Disposable & Trap Filtering:** Automatically skips temporary/throwaway email domains and non-human addresses (such as `noreply@` or `mailer-daemon@`), with an option to also skip generic role addresses (like `info@` or `sales@`).
- **Mail Server Verification:** Checks whether the recipient's domain has active mail servers (MX records) capable of receiving email, caching results for fast performance. Undeliverable addresses are skipped and suppressed before wasting outreach credits.

---

## 5. Primary-Inbox Delivery Mode & Delayed Bounce Tracking
Beyond basic checks, the platform adapts to how modern email filters classify automated outreach:
- **Plain-Text Cold Outreach Mode:** Allows campaigns to send pure plain-text emails with zero HTML formatting, tracking pixels, or link wrappers—maximizing placement in the recipient's **Primary** inbox rather than Promotions.
- **Tracking Domain Alignment:** Checks that tracking links and open pixels use a domain matching your sender domain, with the option to automatically disable tracking if a domain mismatch is detected.
- **Delayed Bounce Detection:** Some receiving servers accept an email first and send a bounce notification minutes later. The platform monitors connected inboxes for delayed delivery-failure notices, marks those deliveries as bounced, and adds those contacts to your suppression list automatically.
- **Inbox Placement Tracking:** Monitors how often messages land in the Inbox versus Spam during warmup so you can spot deliverability drops early.

---

## 6. Simple Campaign Controls & Live Visibility
All of these protections are managed directly from your campaign dashboard—no manual configuration scripts required:
- **One-Screen Deliverability Controls:** Easily toggle spam scoring, unsubscribe links, DNS/blacklist enforcement, recipient verification, plain-text mode, and custom tracking domains per campaign or across your organization.
- **Readiness & Health Dashboard:** View active verified mailboxes, domain authentication results, blacklist status, inbox placement percentages, and suppressed recipient counts at a glance.
