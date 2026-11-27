"""
CV parsing + field-of-interest analysis (2026-11 pivot).

The bot asks every Egyptian freelancer for:
  1. their FIELD OF INTEREST (inline keyboard, one tap)
  2. their CV (PDF / DOCX / TXT document)

This module:
  - extracts raw text from the uploaded CV (pypdf for PDF, zipfile for DOCX,
    plain read for TXT — no heavy dependencies)
  - analyzes the text: which freelance fields does this person work in, and
    which skills do they list (bilingual: English + Arabic CVs are both
    supported — Egyptian users often mix both languages in one CV)
  - provides match_score() used by the notification pipeline to decide which
    freelance gigs are relevant for each user

Everything is deterministic keyword matching — no external API needed, works
offline, and never crashes on a weird CV.
"""

import json
import logging
import re
import zipfile
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

def extract_cv_text(path: str) -> Tuple[str, str]:
    """Extract text from a CV file.

    Returns (text, kind) where kind is 'pdf' | 'docx' | 'txt' | 'unknown'.
    Never raises — returns ('', 'unknown') on any failure.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except Exception:
        return "", "unknown"

    try:
        if head.startswith(b"%PDF"):
            return _extract_pdf(path), "pdf"
        if head[:2] == b"PK":  # zip → docx
            return _extract_docx(path), "docx"
        # Try plain text (UTF-8 with fallback)
        raw = open(path, "rb").read()
        for enc in ("utf-8", "utf-16", "cp1256", "latin-1"):
            try:
                return raw.decode(enc), "txt"
            except Exception:
                continue
    except Exception as e:
        logger.warning(f"CV extraction failed for {path}: {e}")
    return "", "unknown"


def _extract_pdf(path: str) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        chunks = []
        for page in reader.pages[:30]:   # cap at 30 pages — CVs are short
            try:
                chunks.append(page.extract_text() or "")
            except Exception:
                continue
        return "\n".join(chunks)
    except ImportError:
        logger.warning("pypdf not installed — cannot extract PDF text")
        return ""
    except Exception as e:
        logger.warning(f"PDF text extraction failed: {e}")
        return ""


def _extract_docx(path: str) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
        # <w:p> = paragraph break; <w:t> = text run
        xml = xml.replace("</w:p>", "\n")
        text = re.sub(r"<[^>]+>", "", xml)
        text = (text.replace("&amp;", "&").replace("&lt;", "<")
                .replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'"))
        return text
    except Exception as e:
        logger.warning(f"DOCX text extraction failed: {e}")
        return ""


# ---------------------------------------------------------------------------
# CV analysis — detect fields + skills
# ---------------------------------------------------------------------------

def analyze_cv_text(cv_text: str, field_hint: Optional[str] = None) -> Dict:
    """Analyze CV text.

    Returns:
        {
          "fields": {field_key: score, ...}     # ranked field detection
          "suggested_field": str                # best field (or the hint)
          "skills": [str, ...]                  # skills found in the CV
        }
    """
    text = (cv_text or "").lower()
    if len(text) > 40000:
        text = text[:40000]

    from .config import FREELANCE_FIELDS

    # --- field detection ----------------------------------------------------
    field_scores: Dict[str, float] = {}
    for key, f in FREELANCE_FIELDS.items():
        score = 0.0
        for kw in f.skills:
            if kw.lower() in text:
                # A CV listing MANY matching skills for one field is a strong signal
                score += 2.0
        # Section keywords ("experience in design", "خبرة في الترجمة") weigh more
        for kw in f.keywords_ar.split():
            if kw in text:
                score += 1.5
        field_scores[key] = score

    ranked = sorted(field_scores.items(), key=lambda kv: -kv[1])
    suggested = field_hint if field_hint in FREELANCE_FIELDS else (
        ranked[0][0] if ranked and ranked[0][1] >= 4.0 else (field_hint or "general")
    )

    # --- skill extraction ----------------------------------------------------
    skills: List[str] = []
    if field_hint and field_hint in FREELANCE_FIELDS:
        # skills of the user's chosen field first (they're the most relevant)
        skills.extend(FREELANCE_FIELDS[field_hint].skills)
    # then skills detected in the CV across ALL fields
    detected = set()
    for key, f in FREELANCE_FIELDS.items():
        for kw in f.skills:
            if kw.lower() in text:
                detected.add(kw)
    for s in detected:
        if s not in skills:
            skills.append(s)

    return {
        "fields": {k: v for k, v in ranked if v > 0},
        "suggested_field": suggested,
        "skills": skills[:40],
    }


# ---------------------------------------------------------------------------
# Job ↔ user matching
# ---------------------------------------------------------------------------

def user_job_match(user: dict, job: dict, cv_info: Optional[Dict] = None) -> int:
    """Score how well a freelance job matches a user (0–100).

    Signals:
      + 55  job category == user's field of interest
      + up to 25 for CV skills appearing in the job title/summary/skills
      + up to 20 for the user's profile skills / job_title text
    Users WITHOUT a field and without a CV get a neutral 50 (they receive
    everything — the bot nudges them to complete setup).
    """
    field_key = (user.get("field_of_interest") or "").strip()
    from .config import FREELANCE_FIELDS

    if not cv_info:
        from .database import get_user_cv
        cv_info = get_user_cv(user["id"])

    title = (job.get("title") or "").lower()
    summary = (job.get("ad_summary_en") or job.get("ad_summary") or "").lower()
    job_skills = ""
    try:
        job_skills = " ".join(json.loads(job.get("skills") or "[]")).lower()
    except Exception:
        job_skills = (job.get("skills") or "").lower()
    haystack = f"{title} {title} {summary} {job_skills}"

    if not field_key and not cv_info.get("skills"):
        return 50  # profile not set up yet — neutral

    score = 0
    # 1) field match
    if field_key:
        if job.get("category") == field_key:
            score += 55
        else:
            f = FREELANCE_FIELDS.get(field_key)
            if f:
                # soft match: any of the field's keywords in the job text
                hits = sum(1 for kw in f.skills if kw.lower() in haystack)
                score += min(30, hits * 10)
    # 2) CV skills
    cv_skills = cv_info.get("skills") or []
    if cv_skills:
        hits = sum(1 for s in cv_skills if s.lower() in haystack)
        score += min(25, hits * 6)
    # 3) user profile skills / job title
    profile_text = f"{user.get('skills') or ''} {user.get('job_title') or ''}".lower()
    if profile_text.strip():
        words = [w for w in profile_text.split() if len(w) > 3][:10]
        hits = sum(1 for w in words if w in haystack)
        score += min(20, hits * 5)

    return min(100, score)


def match_threshold() -> int:
    """Minimum match score for a gig to be pushed to a user via Telegram.
    Lower (more permissive) than a strict filter on purpose: a few borderline
    gigs are better than silence. Configurable via env MATCH_THRESHOLD."""
    import os
    return int(os.getenv("MATCH_THRESHOLD", "35"))
