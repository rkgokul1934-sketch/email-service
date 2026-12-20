"""Per-tenant Soul (brand identity) storage and website link analysis service."""
import asyncio
from datetime import datetime, timezone
from html.parser import HTMLParser
import ipaddress
import json
import logging
import re
import socket
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urlunparse
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_provider import bedrock_ai
from app.models.local_soul import LocalSoul
from app.models.sender_identity import SenderIdentity

logger = logging.getLogger(__name__)

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}
_HEADING_TAGS = {"h1", "h2", "h3"}

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_SKIP_URL_EXTENSIONS = (
    ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".ico", ".woff", ".woff2", ".ttf", ".eot", ".otf", ".mp4", ".webm", ".mp3",
    ".pdf", ".zip", ".rar", ".gz", ".tar", ".xml", ".json", ".txt", ".map",
)
_SKIP_URL_SUBSTRINGS = (
    "/wp-content/", "/wp-includes/", "/wp-json/", "/wp-admin/", "/wp-login",
    "/feed/", "/comments/", "/trackback/", "/replytocom=", "?add-to-cart=",
    "/cdn-cgi/", "/cart", "/checkout", "/my-account", "/login", "/signup",
)
_LOW_PRIORITY_URL_SUBSTRINGS = (
    "/privacy", "/terms", "/cookie", "/disclaimer", "/legal", "/gdpr",
    "/blog/", "/blogs/", "/news/", "/press/", "/events/", "/careers",
    "/author/", "/tag/", "/category/", "/page/",
)
_HIGH_PRIORITY_URL_SUBSTRINGS = (
    "service", "product", "solution", "platform", "case", "portfolio",
    "work", "project", "client", "industr", "sector", "capabilit",
    "autonest", "prani", "quantem", "ai", "qa", "test", "cloud",
    "automation", "engineering", "about", "pricing", "feature", "tech",
)


def _normalize_host(netloc: str) -> str:
    host = (netloc or "").split(":")[0].strip().lower()
    return host[4:] if host.startswith("www.") else host


def _canonical_url_key(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme.lower()}://{_normalize_host(parsed.netloc)}{path}".lower()


def _is_crawlable_internal_url(abs_url: str, base_host: str) -> bool:
    parsed = urlparse(abs_url)
    if parsed.scheme not in ("http", "https"):
        return False
    if _normalize_host(parsed.netloc) != base_host:
        return False
    path_l = (parsed.path or "/").lower()
    full_l = abs_url.lower()
    if any(path_l.endswith(ext) for ext in _SKIP_URL_EXTENSIONS):
        return False
    if any(bad in full_l for bad in _SKIP_URL_SUBSTRINGS):
        return False
    return True


def _score_candidate_url(url: str, label: str = "") -> int:
    parsed = urlparse(url)
    path_l = (parsed.path or "/").lower()
    combined = f"{path_l} {(label or '').lower()}"
    score = 10
    if path_l in ("", "/"):
        score += 100
    depth = len([seg for seg in path_l.split("/") if seg])
    score -= min(depth * 2, 10)
    if any(bad in path_l for bad in _LOW_PRIORITY_URL_SUBSTRINGS):
        score -= 25
    for kw in _HIGH_PRIORITY_URL_SUBSTRINGS:
        if kw in combined:
            score += 12
    if parsed.query:
        score -= 8
    return score


