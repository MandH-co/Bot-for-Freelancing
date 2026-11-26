"""
Freelancing-only job scanner (2026-11 pivot).

The app now serves FREELANCERS IN EGYPT ONLY. Instead of scraping traditional
job portals with a full browser (Playwright) — which was slow, fragile, and
kept returning zero results — this module aggregates DEDICATED FREELANCE
PLATFORMS via their public RSS feeds / JSON APIs, which are:

  - fast (plain HTTP, no browser, no Cloudflare interstitials)
  - reliable (structured data: title, budget, skills, link)
  - generous (dozens of fresh freelance projects per platform)

Sources (every source fails gracefully — one down source never kills a scan):

  1. Freelancer.com   RSS  https://www.freelancer.com/rss.php  — global
     freelance projects with budget + skill tags
  2. Mostaql (مستقل)  RSS  https://mostaql.hsoub.com/projects/rss — the
     biggest ARABIC freelance platform (crucial for Egyptian freelancers)
  3. RemoteOK         JSON https://remoteok.com/api — remote + freelance gigs
  4. Remotive         JSON https://remotive.com/api/remote-jobs — contract jobs
  5. WeWorkRemotely   RSS  https://weworkremotely.com/categories/*.rss
  6. Bing SERP        per-field freelance queries (EN + AR) — catches gigs on
     platforms without feeds (Upwork, Fiverr, Khamsat, Facebook groups…)
  7. LinkedIn guest   freelance keyword search for Egypt

Every scraped job is:
  - classified into one of FREELANCE_FIELDS (from config.py) using bilingual
    keyword scoring (English + Arabic)
  - saved to the jobs table with job_type='freelance', the field as category,
    the extracted budget and skills
  - pushed to matching users (pipeline.notify_freelance_job)

Scans are bounded: per-source timeout + overall scan budget so the user NEVER
waits forever and always gets whatever was found.
"""

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import quote_plus, urldefrag

import httpx

from .config import FREELANCE_FIELDS, HOME_COUNTRY_CODE, settings
from .database import (
    get_job_by_url, log_scan_finish, log_scan_start, upsert_job,
)
from .scrapers.base import (
    HTTPX_HEADERS, httpx_extract_bing_serp, httpx_get, httpx_linkedin_guest_jobs,
)

logger = logging.getLogger(__name__)

# --- Time budget (seconds) -------------------------------------------------
# Per-source hard cap. One hung source costs at most this many seconds.
SOURCE_TIMEOUT = float(__import__("os").getenv("FREELANCE_SOURCE_TIMEOUT", "18"))
# Overall cap for a full scan regardless of how many sources hang.
SCAN_TIMEOUT = float(__import__("os").getenv("FREELANCE_SCAN_TIMEOUT", "150"))
# Max items saved per source per scan (keeps the DB and Telegram output sane)
MAX_ITEMS_PER_SOURCE = int(__import__("os").getenv("FREELANCE_MAX_PER_SOURCE", "40"))
# SERP queries are slower — only run them for a bounded number of fields
MAX_SERP_FIELDS = int(__import__("os").getenv("FREELANCE_MAX_SERP_FIELDS", "3"))

HOME_COUNTRY_NAME = "Egypt"
HOME_COUNTRY_LABEL = "Egypt / Remote"   # freelance gigs are remote by nature

_BUDGET_RE = re.compile(
    r"\(?\s*Budget\s*:?\s*(.*?)(?=\s*,\s*Jobs:|\)\s*(?:$|We)|\]\s|$)", re.IGNORECASE)
_CLEAN_HTML_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_text(s: str) -> str:
    s = _CLEAN_HTML_RE.sub(" ", s or "")
    s = (s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " "))
    return _WS_RE.sub(" ", s).strip()


def _normalize_url(url: str) -> str:
    """Strip fragments/tracking params so the same gig posted twice doesn't
    create two rows (the jobs.url column is UNIQUE)."""
    if not url:
        return ""
    url, _ = urldefrag(url.strip())
    url = re.sub(r"[?&](utm_[^=&]+|ref|source|src)=[^=&]*", "", url)
    return url


# ---------------------------------------------------------------------------
# Field classification — bilingual keyword scoring
# ---------------------------------------------------------------------------

