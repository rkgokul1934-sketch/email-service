"""Lead Website Analyzer — inspects look, UX behavior, and business needs for tailored outreach."""
import asyncio
from datetime import datetime, timezone, timedelta
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_provider import bedrock_ai
from app.models.local_lead import LocalLead
from app.services.soul_service import (
    _PageExtractor,
    _fetch_page,
    discover_and_crawl_pages,
    validate_public_url,
)

logger = logging.getLogger(__name__)

_FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "hotmail.com",
    "outlook.com", "live.com", "msn.com", "icloud.com", "me.com", "aol.com",
    "proton.me", "protonmail.com", "zoho.com", "yandex.com", "mail.com",
}
_SOCIAL_OR_MAP_DOMAINS = (
    "google.com/maps", "goo.gl/maps", "facebook.com", "instagram.com",
    "linkedin.com", "twitter.com", "x.com", "youtube.com", "tiktok.com",
)
_AUDIT_TTL_DAYS = 14
_AUDIT_CRAWLER_VERSION = 2
_PLAYWRIGHT_SEM = asyncio.Semaphore(1)


def resolve_lead_website_url(lead_data: Optional[Dict[str, Any]]) -> str:
    """Resolve the best public website URL from lead fields or business email domain."""
    data = lead_data or {}
    for key in ("website", "website_url", "company_website", "url", "domain", "site"):
        raw = str(data.get(key) or "").strip()
        if not raw or raw.lower() in {"n/a", "na", "none", "-", "null"}:
            continue
        low = raw.lower()
        if any(bad in low for bad in _SOCIAL_OR_MAP_DOMAINS):
            continue
        return raw if re.match(r"^https?://", raw, re.IGNORECASE) else f"https://{raw}"

    email = str(data.get("email") or data.get("Email") or "").strip().lower()
    if "@" in email:
        domain = email.split("@", 1)[1].strip()
        if domain and "." in domain and domain not in _FREE_EMAIL_DOMAINS:
            return f"https://{domain}"
    return ""