class _PageExtractor(HTMLParser):
    """Lightweight stdlib HTML text, metadata, and key-link extractor."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._base_host = _normalize_host(urlparse(base_url).netloc)
        self._skip_depth = 0
        self._in_title = False
        self._in_heading = False
        self._in_anchor = False
        self._anchor_url = ""
        self._anchor_parts: List[str] = []
        self._title_parts: List[str] = []
        self._heading_buf: List[str] = []
        self.headings: List[str] = []
        self.text_parts: List[str] = []
        self.meta: Dict[str, str] = {}
        self.links: Dict[str, str] = {}
        self.internal_urls: List[Dict[str, str]] = []
        self._seen_internal_keys: Set[str] = set()

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title_parts)).strip()

    @property
    def text(self) -> str:
        joined = " ".join(self.text_parts)
        return re.sub(r"\s+", " ", joined).strip()

    def handle_starttag(self, tag: str, attrs):
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag_l == "title":
            self._in_title = True
        elif tag_l in _HEADING_TAGS:
            self._in_heading = True
            self._heading_buf = []
        elif tag_l == "meta":
            key = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag_l == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
                abs_url = urljoin(self.base_url, href).split("#", 1)[0]
                if _is_crawlable_internal_url(abs_url, self._base_host):
                    path_l = urlparse(abs_url).path.lower()
                    for bucket in ("about", "service", "solution", "product", "pricing", "demo", "book", "contact"):
                        if bucket in path_l and bucket not in self.links:
                            self.links[bucket] = abs_url
                    self._in_anchor = True
                    self._anchor_url = abs_url
                    self._anchor_parts = []
                    aria = (attr_map.get("aria-label") or attr_map.get("title") or "").strip()
                    if aria:
                        self._anchor_parts.append(aria)

    def handle_endtag(self, tag: str):
        tag_l = tag.lower()
        if tag_l in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag_l == "title":
            self._in_title = False
        elif tag_l in _HEADING_TAGS and self._in_heading:
            self._in_heading = False
            heading = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if heading and len(heading) <= 180:
                self.headings.append(heading)
        elif tag_l == "a" and self._in_anchor:
            self._in_anchor = False
            label = re.sub(r"\s+", " ", " ".join(self._anchor_parts)).strip()[:100]
            key = _canonical_url_key(self._anchor_url)
            if key not in self._seen_internal_keys:
                self._seen_internal_keys.add(key)
                self.internal_urls.append({"url": self._anchor_url, "label": label})
            elif label:
                for item in self.internal_urls:
                    if _canonical_url_key(item["url"]) == key and not item["label"]:
                        item["label"] = label
                        break
            self._anchor_url = ""
            self._anchor_parts = []

    def handle_data(self, data: str):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_heading:
            self._heading_buf.append(data)
        if self._in_anchor:
            self._anchor_parts.append(data)
        clean = data.strip()
        if clean:
            self.text_parts.append(clean)


def validate_public_url(raw_url: str) -> str:
    """Normalize and validate an external HTTP/HTTPS website URL."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Website URL is required")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"

    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or not host or "." not in host:
        raise ValueError("Please enter a valid public website URL (e.g. https://annulartek.com)")
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        raise ValueError("Localhost and internal hostnames are not allowed")

    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            raise ValueError("Private or internal IP addresses are not allowed")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise
        # Hostname, resolve and check resolved IPs best-effort
        try:
            for info in socket.getaddrinfo(host, None):
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                    raise ValueError("Website resolves to a private or internal IP address")
        except socket.gaierror:
            pass

    return url


async def _fetch_page(client: httpx.AsyncClient, url: str) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(url, headers=_BROWSER_HEADERS)
        if resp.status_code >= 400:
            return None
        ctype = (resp.headers.get("content-type") or "").lower()
        if ctype and "html" not in ctype and "text" not in ctype:
            return None
        parser = _PageExtractor(str(resp.url))
        parser.feed(resp.text[:750_000])
        return {
            "url": str(resp.url),
            "title": parser.title,
            "description": parser.meta.get("description") or parser.meta.get("og:description") or "",
            "site_name": parser.meta.get("og:site_name") or "",
            "headings": parser.headings[:14],
            "text": parser.text[:6000],
            "links": parser.links,
            "internal_urls": parser.internal_urls[:120],
        }
    except Exception as exc:
        logger.warning(f"Failed fetching URL {url}: {exc}")
        return None