def _field_scores(text: str, extra_tokens: Optional[List[str]] = None) -> Dict[str, float]:
    """Score every freelance field against the given text.

    Tokens come from three places:
      - field.keywords (English search keywords)
      - field.keywords_ar (Arabic search keywords)
      - field.skills (bilingual skill keywords)
    Title-level text (short, specific) matches strongest.
    """
    t = (text or "").lower()
    scores: Dict[str, float] = {}
    for key, f in FREELANCE_FIELDS.items():
        score = 0.0
        for kw in (f.keywords.split() + f.keywords_ar.split()):
            if kw and kw.lower() in t:
                score += 3.0
        for kw in f.skills:
            if kw.lower() in t:
                score += 2.0
        scores[key] = score
    if extra_tokens:
        joined = " ".join(extra_tokens).lower()
        for key, f in FREELANCE_FIELDS.items():
            for kw in (f.keywords.split() + f.keywords_ar.split() + f.skills):
                if kw and kw.lower() in joined:
                    scores[key] += 2.0
    return scores


def classify_job(title: str, summary: str, tags: Optional[List[str]] = None) -> str:
    """Return the best freelance-field key for a job, or 'general'."""
    scores = _field_scores(f"{title} {title} {summary}", extra_tokens=tags or [])
    best_key, best_score = "general", 0.0
    for key, sc in scores.items():
        if sc > best_score:
            best_key, best_score = key, sc
    return best_key if best_score >= 3.0 else "general"


# ---------------------------------------------------------------------------
# RSS parsing helpers
# ---------------------------------------------------------------------------

def _parse_rss(xml_text: str) -> List[Dict]:
    """Minimal RSS 2.0 parser (stdlib only — no new dependencies)."""
    items: List[Dict] = []
    try:
        # Some feeds embed raw HTML entities that break ElementTree — escape defensively
        root = ET.fromstring(xml_text.encode("utf-8", errors="replace"))
        channel = root.find("channel") or root
        for item in channel.iter("item"):
            def _t(tag: str) -> str:
                el = item.find(tag)
                return (el.text or "") if el is not None else ""
            cats = [(c.text or "") for c in item.iter("category")]
            items.append({
                "title": _t("title"),
                "link": _t("link") or _t("guid"),
                "description": _t("description"),
                "pubDate": _t("pubDate"),
                "categories": cats,
            })
    except ET.ParseError as e:
        logger.debug(f"RSS parse error: {e}")
    return items


def _parse_http_date(s: str) -> str:
    """Convert RSS pubDate to ISO format (best effort)."""
    s = (s or "").strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
                "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).isoformat()
        except Exception:
            continue
    return ""


# ---------------------------------------------------------------------------
# Source 1 — Freelancer.com RSS (global freelance projects, has budget+skills)
# ---------------------------------------------------------------------------

FREELANCER_RSS_URL = "https://www.freelancer.com/rss.php?w=work&f=-1&t=7&d=-1"


async def source_freelancer() -> List[Dict]:
    html = await httpx_get(FREELANCER_RSS_URL, timeout=SOURCE_TIMEOUT)
    if not html:
        return []
    out = []
    for it in _parse_rss(html)[:MAX_ITEMS_PER_SOURCE]:
        desc = _clean_text(it["description"])
        budget = ""
        m = _BUDGET_RE.search(desc)
        if m:
            budget = m.group(1).strip()[:60]
        tags = [_clean_text(c) for c in it["categories"] if _clean_text(c)][:8]
        url = _normalize_url(it["link"])
        if not url or not it["title"]:
            continue
        out.append({
            "url": url,
            "title": _clean_text(it["title"])[:200],
            "company": "Freelancer.com client",
            "summary": desc[:600],
            "budget": budget,
            "skills": tags,
            "posted_at": _parse_http_date(it["pubDate"]),
            "portal": "Freelancer.com",
            "lang": "en",
        })
    return out


# ---------------------------------------------------------------------------
# Source 2 — Mostaql (مستقل) RSS — biggest Arabic freelance platform
# ---------------------------------------------------------------------------

MOSTAQL_RSS_URLS = [
    "https://mostaql.hsoub.com/projects/rss",
    "https://mostaql.com/projects/rss",
]