async def _inspect_with_playwright(url: str) -> Optional[Dict[str, Any]]:
    """Render target URL in headless Chromium (desktop + mobile) to inspect look & UX behavior."""
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return None

    async with _PLAYWRIGHT_SEM:
        async with async_playwright() as p:
            browser = None
            try:
                browser = await p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    ignore_https_errors=False,
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
                )
                page = await context.new_page()
                js_errors: List[str] = []
                page.on("pageerror", lambda err: js_errors.append(str(err)[:160]))

                start = asyncio.get_running_loop().time()
                timed_out = False
                response = None
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    try:
                        await page.wait_for_load_state("load", timeout=6000)
                    except Exception:
                        pass
                except Exception as nav_exc:
                    if "timeout" in str(nav_exc).lower():
                        timed_out = True
                    else:
                        raise
                load_ms = int((asyncio.get_running_loop().time() - start) * 1000)

                status_code = response.status if response else (200 if timed_out else 0)
                final_url = page.url or url
                try:
                    html_content = await page.content()
                except Exception:
                    html_content = ""

                desktop_metrics = await page.evaluate("""() => {
                    const imgs = Array.from(document.querySelectorAll('img'));
                    const brokenImages = imgs.filter(img => img.complete && img.naturalWidth === 0).length;
                    const nonLazyImages = imgs.filter(img => (img.getAttribute('loading') || '').toLowerCase() !== 'lazy').length;
                    const h1Els = Array.from(document.querySelectorAll('h1'));
                    const h1 = (h1Els[0]?.innerText || '').trim();
                    const h1SizePx = h1Els[0] ? Math.round(parseFloat(getComputedStyle(h1Els[0]).fontSize || '0')) : 0;
                    const bodyFontPx = document.body ? Math.round(parseFloat(getComputedStyle(document.body).fontSize || '16')) : 16;
                    const viewportMeta = document.querySelector('meta[name="viewport"]')?.getAttribute('content') || '';
                    const text = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
                    const wordCount = text ? text.split(' ').length : 0;
                    const hasForm = document.querySelectorAll('form').length > 0;
                    const ctaPattern = /(contact|book|schedule|demo|quote|consult|call|whatsapp|get started|enquir|inquir)/i;
                    const links = Array.from(document.querySelectorAll('a, button'));
                    const hasCta = hasForm || links.some(el => {
                        const href = (el.getAttribute('href') || '').toLowerCase();
                        const label = (el.innerText || el.getAttribute('aria-label') || '').trim();
                        return href.startsWith('tel:') || href.includes('wa.me') || href.startsWith('mailto:') || ctaPattern.test(label) || ctaPattern.test(href);
                    });
                    const hasNav = document.querySelectorAll('nav, header').length > 0;
                    const hasFooter = document.querySelectorAll('footer').length > 0;
                    const navLinksCount = document.querySelectorAll('header a, nav a').length;
                    const legacyLayoutCount = document.querySelectorAll('table table, center, font, marquee').length;
                    const fontFamilies = new Set();
                    for (const el of Array.from(document.querySelectorAll('body, h1, h2, p, a')).slice(0, 40)) {
                        const ff = (getComputedStyle(el).fontFamily || '').split(',')[0].trim().replace(/['"]/g, '');
                        if (ff) fontFamilies.add(ff.toLowerCase());
                    }
                    const headScripts = Array.from(document.querySelectorAll('head script[src]'));
                    const renderBlockingScripts = headScripts.filter(s => !s.hasAttribute('async') && !s.hasAttribute('defer') && s.getAttribute('type') !== 'module').length;
                    const stylesheets = document.querySelectorAll('link[rel="stylesheet"]').length;

                    let ttfbMs = null;
                    let domContentLoadedMs = null;
                    let perfLoadMs = null;
                    const nav = performance.getEntriesByType('navigation')[0];
                    if (nav) {
                        if (nav.responseStart > 0) ttfbMs = Math.round(nav.responseStart);
                        if (nav.domContentLoadedEventEnd > 0) domContentLoadedMs = Math.round(nav.domContentLoadedEventEnd);
                        if (nav.loadEventEnd > 0) perfLoadMs = Math.round(nav.loadEventEnd);
                    }
                    const resources = performance.getEntriesByType('resource') || [];
                    let totalBytes = 0;
                    let largeResources = 0;
                    for (const r of resources) {
                        const sz = r.transferSize || r.encodedBodySize || 0;
                        totalBytes += sz;
                        if (sz > 500 * 1024) largeResources += 1;
                    }

                    return {
                        brokenImages,
                        nonLazyImages,
                        totalImages: imgs.length,
                        h1: h1.slice(0, 180),
                        h1Count: h1Els.length,
                        h1SizePx,
                        bodyFontPx,
                        fontFamilyCount: fontFamilies.size,
                        hasViewportMeta: !!viewportMeta,
                        wordCount,
                        hasForm,
                        hasCta,
                        hasNav,
                        hasFooter,
                        navLinksCount,
                        legacyLayoutCount,
                        renderBlockingScripts,
                        stylesheets,
                        ttfbMs,
                        domContentLoadedMs,
                        perfLoadMs,
                        resourceCount: resources.length,
                        totalTransferKb: Math.round(totalBytes / 1024),
                        largeResourcesCount: largeResources,
                        desktopOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 4,
                    };
                }""")

                await page.set_viewport_size({"width": 390, "height": 844})
                await page.wait_for_timeout(250)
                mobile_overflow = await page.evaluate(
                    "() => document.documentElement.scrollWidth > document.documentElement.clientWidth + 4"
                )

                measured_load_ms = desktop_metrics.get("perfLoadMs") or load_ms
                return {
                    "method": "playwright",
                    "timed_out": timed_out,
                    "status_code": status_code,
                    "final_url": final_url,
                    "is_https": final_url.lower().startswith("https://"),
                    "load_ms": measured_load_ms,
                    "js_errors_count": len(js_errors),
                    "mobile_overflow": bool(mobile_overflow),
                    **desktop_metrics,
                    "html": html_content[:650_000],
                }
            except Exception as exc:
                logger.warning(f"Playwright inspection failed for {url}: {exc}")
                return {"method": "playwright_error", "error": str(exc)[:240], "final_url": url}
            finally:
                if browser:
                    try:
                        await browser.close()
                    except Exception:
                        pass