async def _fetch_sitemap_urls(
    client: httpx.AsyncClient,
    base_url: str,
    max_locs: int = 120,
) -> List[Dict[str, str]]:
    """Best-effort discovery of internal URLs from common sitemap locations."""
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    base_host = _normalize_host(parsed.netloc)
    discovered: List[Dict[str, str]] = []
    seen: Set[str] = set()

    for path in ("/sitemap_index.xml", "/sitemap.xml", "/wp-sitemap.xml"):
        try:
            resp = await client.get(f"{origin}{path}", headers=_BROWSER_HEADERS, timeout=6.0)
            if resp.status_code >= 400 or "<loc>" not in resp.text.lower():
                continue
            locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", resp.text, flags=re.IGNORECASE)
            sub_sitemaps = [u for u in locs if u.lower().endswith(".xml")][:4]
            page_locs = [u for u in locs if not u.lower().endswith(".xml")]
            for sub in sub_sitemaps:
                if len(page_locs) >= max_locs:
                    break
                try:
                    sr = await client.get(sub, headers=_BROWSER_HEADERS, timeout=6.0)
                    if sr.status_code < 400 and "<loc>" in sr.text.lower():
                        page_locs.extend(
                            re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", sr.text, flags=re.IGNORECASE)
                        )
                except Exception:
                    continue
            for loc in page_locs:
                clean = loc.split("#", 1)[0].strip()
                if _is_crawlable_internal_url(clean, base_host):
                    key = _canonical_url_key(clean)
                    if key not in seen:
                        seen.add(key)
                        discovered.append({"url": clean, "label": ""})
                if len(discovered) >= max_locs:
                    return discovered
            if discovered:
                return discovered
        except Exception:
            continue
    return discovered


async def discover_and_crawl_pages(
    client: httpx.AsyncClient,
    clean_url: str,
    initial_page: Optional[Dict[str, Any]] = None,
    max_pages: int = 25,
) -> List[Dict[str, Any]]:
    """Breadth-first crawl across homepage, internal menus/links, and sitemaps up to max_pages."""
    home = initial_page or await _fetch_page(client, clean_url)
    if not home:
        return []

    pages: List[Dict[str, Any]] = [home]
    visited_keys: Set[str] = {_canonical_url_key(clean_url), _canonical_url_key(home["url"])}
    candidates: Dict[str, Dict[str, Any]] = {}

    def _enqueue(items: Optional[List[Dict[str, str]]]):
        for item in items or []:
            u = str(item.get("url") or "").strip()
            if not u:
                continue
            key = _canonical_url_key(u)
            if key in visited_keys:
                continue
            lbl = str(item.get("label") or "").strip()
            sc = _score_candidate_url(u, lbl)
            existing = candidates.get(key)
            if not existing or sc > existing["score"]:
                candidates[key] = {"url": u, "label": lbl, "score": sc}

    _enqueue(home.get("internal_urls"))
    sitemap_items = await _fetch_sitemap_urls(client, home["url"])
    _enqueue(sitemap_items)

    # Prioritized breadth-first fetch in small parallel batches
    while candidates and len(pages) < max_pages:
        remaining = max_pages - len(pages)
        ranked = sorted(candidates.values(), key=lambda x: x["score"], reverse=True)[: min(6, remaining)]
        batch_urls: List[str] = []
        for entry in ranked:
            k = _canonical_url_key(entry["url"])
            candidates.pop(k, None)
            if k not in visited_keys:
                visited_keys.add(k)
                batch_urls.append(entry["url"])
        if not batch_urls:
            break

        fetched = await asyncio.gather(*(_fetch_page(client, u) for u in batch_urls))
        for page in fetched:
            if not page:
                continue
            canon_final = _canonical_url_key(page["url"])
            if canon_final in visited_keys and any(_canonical_url_key(p["url"]) == canon_final for p in pages):
                continue
            visited_keys.add(canon_final)
            pages.append(page)
            if len(pages) < max_pages:
                _enqueue(page.get("internal_urls"))

    return pages