async def source_mostaql() -> List[Dict]:
    for url in MOSTAQL_RSS_URLS:
        xml = await httpx_get(url, timeout=SOURCE_TIMEOUT)
        if xml:
            out = []
            for it in _parse_rss(xml)[:MAX_ITEMS_PER_SOURCE]:
                desc = _clean_text(it["description"])
                tags = [_clean_text(c) for c in it["categories"] if _clean_text(c)][:8]
                link = _normalize_url(it["link"])
                if not link or not it["title"]:
                    continue
                out.append({
                    "url": link,
                    "title": _clean_text(it["title"])[:200],
                    "company": "عميل مستقل",
                    "summary": desc[:600],
                    "budget": "",
                    "skills": tags,
                    "posted_at": _parse_http_date(it["pubDate"]),
                    "portal": "مستقل Mostaql",
                    "lang": "ar",
                })
            if out:
                return out
    return []


# ---------------------------------------------------------------------------
# Source 3 — RemoteOK API (remote gigs incl. freelance/contract)
# ---------------------------------------------------------------------------

async def source_remoteok() -> List[Dict]:
    try:
        async with httpx.AsyncClient(timeout=SOURCE_TIMEOUT, follow_redirects=True,
                                     headers=HTTPX_HEADERS) as client:
            r = await client.get("https://remoteok.com/api")
            if r.status_code != 200:
                return []
            data = r.json()
    except Exception:
        return []
    out = []
    for row in data[1:MAX_ITEMS_PER_SOURCE + 1]:   # first element is a legal notice
        url = _normalize_url(row.get("url") or row.get("apply_url") or "")
        if not url or not row.get("position"):
            continue
        tags = row.get("tags") if isinstance(row.get("tags"), list) else []
        salary_min = row.get("salary_min") or 0
        salary_max = row.get("salary_max") or 0
        budget = ""
        if salary_min or salary_max:
            lo = f"${int(salary_min):,}" if salary_min else ""
            hi = f"${int(salary_max):,}" if salary_max else ""
            budget = f"{lo} - {hi}" if lo and hi else (lo or hi)
        out.append({
            "url": url,
            "title": _clean_text(row.get("position"))[:200],
            "company": _clean_text(row.get("company"))[:120],
            "summary": _clean_text(row.get("description") or "")[:600],
            "budget": budget,
            "skills": [str(t) for t in tags][:8],
            "posted_at": (row.get("date") or "")[:19],
            "portal": "RemoteOK",
            "lang": "en",
        })
    return out


# ---------------------------------------------------------------------------
# Source 4 — Remotive API (contract + freelance-friendly remote jobs)
# ---------------------------------------------------------------------------

async def source_remotive() -> List[Dict]:
    try:
        async with httpx.AsyncClient(timeout=SOURCE_TIMEOUT, follow_redirects=True,
                                     headers=HTTPX_HEADERS) as client:
            r = await client.get("https://remotive.com/api/remote-jobs",
                                 params={"limit": 60})
            if r.status_code != 200:
                return []
            data = r.json()
    except Exception:
        return []
    out = []
    for row in (data.get("jobs") or [])[:MAX_ITEMS_PER_SOURCE]:
        url = _normalize_url(row.get("url") or "")
        if not url or not row.get("title"):
            continue
        tags = row.get("tags") or []
        if isinstance(tags, str):
            try:
                tags = json.loads(tags.replace("'", '"'))
            except Exception:
                tags = [tags]
        out.append({
            "url": url,
            "title": _clean_text(row.get("title"))[:200],
            "company": _clean_text(row.get("company_name"))[:120],
            "summary": _clean_text(row.get("description") or "")[:600],
            "budget": _clean_text(row.get("salary") or "")[:60],
            "skills": [str(t) for t in tags][:8],
            "posted_at": (row.get("publication_date") or "")[:19],
            "portal": "Remotive",
            "lang": "en",
        })
    return out


# ---------------------------------------------------------------------------
# Source 5 — WeWorkRemotely RSS (programming + design feeds)
# ---------------------------------------------------------------------------

WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-design-jobs.rss",
]