def _score_telemetry(
    url: str,
    telemetry: Dict[str, Any],
    parsed_home: Optional[Dict[str, Any]],
) -> Tuple[int, int, List[str], List[str]]:
    """Compute (overall_score, performance_score, issues, suggested_fixes) from real metrics."""
    if not url:
        return (
            20,
            0,
            ["No dedicated company website found or linked on the lead profile"],
            ["Build a fast, mobile-responsive HTTPS website with clear service pages and enquiry capture"],
        )

    if telemetry.get("method") == "playwright_error" and not parsed_home:
        return (
            25,
            15,
            [f"Website failed to load cleanly ({telemetry.get('error', 'connection/SSL timeout')[:100]})"],
            ["Fix server uptime/timeout issues, configure SSL/HTTPS, and optimize hosting response times"],
        )

    status_code = telemetry.get("status_code", 200 if parsed_home else 0)
    if status_code >= 400 or (status_code == 0 and not parsed_home):
        return (
            25,
            15,
            [f"Website returned HTTP {status_code or 'unreachable'} error"],
            ["Resolve server HTTP errors and restore clean uptime monitoring"],
        )

    score = 100
    perf_score = 100
    issues: List[str] = []
    fixes: List[str] = []
    final_url = telemetry.get("final_url") or (parsed_home or {}).get("url") or url

    def _add(issue: str, fix: str, overall_pen: int, perf_pen: int = 0):
        nonlocal score, perf_score
        score -= overall_pen
        perf_score -= perf_pen
        issues.append(issue)
        fixes.append(fix)

    if not final_url.lower().startswith("https://"):
        _add(
            "Website runs over unencrypted HTTP instead of HTTPS (triggers browser security warnings)",
            "Install an SSL/TLS certificate and enforce automatic HTTP-to-HTTPS redirects across all pages",
            18,
            0,
        )

    load_ms = telemetry.get("load_ms") or telemetry.get("fetch_ms") or 0
    if telemetry.get("timed_out") or load_ms >= 8000:
        sec = round(load_ms / 1000, 1) if load_ms else 20.0
        _add(
            f"Very slow webpage load performance ({sec}s{' — timed out before full load' if telemetry.get('timed_out') else ''})",
            "Optimize server response time, enable CDN/page caching, compress heavy media, and defer blocking scripts",
            25,
            35,
        )
    elif load_ms >= 4000:
        _add(
            f"Slow initial page load time ({round(load_ms / 1000, 1)}s) hurting user experience and SEO",
            "Minify CSS/JS, enable server compression (Brotli/Gzip), and cache static assets via a CDN",
            15,
            22,
        )
    elif load_ms >= 2500:
        _add(
            f"Moderate load delay ({round(load_ms / 1000, 1)}s) above fast web benchmark (<2.5s)",
            "Preload critical assets and reduce blocking third-party scripts to speed up first paint",
            6,
            10,
        )

    ttfb_ms = telemetry.get("ttfbMs") or 0
    if ttfb_ms > 1200:
        _add(
            f"High server response latency (TTFB {ttfb_ms}ms)",
            "Add full-page caching, optimize backend queries, or upgrade origin hosting/CDN edge caching",
            8,
            15,
        )

    if telemetry.get("method") == "playwright":
        total_kb = int(telemetry.get("totalTransferKb") or 0)
        res_cnt = int(telemetry.get("resourceCount") or 0)
        total_imgs = int(telemetry.get("totalImages") or 0)
        blocking_js = int(telemetry.get("renderBlockingScripts") or 0)
        large_res = int(telemetry.get("largeResourcesCount") or 0)

        if total_kb > 3000 or res_cnt > 80 or total_imgs > 40:
            mb = round(total_kb / 1024, 1)
            detail_parts = []
            if total_imgs > 40:
                detail_parts.append(f"{total_imgs} images")
            if res_cnt > 80:
                detail_parts.append(f"{res_cnt} network requests")
            if total_kb > 3000:
                detail_parts.append(f"{mb} MB payload")
            _add(
                f"Heavy webpage weight ({', '.join(detail_parts)}) degrades page performance",
                "Convert images to WebP/AVIF, enable lazy loading on offscreen images, and trim unused libraries",
                14,
                20,
            )
        if blocking_js > 4:
            _add(
                f"{blocking_js} render-blocking scripts in <head> delay above-the-fold rendering",
                "Move non-critical scripts out of <head> or add defer/async attributes",
                8,
                12,
            )
        if large_res > 0:
            _add(
                f"{large_res} oversized asset(s) (>500 KB each) slowing page downloads",
                "Compress large images/bundles and split JavaScript into smaller lazy-loaded chunks",
                6,
                10,
            )
        if not telemetry.get("hasViewportMeta", True):
            _add(
                "Missing mobile viewport meta tag so layout does not scale cleanly on phones",
                "Add a responsive viewport meta tag and fix mobile CSS breakpoints",
                14,
                0,
            )
        if telemetry.get("mobile_overflow"):
            _add(
                "Mobile layout overflows horizontally on 390px phone screens",
                "Fix overflowing CSS containers/widths for clean mobile responsiveness",
                14,
                0,
            )
        broken = int(telemetry.get("brokenImages") or 0)
        if broken > 0:
            _add(
                f"{broken} broken image asset(s) failed to load",
                "Repair or replace broken media links and add fallback handling",
                min(15, broken * 5),
                5,
            )
        js_errs = int(telemetry.get("js_errors_count") or 0)
        if js_errs > 0:
            _add(
                f"{js_errs} client-side JavaScript runtime error(s) detected on page load",
                "Fix failing frontend scripts to prevent interactive widgets/forms from breaking",
                min(12, js_errs * 4),
                5,
            )
        if not telemetry.get("hasCta", True):
            _add(
                "No clear enquiry form, booking CTA, or conversion path visible",
                "Add an above-the-fold CTA button and streamlined enquiry/quote form",
                10,
                0,
            )
        words = int(telemetry.get("wordCount") or 0)
        if words < 60:
            _add(
                "Very thin visible homepage copy (under 60 words)",
                "Add clear service positioning, proof points, and structured headings",
                12,
                0,
            )
    elif parsed_home:
        text_words = len((parsed_home.get("text") or "").split())
        if text_words < 60:
            _add(
                "Sparse homepage content or heavy client-only rendering",
                "Improve server-rendered/SEO content visibility and initial load structure",
                12,
                10,
            )

    title = (parsed_home or {}).get("title", "")
    desc = (parsed_home or {}).get("description", "")
    h1 = telemetry.get("h1") or ((parsed_home or {}).get("headings") or [""])[0]
    if telemetry.get("method") == "playwright":
        has_h1_count = "h1Count" in telemetry
        h1_count = int(telemetry.get("h1Count") or 0) if has_h1_count else (1 if h1 else 0)
        h1_px = int(telemetry.get("h1SizePx") or 0)
        body_px = int(telemetry.get("bodyFontPx") or 16)
        font_cnt = int(telemetry.get("fontFamilyCount") or 0)
        nav_links = int(telemetry.get("navLinksCount") or 0)
        legacy_cnt = int(telemetry.get("legacyLayoutCount") or 0)

        if h1_count == 0 or (h1_px and h1_px < 22):
            _add(
                "Weak above-the-fold headline hierarchy (missing or undersized H1 styling)",
                "Redesign the hero section with a clear H1 value proposition and strong visual hierarchy",
                8,
                0,
            )
        if body_px and body_px < 13:
            _add(
                f"Small body typography ({body_px}px) reduces readability on desktop and mobile",
                "Modernize typography scale (15-16px+ body font) and spacing for cleaner readability",
                6,
                0,
            )
        if nav_links > 16 or not telemetry.get("hasNav", True):
            _add(
                "Cluttered or unstructured navigation menu (" + (f"{nav_links} nav links" if nav_links > 16 else "missing header navigation") + ")",
                "Streamline top-level navigation and group offerings into a clean UX hierarchy",
                7,
                0,
            )
        if font_cnt > 4 or legacy_cnt > 0:
            _add(
                "Inconsistent visual styling or dated HTML layout patterns",
                "Refresh UI with a cohesive component library and responsive modern grid architecture",
                8,
                0,
            )
        if not telemetry.get("hasFooter", True):
            _add(
                "Missing structured footer with trust, contact, and secondary navigation links",
                "Add a clean structured footer with quick links, trust signals, and contact options",
                5,
                0,
            )

    if not title or not desc or not h1:
        missing_parts = [p for p, ok in (("page title", title), ("meta description", desc), ("H1 headline", h1)) if not ok]
        _add(
            f"Missing basic SEO & headline structure ({', '.join(missing_parts)})",
            f"Add clear, keyword-relevant {', '.join(missing_parts)} for better search visibility",
            8,
            0,
        )

    return max(0, min(100, score)), max(0, min(100, perf_score)), issues, fixes