def _normalize_catalog_items(raw_items: Any) -> List[Dict[str, str]]:
    """Normalize extracted/edited services, products, and case studies."""
    if not isinstance(raw_items, list):
        return []
    out: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        cat_raw = str(item.get("category") or "service").strip().lower()
        category = (
            "product" if cat_raw in ("product", "tool", "platform", "saas")
            else "case_study" if cat_raw in ("case_study", "case study", "portfolio", "project", "work")
            else "service"
        )
        url = str(item.get("url") or "").strip()
        desc = str(item.get("short_description") or item.get("description") or "").strip()
        best_for = str(item.get("best_for") or item.get("target_use_cases") or "").strip()
        key = f"{name.lower()}|{url.rstrip('/').lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "name": name[:120],
            "category": category,
            "url": url[:500],
            "short_description": desc[:400],
            "best_for": best_for[:260],
        })
    return out


def _build_fallback_catalog(all_pages: List[Dict[str, Any]], home_url: str) -> List[Dict[str, str]]:
    """Deterministic fallback catalog built from crawled non-home offering/case-study pages."""
    home_key = _canonical_url_key(home_url)
    items: List[Dict[str, str]] = []
    for p in all_pages:
        if _canonical_url_key(p["url"]) == home_key:
            continue
        path_l = urlparse(p["url"]).path.lower()
        if any(skip in path_l for skip in ("/contact", "/privacy", "/terms", "/blog", "/author", "/tag")):
            continue
        title = re.split(r"\s*[\|–—:]\s*", p.get("title") or "")[0].strip()
        name = title or (p.get("headings") or [""])[0] or urlparse(p["url"]).path.strip("/").replace("-", " ").title()
        if not name:
            continue
        cat = (
            "case_study" if any(k in path_l for k in ("case", "portfolio", "work", "prani"))
            else "product" if any(k in path_l for k in ("product", "autonest", "quantem", "platform"))
            else "service"
        )
        desc = (p.get("description") or p.get("text") or "")[:240].strip()
        items.append({
            "name": name[:120],
            "category": cat,
            "url": p["url"],
            "short_description": desc,
            "best_for": ", ".join((p.get("headings") or [])[:3])[:200],
        })
    return _normalize_catalog_items(items)[:25]