async def source_weworkremotely() -> List[Dict]:
    out: List[Dict] = []
    for feed in WWR_FEEDS:
        xml = await httpx_get(feed, timeout=SOURCE_TIMEOUT)
        if not xml:
            continue
        for it in _parse_rss(xml)[:MAX_ITEMS_PER_SOURCE // len(WWR_FEEDS)]:
            title = _clean_text(it["title"])
            link = _normalize_url(it["link"])
            if not link or not title:
                continue
            desc = _clean_text(it["description"])
            # WWR titles look like "Company: Job Title" — split if possible
            company, clean_title = "", title
            if ":" in title:
                company, clean_title = title.split(":", 1)
                company, clean_title = company.strip()[:120], clean_title.strip()
            tags = [_clean_text(c) for c in it["categories"] if _clean_text(c)][:8]
            out.append({
                "url": link,
                "title": clean_title[:200],
                "company": company,
                "summary": desc[:600],
                "budget": "",
                "skills": tags,
                "posted_at": _parse_http_date(it["pubDate"]),
                "portal": "WeWorkRemotely",
                "lang": "en",
            })
    return out


# ---------------------------------------------------------------------------
# Source 6 — Bing SERP per field (EN + AR queries)
# Catches freelance gigs on Upwork / Khamsat / Facebook groups / Arabic sites
# that have no RSS feed.
# ---------------------------------------------------------------------------

async def source_bing_serp(fields: Optional[List[str]] = None) -> List[Dict]:
    keys = [k for k in (fields or list(FREELANCE_FIELDS.keys())) if k in FREELANCE_FIELDS]
    keys = keys[:MAX_SERP_FIELDS]
    out: List[Dict] = []
    for key in keys:
        f = FREELANCE_FIELDS[key]
        kw_en = " ".join(f.keywords.split()[:4])
        queries = [
            f"freelance {kw_en}",
            f"{f.keywords_ar} فريلانس",
        ]
        for q in queries:
            url = "https://www.bing.com/search?" + "&".join(
                f"{k}={quote_plus(v)}" for k, v in {"q": q, "count": "20"}.items())
            html = await httpx_get(url, timeout=SOURCE_TIMEOUT)
            if not html:
                continue
            for row in httpx_extract_bing_serp(html, "https://www.bing.com"):
                link = _normalize_url(row.get("url") or "")
                title = _clean_text(row.get("title") or "")
                if not link or not title:
                    continue
                # SERP results need an actual gig URL — keep only links that
                # look like job/project/gig pages, not homepages
                path = link.lower()
                if not re.search(r"(job|project|gig|freelance|vacanc|opportunit|hire|task|طلب|مشروع)", path):
                    continue
                out.append({
                    "url": link,
                    "title": title[:200],
                    "company": "",
                    "summary": "",
                    "budget": "",
                    "skills": [],
                    "posted_at": "",
                    "portal": "Bing Search",
                    "lang": "ar" if any("\u0600" <= ch <= "\u06FF" for ch in title) else "en",
                    "field_hint": key,
                })
    return out


# ---------------------------------------------------------------------------
# Source 7 — LinkedIn guest search for freelance work in Egypt
# ---------------------------------------------------------------------------

async def source_linkedin(fields: Optional[List[str]] = None) -> List[Dict]:
    keys = [k for k in (fields or list(FREELANCE_FIELDS.keys())) if k in FREELANCE_FIELDS]
    keys = keys[:2]  # LinkedIn guest paginates — keep it small
    out: List[Dict] = []
    for key in keys:
        f = FREELANCE_FIELDS[key]
        keyword = f"freelance {' '.join(f.keywords.split()[:3])}"
        for row in await httpx_linkedin_guest_jobs(keyword, HOME_COUNTRY_NAME, limit=15):
            link = _normalize_url(row.get("url") or "")
            title = _clean_text(row.get("title") or "")
            if not link or not title:
                continue
            out.append({
                "url": link,
                "title": title[:200],
                "company": _clean_text(row.get("company") or "")[:120],
                "summary": "",
                "budget": "",
                "skills": [],
                "posted_at": "",
                "portal": "LinkedIn",
                "lang": "en",
                "field_hint": key,
            })
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

async def _bounded(coro, name: str) -> List[Dict]:
    """Run one source with a hard timeout — never let it hang the scan."""
    try:
        return await asyncio.wait_for(coro, timeout=SOURCE_TIMEOUT + 5)
    except asyncio.TimeoutError:
        logger.warning(f"[freelance] source '{name}' timed out after {SOURCE_TIMEOUT + 5}s")
    except Exception as e:
        logger.warning(f"[freelance] source '{name}' failed: {e}")
    return []


async def scan_freelance(fields: Optional[List[str]] = None,
                         user_id: Optional[int] = None,
                         notify: bool = True) -> Dict:
    """Scan all freelance sources, classify, save and notify.

    Args:
        fields: list of field keys to focus the SERP/LinkedIn sources on
                (None = all fields; RSS sources always cover everything so
                 no gig is missed)
        user_id: the user who triggered the scan (for logging + priority
                 notification)
        notify: whether to send Telegram alerts for newly-found gigs

    Returns a summary dict: {scanned, found, new, sources_ok, errors, fields}
    """
    started_iso = datetime.utcnow().isoformat()
    scan_id = log_scan_start([HOME_COUNTRY_CODE], fields or ["all"], user_id=user_id)

    logger.info(f"[freelance] scan starting (fields={fields or 'all'}, user={user_id})")

    # Run all API/RSS sources concurrently — each is individually bounded.
    tasks = {
        "freelancer": _bounded(source_freelancer(), "freelancer"),
        "mostaql": _bounded(source_mostaql(), "mostaql"),
        "remoteok": _bounded(source_remoteok(), "remoteok"),
        "remotive": _bounded(source_remotive(), "remotive"),
        "wwr": _bounded(source_weworkremotely(), "wwr"),
    }
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks.values(), return_exceptions=True),
            timeout=SOURCE_TIMEOUT + 10,
        )
        source_names = list(tasks.keys())
    except asyncio.TimeoutError:
        logger.warning("[freelance] RSS/API phase timed out — continuing with SERP results only")
        results, source_names = [], []

    found: List[Dict] = []
    sources_ok = 0
    for name, res in zip(source_names, results):
        if isinstance(res, Exception):
            logger.warning(f"[freelance] source '{name}' raised: {res}")
            continue
        if res:
            sources_ok += 1
        found.extend(res)

    # SERP + LinkedIn run after (bounded by MAX_SERP_FIELDS * 2 requests)
    try:
        serp = await asyncio.wait_for(source_bing_serp(fields), timeout=SOURCE_TIMEOUT * MAX_SERP_FIELDS + 10)
        found.extend(serp)
        if serp:
            sources_ok += 1
    except Exception as e:
        logger.warning(f"[freelance] SERP phase failed: {e}")
    try:
        li = await asyncio.wait_for(source_linkedin(fields), timeout=SOURCE_TIMEOUT * 2 + 10)
        found.extend(li)
        if li:
            sources_ok += 1
    except Exception as e:
        logger.warning(f"[freelance] LinkedIn phase failed: {e}")

    # --- Save (dedup by URL) + classify -------------------------------------
    saved_jobs = []
    seen_urls = set()
    for item in found:
        url = item.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        title = item.get("title", "")
        summary = item.get("summary", "")
        tags = item.get("skills", [])
        field_key = item.get("field_hint") or classify_job(title, summary, tags)

        job_row = {
            "url": url,
            "title": title,
            "company": item.get("company", ""),
            "country_code": HOME_COUNTRY_CODE,          # app serves Egypt
            "country_name": HOME_COUNTRY_LABEL,
            "category": field_key,                       # freelance field key
            "portal_name": item.get("portal", ""),
            "phone_raw": "", "phone_normalized": "",
            "ad_summary": summary[:500],
            # Use the source summary as-is (no LLM needed — RSS data is clean)
            "ad_summary_en": summary[:300] if item.get("lang") == "en" else "",
            "full_text": summary[:4000],
            "screenshot_path": "",
            "rejects_foreigners": False, "has_phone": False,
            "posted_at": item.get("posted_at", ""),
            "job_type": "freelance",
            "budget": item.get("budget", ""),
            "skills": json.dumps(tags, ensure_ascii=False) if tags else "",
        }

        existing = get_job_by_url(url)
        if existing:
            continue  # already known — do NOT re-notify
        try:
            if upsert_job(job_row):
                saved_jobs.append(job_row)
        except Exception as e:
            logger.warning(f"[freelance] failed to save {url[:70]}: {e}")

    # --- Notify matching users ----------------------------------------------
    notified = 0
    if notify:
        from .pipeline import notify_freelance_job
        for job_row in saved_jobs[:40]:          # hard cap on alerts per scan
            try:
                notified += await notify_freelance_job(job_row, trigger_user_id=user_id)
            except Exception as e:
                logger.warning(f"[freelance] notify failed for {job_row['url'][:60]}: {e}")

    log_scan_finish(scan_id, jobs_found=len(found), jobs_new=len(saved_jobs),
                    error="" if sources_ok else "all sources failed")
    logger.info(f"[freelance] scan done: {len(found)} gigs fetched, "
                f"{len(saved_jobs)} new, {sources_ok} sources ok, {notified} alerts sent")

    return {
        "scanned": True,
        "found": len(found),
        "new": len(saved_jobs),
        "notified": notified,
        "sources_ok": sources_ok,
        "fields": fields or "all",
        "user_id": user_id,
    }
