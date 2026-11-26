"""
Pipeline — multi-user edition (2026-11: freelancing mode for Egypt).

  - notify_freelance_job(): push a freshly-scraped freelance gig to every
    user whose FIELD OF INTEREST + CV SKILLS match it
  - analyze_and_notify_single(): legacy path for old-style job ads
"""

import asyncio
import json
import logging
from typing import Dict, Any, Optional

from .database import (
    get_job_by_url, update_job_analysis, mark_job_notified_for_user,
    get_unnotified_jobs_for_user, list_users,
)
from .llm import analyze_ad, normalize_phone
from .telegram_bot import notify_job, send_text, build_caption
from .config import COUNTRIES, FREELANCE_FIELDS, settings, field_label

logger = logging.getLogger(__name__)


def _user_display_name(user: dict) -> str:
    """Return the best display name for a user in Telegram messages.

    Preference order (STRICT — never falls back to the website username,
    which the user may have chosen during registration and may differ from
    their real Telegram handle):
      1. telegram_username  → "@aly"           (their real Telegram @handle)
      2. first_name          → "Aly"            (set by Telegram on /start)
      3. "there"             → "there"          (generic fallback)

    IMPORTANT: We do NOT fall back to the website `username` field. Per the
    user's explicit instruction: "send the messages to the telegram username
    of the registered user, not the website username". Falling back to the
    website username would address the user by a name they picked for the
    website (e.g. "aly123") instead of their real Telegram handle, which is
    confusing in a Telegram chat.
    """
    tg = (user.get("telegram_username") or "").strip()
    if tg:
        return f"@{tg}"
    fn = (user.get("first_name") or "").strip()
    if fn:
        return fn
    return "there"


FOREIGNER_PHRASES = [
    "samo državljani", "samo drzavljani", "only citizens", "only nationals",
    "samо građani", "stranci ne", "ne zapošljava strance",
    "ne zaposliva tujce", "nu angaja străini", "nu accepta straini",
    "tik valstybės", "tik piliečiai", "tik piederīgie",
    "requires work permit", "must have citizenship", "local candidates only",
    "nur für staatsbürger", "nur staatsangehörige",
    "solo ciudadanos", "solo nacionales", "alleen voor burgers",
    "kun for borgere", "endast medborgare", "vain kansalaiset",
    "ainult kodanikud", "csak magyar", "numai cetateni",
    "nur inländische", "ustaalizao", "réservé",
    "egyptians only", "saudi nationals only", "qatari nationals",
    "uae nationals only", "gcc nationals",
]


def defensive_foreigners_check(text: str) -> bool:
    t = text.lower()
    return any(p in t for p in FOREIGNER_PHRASES)