class SoulService:
    """Manages per-login company Soul profiles and website link analysis."""

    @staticmethod
    def to_response(row: Optional[LocalSoul], client_id: uuid.UUID) -> Dict[str, Any]:
        if not row:
            return {
                "exists": False,
                "client_id": str(client_id),
                "company_name": "",
                "website_url": "",
                "tagline": "",
                "summary": "",
                "services": "",
                "value_proposition": "",
                "target_audience": "",
                "tone": "professional",
                "company_urls": {},
                "catalog_items": [],
                "extracted_data": {},
                "updated_at": None,
            }
        ext = dict(row.extracted_data or {})
        catalog = _normalize_catalog_items(ext.get("catalog_items") or ext.get("products"))
        return {
            "exists": True,
            "id": str(row.id),
            "client_id": str(row.client_id),
            "company_name": row.company_name or "",
            "website_url": row.website_url or "",
            "tagline": row.tagline or "",
            "summary": row.summary or "",
            "services": row.services or "",
            "value_proposition": row.value_proposition or "",
            "target_audience": row.target_audience or "",
            "tone": row.tone or "professional",
            "company_urls": row.company_urls or {},
            "catalog_items": catalog,
            "extracted_data": ext,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    @staticmethod
    def to_prompt_dict(row: Optional[LocalSoul]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        has_identity = any([
            row.company_name,
            row.website_url,
            row.summary,
            row.services,
            row.value_proposition,
        ])
        if not has_identity:
            return None
        urls = dict(row.company_urls or {})
        if row.website_url and "website" not in urls:
            urls["website"] = row.website_url
        ext = row.extracted_data if isinstance(row.extracted_data, dict) else {}
        catalog = _normalize_catalog_items(ext.get("catalog_items") or ext.get("products"))
        soul: Dict[str, Any] = {
            "_level": "local_soul",
            "company_name": row.company_name or "",
            "website_url": row.website_url or urls.get("website", ""),
            "tagline": row.tagline or "",
            "summary": row.summary or "",
            "services": row.services or "",
            "value_proposition": row.value_proposition or "",
            "target_audience": row.target_audience or "",
            "tone": row.tone or "professional",
            "company_urls": urls,
            "catalog_items": catalog,
        }
        return {k: v for k, v in soul.items() if v not in ("", None, {}, [])}

    @classmethod
    async def get_soul_row(cls, db: AsyncSession, client_id: uuid.UUID) -> Optional[LocalSoul]:
        return (
            await db.execute(select(LocalSoul).where(LocalSoul.client_id == client_id).limit(1))
        ).scalar_one_or_none()

    @classmethod
    async def upsert_soul(
        cls,
        db: AsyncSession,
        client_id: uuid.UUID,
        data: Dict[str, Any],
    ) -> LocalSoul:
        row = await cls.get_soul_row(db, client_id)
        if not row:
            row = LocalSoul(client_id=client_id)
            db.add(row)

        for field in (
            "company_name",
            "website_url",
            "tagline",
            "summary",
            "services",
            "value_proposition",
            "target_audience",
            "tone",
        ):
            if field in data and data[field] is not None:
                setattr(row, field, str(data[field]).strip())

        if "company_urls" in data and isinstance(data["company_urls"], dict):
            row.company_urls = {
                str(k): str(v).strip()
                for k, v in data["company_urls"].items()
                if v and str(v).strip()
            }
        if "extracted_data" in data and isinstance(data["extracted_data"], dict):
            row.extracted_data = dict(data["extracted_data"])

        if "catalog_items" in data and data["catalog_items"] is not None:
            ext = dict(row.extracted_data or {})
            ext["catalog_items"] = _normalize_catalog_items(data["catalog_items"])
            row.extracted_data = ext

        await db.flush()
        return row

    @classmethod
    async def resolve_standalone_soul(
        cls,
        db: AsyncSession,
        client_id: uuid.UUID,
        fallback_company_name: str = "",
    ) -> Dict[str, Any]:
        """Resolve standalone Soul from DB for client_id without hardcoding 'GTMR'."""
        row = await cls.get_soul_row(db, client_id)
        soul_dict = cls.to_prompt_dict(row)
        if soul_dict:
            return soul_dict

        company_name = (fallback_company_name or "").strip()
        if not company_name:
            sender = (
                await db.execute(
                    select(SenderIdentity)
                    .where(SenderIdentity.client_id == client_id, SenderIdentity.is_active == True)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if sender and sender.display_name:
                company_name = sender.display_name.strip()

        return {
            "_level": "standalone",
            "company_name": company_name,
        }

    @classmethod
    async def analyze_website(cls, website_url: str) -> Dict[str, Any]:
        """Crawl website pages from URL and extract Brand Soul + full services/products/case-studies catalog."""
        clean_url = validate_public_url(website_url)

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            all_pages = await discover_and_crawl_pages(client, clean_url, max_pages=35)
            if not all_pages:
                raise ValueError(f"Could not fetch content from {clean_url}. Check that the website is online.")

        home = all_pages[0]
        combined_text = "\n\n---\n\n".join(
            f"PAGE: {p['url']}\nTITLE: {p['title']}\nMETA DESCRIPTION: {p['description']}\n"
            f"HEADINGS: {' | '.join(p['headings'][:8])}\nCONTENT:\n{p['text'][:650 if i > 0 else 1800]}"
            for i, p in enumerate(all_pages)
        )

        # Deterministic baseline in case AI isn't configured or returns non-JSON
        fallback_name = (
            home["site_name"]
            or re.split(r"\s*[\-|–—|:]\s*", home["title"])[0].strip()
            or urlparse(home["url"]).netloc.replace("www.", "")
        )
        company_urls: Dict[str, str] = {"website": home["url"]}
        for src, dst in (("about", "about"), ("pricing", "pricing"), ("demo", "demo"), ("book", "booking")):
            if home["links"].get(src):
                company_urls[dst] = home["links"][src]

        catalog_items = _build_fallback_catalog(all_pages, home["url"])

        analyzed: Dict[str, Any] = {
            "company_name": fallback_name[:255],
            "website_url": home["url"],
            "tagline": (home["headings"][0] if home["headings"] else home["title"])[:500],
            "summary": home["description"] or home["text"][:500],
            "services": ", ".join(item["name"] for item in catalog_items[:10]) or ", ".join(home["headings"][:5]),
            "value_proposition": home["description"] or "",
            "target_audience": "",
            "tone": "professional",
            "company_urls": company_urls,
        }

        if bedrock_ai.is_configured:
            prompt = f"""Analyze ALL crawled pages of this company website and extract:
1. Their overall Brand Soul profile for B2B cold outreach.
2. EVERY distinct Service, Product, and Portfolio/Case Study found across the crawled pages, with a crisp short description and what prospect topics/industries it fits best.

CRAWLED WEBSITE PAGES ({len(all_pages)} pages):
{combined_text[:22000]}

RULES:
- Only use facts directly stated on the crawled pages. Do NOT invent metrics, percentages, or claims.
- Include ALL distinct services, standalone products/tools (e.g., QA tools, animal/pet platforms, MDM solutions), and named case studies/projects found in the pages above.
- Return ONLY valid JSON with these keys:
{{
  "company_name": "Official company name",
  "tagline": "One-line positioning or headline (max 120 chars)",
  "summary": "2-3 sentence summary of what the company does",
  "services": "Concise comma-separated list of core services and products offered",
  "value_proposition": "How the company helps clients solve problems (factual, no fake stats)",
  "target_audience": "Primary industries, business types, or roles they serve",
  "tone": "professional | consultative | friendly | casual",
  "catalog_items": [
    {{
      "name": "Service / Product / Project name",
      "category": "product | service | case_study",
      "url": "Exact page URL from above",
      "short_description": "1-2 factual sentences explaining what it does and the business outcome",
      "best_for": "Comma-separated industries, page topics, or customer needs where this fits"
    }}
  ]
}}"""
            try:
                raw = await bedrock_ai.chat([{"role": "user", "content": prompt}], temperature=0.2, max_tokens=2600)
                parsed = bedrock_ai._parse_json(raw or "")
                if isinstance(parsed, dict) and not parsed.get("raw_text"):
                    for field in ("company_name", "tagline", "summary", "services", "value_proposition", "target_audience", "tone"):
                        val = str(parsed.get(field) or "").strip()
                        if val:
                            analyzed[field] = val
                    ai_catalog = _normalize_catalog_items(parsed.get("catalog_items"))
                    if ai_catalog:
                        catalog_items = ai_catalog
            except Exception as exc:
                logger.warning(f"AI Soul synthesis fallback used for {clean_url}: {exc}")

        for item in catalog_items:
            if item.get("category") in ("product", "case_study") and item.get("url"):
                slug = re.sub(r"[^a-z0-9]+", "_", item["name"].lower()).strip("_")
                if slug and slug not in company_urls:
                    company_urls[slug] = item["url"]

        analyzed["catalog_items"] = catalog_items
        analyzed["extracted_data"] = {
            "analyzed_url": home["url"],
            "page_title": home["title"],
            "meta_description": home["description"],
            "pages_fetched": [p["url"] for p in all_pages],
            "headings": home["headings"][:8],
            "catalog_items": catalog_items,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
        }
        return analyzed