_SPEED_ISSUE_KEYWORDS = (
    "load", "ttfb", "latency", "payload", "render-blocking", "oversized asset",
    "images", "network requests", "response time", "timed out",
)


def _split_design_and_speed_issues(issues: List[str], load_ms: Optional[int]) -> Tuple[List[str], str]:
    """Separate design/UX/structural flaws (20% focus) from a brief load-speed note (10% focus)."""
    design: List[str] = []
    speed_hits: List[str] = []
    for item in issues or []:
        low = item.lower()
        if any(k in low for k in _SPEED_ISSUE_KEYWORDS):
            speed_hits.append(item)
        else:
            design.append(item)
    if load_ms and int(load_ms) >= 2500:
        speed_note = f"{round(int(load_ms) / 1000, 1)}s page load time"
    elif speed_hits:
        speed_note = speed_hits[0]
    else:
        speed_note = ""
    return design[:5], speed_note


def _match_catalog_to_pages(all_pages: List[Dict[str, Any]], soul: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Deterministic fallback matching lead crawled pages to Soul products, services, and case studies."""
    catalog = (soul or {}).get("catalog_items") or []
    if not catalog or not all_pages:
        return []
    stop = {"with", "from", "that", "this", "your", "their", "solutions", "services", "platform", "company", "software"}
    matches: List[Dict[str, str]] = []
    used_offerings = set()

    for page in all_pages:
        haystack = " ".join([
            str(page.get("url") or ""),
            str(page.get("title") or ""),
            " ".join(page.get("headings") or []),
            str(page.get("description") or ""),
            str(page.get("text") or "")[:1500],
        ]).lower()
        for item in catalog:
            name = str(item.get("name") or "").strip()
            if not name or name.lower() in used_offerings:
                continue
            tokens_src = " ".join([
                name,
                str(item.get("best_for") or ""),
                str(item.get("short_description") or ""),
            ]).lower()
            keywords = [w for w in re.findall(r"[a-z]{3,}", tokens_src) if w not in stop]
            hits = [kw for kw in dict.fromkeys(keywords) if kw in haystack]
            if len(hits) >= 2 or (len(name) >= 4 and name.lower() in haystack):
                used_offerings.add(name.lower())
                matches.append({
                    "lead_page_url": str(page.get("url") or ""),
                    "lead_topic": (page.get("title") or (page.get("headings") or [""])[0] or page.get("url") or "")[:120],
                    "our_offering": name,
                    "our_category": str(item.get("category") or "service"),
                    "our_url": str(item.get("url") or ""),
                    "pitch_reason": str(item.get("short_description") or "")[:240],
                })
                if len(matches) >= 3:
                    return matches
    return matches


class LeadWebsiteAnalyzer:
    """Inspects a lead's website look/behavior and recommends the outreach branch."""

    @classmethod
    async def analyze_website(
        cls,
        raw_url: str,
        lead_data: Optional[Dict[str, Any]] = None,
        soul: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], str]:
        """Analyze lead website and return (audit_dict, combined_website_text)."""
        lead_info = lead_data or {}
        our_company = ((soul or {}).get("company_name") or "our company").strip()
        our_services = ((soul or {}).get("services") or (soul or {}).get("summary") or "").strip()

        clean_url = ""
        url_error = ""
        if raw_url:
            try:
                clean_url = validate_public_url(raw_url)
            except ValueError as exc:
                url_error = str(exc)

        if not clean_url:
            audit = {
                "crawler_version": _AUDIT_CRAWLER_VERSION,
                "url": raw_url or "",
                "reachable": False,
                "score": 20,
                "quality_status": "needs_improvement",
                "issues_found": [url_error or "No valid company website URL is listed for this lead"],
                "design_issues": ["No verified standalone company website presence found"],
                "speed_summary": "",
                "page_matches": [],
                "suggested_improvements": [
                    f"Launch a modern, mobile-responsive website with clear service pages and lead capture built by {our_company}"
                ],
                "business_summary": f"{lead_info.get('company_name') or 'This business'} operates in {lead_info.get('industry') or lead_info.get('category') or 'their sector'} without a verified standalone web presence.",
                "identified_needs": ["Modern web presence", "Online lead capture & inquiry workflow"],
                "outreach_angle": "Offer to help establish their digital presence and pitch our most relevant software/engineering services.",
                "analyzed_at": datetime.now(timezone.utc).isoformat(),
            }
            return audit, ""

        # 1. Inspect rendered look & UX behavior via headless Chromium (Playwright)
        telemetry = await _inspect_with_playwright(clean_url) or {}

        # 2. Extract structured HTML from Playwright render OR fallback to httpx fetch, then crawl all key site pages
        parsed_home: Optional[Dict[str, Any]] = None
        if telemetry.get("html"):
            parser = _PageExtractor(telemetry.get("final_url") or clean_url)
            parser.feed(telemetry["html"])
            parsed_home = {
                "url": telemetry.get("final_url") or clean_url,
                "title": parser.title,
                "description": parser.meta.get("description") or parser.meta.get("og:description") or "",
                "site_name": parser.meta.get("og:site_name") or "",
                "headings": parser.headings[:14],
                "text": parser.text[:6000],
                "links": parser.links,
                "internal_urls": parser.internal_urls[:120],
            }

        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            if not parsed_home:
                t0 = asyncio.get_running_loop().time()
                parsed_home = await _fetch_page(client, clean_url)
                fetch_ms = int((asyncio.get_running_loop().time() - t0) * 1000)
                if parsed_home:
                    telemetry.setdefault("final_url", parsed_home["url"])
                    telemetry.setdefault("status_code", 200)
                    telemetry["fetch_ms"] = fetch_ms
                    if not telemetry.get("load_ms"):
                        telemetry["load_ms"] = fetch_ms
            all_pages = (
                await discover_and_crawl_pages(
                    client,
                    clean_url,
                    initial_page=parsed_home,
                    max_pages=22,
                )
                if parsed_home
                else []
            )

        website_text = "\n\n---\n\n".join(
            f"## {p.get('title') or p.get('url')}\nURL: {p.get('url')}\n"
            f"HEADINGS: {' | '.join((p.get('headings') or [])[:8])}\n"
            f"{p.get('text', '')[:1600 if i == 0 else 750]}"
            for i, p in enumerate(all_pages)
        )
        page_inventory = [
            {
                "url": p.get("url", ""),
                "title": (p.get("title") or "")[:120],
                "headings": (p.get("headings") or [])[:5],
            }
            for p in all_pages
        ]

        # 3. Deterministic look/UX/performance scoring + design/speed split + baseline catalog matching
        det_score, perf_score, det_issues, det_fixes = _score_telemetry(clean_url, telemetry, parsed_home)
        reachable = bool(all_pages) and telemetry.get("status_code", 200) < 400
        quality_status = "needs_improvement" if (det_score < 72 or perf_score < 65 or not reachable) else "good"
        det_design_issues, speed_summary = _split_design_and_speed_issues(
            det_issues, telemetry.get("load_ms") or telemetry.get("fetch_ms")
        )
        det_page_matches = _match_catalog_to_pages(all_pages, soul)

        home_title = (parsed_home or {}).get("title", "")
        home_desc = (parsed_home or {}).get("description", "")
        lead_company = lead_info.get("company_name") or home_title or urlparse(clean_url).netloc

        audit: Dict[str, Any] = {
            "crawler_version": _AUDIT_CRAWLER_VERSION,
            "url": telemetry.get("final_url") or clean_url,
            "reachable": reachable,
            "score": det_score,
            "performance_score": perf_score,
            "quality_status": quality_status,
            "load_ms": telemetry.get("load_ms") or telemetry.get("fetch_ms"),
            "ttfb_ms": telemetry.get("ttfbMs"),
            "total_transfer_kb": telemetry.get("totalTransferKb"),
            "resource_count": telemetry.get("resourceCount"),
            "total_images": telemetry.get("totalImages"),
            "render_blocking_scripts": telemetry.get("renderBlockingScripts"),
            "mobile_overflow": bool(telemetry.get("mobile_overflow", False)),
            "has_cta": bool(telemetry.get("hasCta", True)),
            "issues_found": det_issues,
            "design_issues": det_design_issues,
            "speed_summary": speed_summary,
            "page_matches": det_page_matches,
            "page_inventory": page_inventory,
            "suggested_improvements": det_fixes if det_fixes else [],
            "business_summary": home_desc or (parsed_home or {}).get("text", "")[:350],
            "identified_needs": [],
            "outreach_angle": (
                f"Match {our_company}'s relevant products/services to {lead_company}'s pages (70% focus), mention key design/UX improvements (20%), and note load speed briefly (10%)."
                if quality_status == "needs_improvement"
                else f"Acknowledge {lead_company}'s solid website, highlight their relevant products/pages, and pitch {our_company}'s matching services and products."
            ),
            "pages_fetched": [p["url"] for p in all_pages],
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
        }

        # 4. Bedrock AI full-site page-matching, design-flaw, & services/products synthesis
        current_year = datetime.now(timezone.utc).year
        if bedrock_ai.is_configured and all_pages:
            soul_catalog = (soul or {}).get("catalog_items") or []
            catalog_block = (
                json.dumps(soul_catalog, indent=2, default=str)
                if soul_catalog
                else (our_services or json.dumps(soul or {}, default=str))
            )
            prompt = f"""You are a senior B2B digital strategist and solutions architect for {our_company}.
Current Year: {current_year}
Inspect EVERY crawled page of the lead's website and match their business, products, and tech stack against {our_company}'s services, products, and past case studies.

OUR COMPANY ({our_company}):
- Services Overview: {our_services}
- Value Proposition: {(soul or {}).get('value_proposition', '')}
- SERVICES, PRODUCTS & CASE STUDIES CATALOG (match prospect pages to these!):
{catalog_block[:6500]}

LEAD PROFILE:
- Company: {lead_company}
- Industry / Category: {lead_info.get('industry') or lead_info.get('category') or ''}
- City / Country: {lead_info.get('city') or ''} {lead_info.get('country') or ''}

BROWSER, DESIGN & SPEED TELEMETRY:
- URL: {audit['url']}
- Deterministic Overall Score: {det_score}/100 | Performance Score: {perf_score}/100
- Load time (ms): {audit.get('load_ms', 'unknown')} | TTFB (ms): {audit.get('ttfb_ms', 'unknown')}
- Page weight (KB): {audit.get('total_transfer_kb', 'unknown')} | Requests: {audit.get('resource_count', 'unknown')} | Images: {audit.get('total_images', 'unknown')}
- HTTPS: {telemetry.get('is_https', True)} | Mobile overflow: {telemetry.get('mobile_overflow', False)} | Viewport meta: {telemetry.get('hasViewportMeta', True)}
- H1 size (px): {telemetry.get('h1SizePx', 'N/A')} | Body font (px): {telemetry.get('bodyFontPx', 'N/A')} | Nav links: {telemetry.get('navLinksCount', 'N/A')} | Footer present: {telemetry.get('hasFooter', True)}
- Broken images: {telemetry.get('brokenImages', 0)} | JS errors: {telemetry.get('js_errors_count', 0)} | Visible CTA/form: {telemetry.get('hasCta', True)}
- Detected Design/UX issues: {json.dumps(det_design_issues)}
- Speed note: {speed_summary or 'N/A'}

ALL CRAWLED PAGES ({len(all_pages)} pages):
{website_text[:18000]}

RULES:
- NEVER make load speed the whole story: load speed is ONLY 10% supporting context. Focus 70% on matching {our_company}'s services, products, and past projects/case studies (for example, if they have an animal/pet page and we built Prani, match Prani; if they have software QA/testing pages and we built Autonest, match Autonest; otherwise match our strongest custom engineering/AI/cloud services) and 20% on concrete Design/UX/conversion flaws found across their site.
- Scrutinize EVERY crawled page URL/topic above to find the best page-to-offering matches (`page_matches`).
- Preserve verified design, UX, mobile, CTA, security, and speed telemetry accurately. Do NOT invent metrics.
- Set quality_status = "needs_improvement" if deterministic score < 72 OR performance score < 65 OR real UX/design/security gaps exist.

Return ONLY valid JSON:
{{
  "quality_status": "needs_improvement | good",
  "score": 0,
  "page_matches": [
    {{
      "lead_page_url": "specific URL from crawled pages",
      "lead_topic": "what that prospect page is about",
      "our_offering": "exact matching service, product, or case study name from our catalog",
      "our_category": "product | service | case_study",
      "our_url": "our matching URL from catalog if any",
      "pitch_reason": "1-2 sentences explaining how {our_company} can help or reference similar past work"
    }}
  ],
  "design_issues": ["specific design, UX, hierarchy, mobile, or conversion flaw (no speed metrics)"],
  "speed_summary": "concise 4-8 word speed note (e.g. '4.6s initial load time')",
  "issues_found": ["combined top design/UX, security, and speed issues"],
  "suggested_improvements": ["concrete solution linking {our_company}'s services/design engineering/fixes"],
  "business_summary": "2-3 sentences summarizing what the company and its key pages offer",
  "identified_needs": ["concrete product, AI, software, UX, or automation need 1", "need 2", "need 3"],
  "outreach_angle": "1 sentence describing the 70% product/service match + 20% design improvement + 10% speed outreach angle"
}}"""
            try:
                raw = await bedrock_ai.chat([{"role": "user", "content": prompt}], temperature=0.2, max_tokens=1600)
                parsed = bedrock_ai._parse_json(raw or "")
                if isinstance(parsed, dict) and not parsed.get("raw_text"):
                    qs_val = str(parsed.get("quality_status") or "").strip().lower()
                    if qs_val in ("needs_improvement", "good") and not (det_score < 72 or perf_score < 65):
                        audit["quality_status"] = qs_val
                    if parsed.get("score") is not None:
                        try:
                            ai_score = max(0, min(100, int(parsed["score"])))
                            blended = round((det_score + ai_score) / 2)
                            if audit["quality_status"] == "needs_improvement" and det_score < 72:
                                blended = min(blended, 69)
                            audit["score"] = blended
                        except (TypeError, ValueError):
                            pass

                    ai_matches = parsed.get("page_matches")
                    if isinstance(ai_matches, list) and ai_matches:
                        cleaned_matches = []
                        for m in ai_matches[:4]:
                            if isinstance(m, dict) and m.get("our_offering"):
                                cleaned_matches.append({
                                    "lead_page_url": str(m.get("lead_page_url") or "")[:300],
                                    "lead_topic": str(m.get("lead_topic") or "")[:140],
                                    "our_offering": str(m.get("our_offering") or "")[:120],
                                    "our_category": str(m.get("our_category") or "service")[:30],
                                    "our_url": str(m.get("our_url") or "")[:300],
                                    "pitch_reason": str(m.get("pitch_reason") or "")[:280],
                                })
                        if cleaned_matches:
                            audit["page_matches"] = cleaned_matches

                    ai_design = [str(x).strip() for x in (parsed.get("design_issues") or []) if str(x).strip()]
                    if det_design_issues or ai_design:
                        merged_design = list(det_design_issues)
                        for di in ai_design:
                            if len(merged_design) >= 5:
                                break
                            if not any(di.lower()[:26] in ex.lower() or ex.lower()[:26] in di.lower() for ex in merged_design):
                                merged_design.append(di)
                        audit["design_issues"] = merged_design[:5]

                    if parsed.get("speed_summary"):
                        audit["speed_summary"] = str(parsed["speed_summary"]).strip()[:100]

                    ai_issues = [str(x).strip() for x in (parsed.get("issues_found") or []) if str(x).strip()]
                    ai_fixes = [str(x).strip() for x in (parsed.get("suggested_improvements") or []) if str(x).strip()]
                    if det_issues:
                        merged_issues = list(det_issues)
                        for it in ai_issues:
                            if len(merged_issues) >= 5:
                                break
                            if not any(it.lower()[:28] in ex.lower() or ex.lower()[:28] in it.lower() for ex in merged_issues):
                                merged_issues.append(it)
                        audit["issues_found"] = merged_issues[:5]
                    elif ai_issues:
                        audit["issues_found"] = ai_issues[:5]

                    if det_fixes:
                        merged_fixes = list(det_fixes)
                        for fx in ai_fixes:
                            if len(merged_fixes) >= 5:
                                break
                            if not any(fx.lower()[:28] in ex.lower() or ex.lower()[:28] in fx.lower() for ex in merged_fixes):
                                merged_fixes.append(fx)
                        audit["suggested_improvements"] = merged_fixes[:5]
                    elif ai_fixes:
                        audit["suggested_improvements"] = ai_fixes[:5]

                    needs_val = parsed.get("identified_needs")
                    if isinstance(needs_val, list) and needs_val:
                        audit["identified_needs"] = [str(x).strip() for x in needs_val if str(x).strip()][:4]

                    for txt_key in ("business_summary", "outreach_angle"):
                        val = str(parsed.get(txt_key) or "").strip()
                        if val:
                            audit[txt_key] = val
            except Exception as exc:
                logger.warning(f"Bedrock lead website synthesis fallback used for {clean_url}: {exc}")

        if audit["quality_status"] == "needs_improvement":
            if not audit["issues_found"] and det_issues:
                audit["issues_found"] = det_issues[:4]
            if not audit["suggested_improvements"] and det_fixes:
                audit["suggested_improvements"] = det_fixes[:4]

        return audit, website_text

    @classmethod
    async def ensure_lead_audit(
        cls,
        db: AsyncSession,
        lead: LocalLead,
        soul: Optional[Dict[str, Any]] = None,
        force: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        """Return cached website audit or inspect live and persist into lead.custom_fields."""
        cf = dict(lead.custom_fields or {})
        cached = cf.get("_website_audit")
        if (
            isinstance(cached, dict)
            and not force
            and cached.get("analyzed_at")
            and int(cached.get("crawler_version") or 1) >= _AUDIT_CRAWLER_VERSION
        ):
            try:
                analyzed_at = datetime.fromisoformat(str(cached["analyzed_at"]).replace("Z", "+00:00"))
                if datetime.now(timezone.utc) - analyzed_at < timedelta(days=_AUDIT_TTL_DAYS):
                    return cached, str(cached.get("_pages_text") or "")
            except Exception:
                pass

        lead_data = {
            "email": lead.email,
            "name": lead.name,
            "company_name": lead.company_name,
            "country": lead.country,
            **cf,
        }
        url = resolve_lead_website_url(lead_data)
        audit, website_text = await cls.analyze_website(url, lead_data=lead_data, soul=soul)

        stored_audit = dict(audit)
        if website_text:
            stored_audit["_pages_text"] = website_text[:18000]

        cf["_website_audit"] = stored_audit
        if audit.get("business_summary"):
            cf["_soul_summary"] = {
                "business_summary": audit["business_summary"],
                "identified_needs": audit.get("identified_needs") or [],
                "outreach_angle": audit.get("outreach_angle") or "",
                "website_quality": audit.get("quality_status"),
                "website_score": audit.get("score"),
            }
        lead.custom_fields = cf
        await db.flush()
        return stored_audit, website_text