async def analyze_and_notify_single(
    country_code: str,
    ad_text: str,
    job_url: str,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Analyze a job, then notify all users (or specific user) who should see it."""
    if not ad_text:
        return {"status": "skip", "reason": "empty text"}

    result = await analyze_ad(country_code, ad_text)
    job = get_job_by_url(job_url)
    if not job:
        return {"status": "skip", "reason": "job not in DB"}

    if not result:
        update_job_analysis(
            job["id"],
            ad_summary_en="(analysis failed)",
            rejects_foreigners=False,
            phone_raw="",
            phone_normalized="",
            has_phone=False,
        )
        # DON'T return here — fall through to notification. Previously, when
        # the LLM was down or rate-limited, jobs were saved to the DB but
        # NEVER notified to the user. Now we notify even without analysis,
        # using the raw ad text as the caption. The user can decide if the
        # job is relevant — better to over-notify than to silently drop.
        logger.info(f"LLM analysis failed for {job_url[:60]} — notifying anyway with raw ad text")
        # Skip the normal analysis path and go straight to notification
        rejects = False
        # Refresh job from DB to get the updated analysis fields
        job = get_job_by_url(job_url)
    else:
        rejects = bool(result.get("rejects_foreigners", False)) or defensive_foreigners_check(ad_text)

        phone_raw = result.get("phone_raw", "")
        phone_norm = result.get("phone_normalized", "")
        if phone_raw and not phone_norm:
            country = COUNTRIES.get(country_code)
            if country:
                phone_norm = normalize_phone(phone_raw, country.dial_code)
        has_phone = bool(phone_norm)

        update_job_analysis(
            job["id"],
            ad_summary_en=result.get("summary_en", "")[:300],
            rejects_foreigners=rejects,
            phone_raw=phone_raw,
            phone_normalized=phone_norm,
            has_phone=has_phone,
        )

        if result.get("is_relevant") is False:
            # RELAXED: only drop jobs the LLM is CONFIDENT are irrelevant (banners,
            # CVs, completely unrelated content). Previously this filter was too
            # aggressive — the LLM was marking legitimate jobs as irrelevant
            # because they contained the word "manager" or didn't perfectly match
            # the courier/factory/driver categories. That caused ALL notifications
            # to be silently dropped, so users never received any jobs.
            # Now we only drop if the ad text is very short (likely a banner/nav
            # element) OR the LLM also returned an empty summary.
            summary = (result.get("summary_en") or "").strip()
            if len(ad_text) < 60 or not summary:
                return {"status": "irrelevant"}
            # Otherwise keep the job — it's better to over-notify than to silently
            # drop everything.
            logger.info(f"Keeping job despite is_relevant=False (has summary + ad_text > 60 chars): {job_url[:60]}")

    if rejects:
        return {"status": "rejected_foreigners"}

    # Notify the triggering user (if any) + admin
    notified_count = 0
    if settings.REALTIME_NOTIFY:
        # Refresh job from DB to get analyzed fields
        job = get_job_by_url(job_url)

        targets = []
        if user_id:
            # Notify the user who triggered the scan
            for u in list_users():
                if u["id"] == user_id:
                    targets.append(u)
                    break
        else:
            # Scheduled scan — notify all users
            targets = list_users()

        # Also notify the admin fallback chat
        admin_chat = settings.TELEGRAM_CHAT_ID
        if admin_chat:
            # Avoid double-sending if the admin is already in targets with the same chat_id
            already_in_targets = any(
                u.get("telegram_chat_id") and str(u["telegram_chat_id"]) == str(admin_chat)
                for u in targets
            )
            if not already_in_targets:
                ok = await notify_job(job, admin_chat)
                if ok:
                    notified_count += 1

        for u in targets:
            # Skip users with no telegram_chat_id (email/password-only users
            # can't receive Telegram notifications — they should set up
            # email notifications in settings instead, or link their Telegram).
            chat_id = u.get("telegram_chat_id")
            if not chat_id:
                logger.debug(f"Skipping notification for user {u.get('id')} — no telegram_chat_id (email-only user)")
                continue
            # Send a short personalized greeting FIRST, addressed to the
            # user's real Telegram @handle (not their website username).
            # This makes it clear who the alert is for and matches the user's
            # request: "send messages to the Telegram username of the
            # registered user, not the website username".
            try:
                display = _user_display_name(u)
                greet = f"👋 Hi {display}, new job for you:"
                await send_text(chat_id, greet)
            except Exception as e:
                logger.debug(f"Personalized greeting failed: {e}")
            # Then send the actual job card (photo + caption)
            ok = await notify_job(job, chat_id)
            if ok:
                mark_job_notified_for_user(u["id"], job["id"])
                notified_count += 1
            await asyncio.sleep(0.8)  # Telegram rate limit safety

    return {"status": "notified", "count": notified_count} if notified_count else {"status": "analyzed_not_notified"}


async def notify_pending_for_user(user_id: int, limit: int = 30) -> int:
    """Send pending notifications to a specific user."""
    from .database import get_unnotified_jobs_for_user
    jobs = get_unnotified_jobs_for_user(user_id, limit=limit)
    if not jobs:
        return 0
    sent = 0
    for job in jobs:
        ok = await notify_job(job, user_chat_id_override=None)
        if ok:
            mark_job_notified_for_user(user_id, job["id"])
            sent += 1
            await asyncio.sleep(1.0)
    return sent


# ---------------------------------------------------------------------------
# FREELANCING MODE (2026-11) — notify matching users about a freelance gig
# ---------------------------------------------------------------------------

def build_freelance_caption(job: dict, match_note: str = "") -> str:
    """Telegram caption for a freelance gig — bilingual (users are Egyptian)."""
    field_key = job.get("category", "") or "general"
    f = FREELANCE_FIELDS.get(field_key)
    icon = f.icon if f else "💼"
    field_en = f.label_en if f else "Freelance"
    field_ar = f.label_ar if f else "فريلانس"

    title = job.get("title") or "(untitled gig)"
    budget = job.get("budget") or ""
    company = job.get("company") or ""
    portal = job.get("portal_name") or ""
    skills = ""
    try:
        raw = json.loads(job.get("skills") or "[]")
        skills = ", ".join(str(s) for s in raw[:8])
    except Exception:
        skills = (job.get("skills") or "")[:120]
    summary = job.get("ad_summary_en") or job.get("ad_summary") or ""
    summary = summary.strip()[:220]

    lines = [
        f"🇪🇬 {icon} <b>فريلانس — Freelance Gig</b>",
        f"<b>Field:</b> {field_ar} / {field_en}",
        f"📌 <b>{title}</b>",
    ]
    if budget:
        lines.append(f"💰 <b>Budget:</b> {budget}")
    if company:
        lines.append(f"🏢 {company}")
    if skills:
        lines.append(f"🛠 <b>Skills:</b> {skills}")
    if summary:
        lines.append(f"\n{summary}")
    if match_note:
        lines.append(f"🎯 {match_note}")
    if portal:
        lines.append(f"📡 Source: {portal}")
    lines.append(f"🔗 <a href=\"{job.get('url','')}\">افتح المشروع — Open gig</a>")
    return "\n".join(lines)


async def notify_freelance_job(job: dict, trigger_user_id: Optional[int] = None) -> int:
    """Push a freelance gig to every matching user's Telegram.

    Matching (profile_analysis.user_job_match):
      - user's field of interest == gig field        (+55)
      - CV skills found in the gig                   (+ up to 25)
      - profile skills/job_title overlap             (+ up to 20)
    Users who haven't set a field or uploaded a CV get a neutral 50 → they
    still receive gigs (better to over-notify than to go silent), and the
    bot nudges them to complete setup.

    Returns the number of users notified.
    """
    from .database import get_user_cv, get_job_by_url
    from .profile_analysis import user_job_match, match_threshold

    # Always work from the DB row (has the id and up-to-date fields)
    db_job = get_job_by_url(job["url"]) if job.get("url") else None
    if not db_job:
        return 0

    threshold = match_threshold()
    users = list_users()
    if trigger_user_id:
        # Triggering user first, everyone else after
        users.sort(key=lambda u: 0 if u["id"] == trigger_user_id else 1)

    notified = 0
    for u in users:
        chat_id = u.get("telegram_chat_id")
        if not chat_id:
            continue
        try:
            cv_info = get_user_cv(u["id"])
            score = user_job_match(u, db_job, cv_info=cv_info)
        except Exception as e:
            logger.debug(f"match error user={u.get('id')}: {e}")
            continue
        if score < threshold:
            logger.debug(f"[freelance] skip user={u.get('id')} score={score} < {threshold}")
            continue

        display = _user_display_name(u)
        field_ar = field_label(db_job.get("category", ""), "ar")
        match_note = f"يلائم مجالك: <b>{field_ar}</b> · Match score {score}/100"
        if not (u.get("field_of_interest") or cv_info.get("skills")):
            match_note = ("💡 أكمل إعداد ملفك: اختر مجالك وارفع سيرتك الذاتية "
                          "عن طريق البوت لأصفي المشاريع لك بدقة — "
                          "send /start to set your field + CV")

        try:
            await send_text(chat_id, f"👋 Hi {display}, new freelance project for you:")
        except Exception:
            pass

        caption = build_freelance_caption(db_job, match_note=match_note)
        ok = await notify_job(db_job, chat_id_override=int(chat_id), caption_override=caption)
        if ok:
            mark_job_notified_for_user(u["id"], db_job["id"])
            notified += 1
        await asyncio.sleep(0.8)   # Telegram rate-limit safety

    # Admin fallback chat (same as before) — only if no user matched
    admin_chat = settings.TELEGRAM_CHAT_ID
    if notified == 0 and admin_chat:
        already = any(
            u.get("telegram_chat_id") and str(u["telegram_chat_id"]) == str(admin_chat)
            for u in users
        )
        if not already:
            caption = build_freelance_caption(db_job)
            if await notify_job(db_job, chat_id_override=int(admin_chat), caption_override=caption):
                notified += 1

    return notified


async def run_pipeline():
    """Batch fallback: notify all users of pending jobs."""
    sent_total = 0
    for user in list_users():
        sent_total += await notify_pending_for_user(user["id"])
    logger.info(f"Pipeline (batch): sent {sent_total} notifications.")
    return {"notified": sent_total}
