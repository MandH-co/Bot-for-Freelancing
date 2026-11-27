"""
Telegram bot for Freelancer_Bot (JobRadar engine).

LOGIN FLOW (Phase 3 — username + 6-digit code via bot):
  1. User opens dashboard → "Login with Telegram" → enters their Telegram username
  2. Dashboard calls POST /api/auth/request-code with {username}
  3. Backend looks up the user (must have previously sent /start to the bot),
     generates a 6-digit code, and SENDS IT TO THE USER'S TELEGRAM CHAT via the bot.
  4. User enters the code on the dashboard
  5. Dashboard calls POST /api/auth/verify-code with {code} → session created → logged in

Bot /start command:
  - Registers/refreshes the user's telegram_user_id + chat_id + username
  - Tells them to go back to the dashboard and log in
"""

import asyncio
import json
import logging
import os
from typing import Optional

import httpx

from .config import settings
from .database import (
    register_telegram_user, get_user_by_telegram_id,
    get_user_by_username, create_login_code,
    create_registration_code,
    get_bot_meta, set_bot_meta,
    get_product, create_order,  # store orders (2026-11)
    list_products, list_broadcast_chat_ids,  # store broadcasts (2026-11)
)

logger = logging.getLogger(__name__)


TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"


async def send_text(chat_id: int, text: str) -> bool:
    if not settings.TELEGRAM_BOT_TOKEN:
        return False
    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="sendMessage")
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, data={
                "chat_id": chat_id,
                "text": text[:4096],
                "parse_mode": "HTML",
            })
            resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"Telegram send_text failed: {e}")
        return False


async def send_text_get_id(chat_id: int, text: str) -> Optional[int]:
    """Like send_text but returns the new message's id (None on failure).
    Needed by the owner-relay so we can map an owner's reply back to the
    original user chat."""
    if not settings.TELEGRAM_BOT_TOKEN:
        return None
    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="sendMessage")
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, data={
                "chat_id": chat_id,
                "text": text[:4096],
                "parse_mode": "HTML",
            })
            resp.raise_for_status()
            result = resp.json().get("result") or {}
            return result.get("message_id")
    except Exception as e:
        logger.error(f"Telegram send_text_get_id failed: {e}")
        return None


async def send_photo(chat_id: int, photo_path: str, caption: str) -> bool:
    import os
    if not settings.TELEGRAM_BOT_TOKEN:
        return False
    if not photo_path or not os.path.exists(photo_path):
        return await send_text(chat_id, caption)
    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="sendPhoto")
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            with open(photo_path, "rb") as f:
                files = {"photo": (os.path.basename(photo_path), f, "image/png")}
                data = {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"}
                resp = await client.post(url, data=data, files=files)
                resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"Telegram send_photo failed: {e}")
        return False


def build_caption(job: dict) -> str:
    """Format the Telegram caption for a job.
    Freelance gigs (job_type='freelance') get the dedicated freelance layout;
    legacy job ads keep the original layout below."""
    if (job.get("job_type") or "job") == "freelance":
        try:
            from .pipeline import build_freelance_caption
            return build_freelance_caption(job)
        except Exception:
            pass  # fall through to the legacy caption
    flags = {
        "RS":"🇷🇸","BA":"🇧🇦","ME":"🇲🇪","MK":"🇲🇰","AL":"🇦🇱",
        "BG":"🇧🇬","RO":"🇷🇴","GR":"🇬🇷","HR":"🇭🇷","SI":"🇸🇮",
        "AT":"🇦🇹","DE":"🇩🇪","CH":"🇨🇭","FR":"🇫🇷","BE":"🇧🇪",
        "NL":"🇳🇱","ES":"🇪🇸","PT":"🇵🇹","IT":"🇮🇹","SE":"🇸🇪",
        "NO":"🇳🇴","DK":"🇩🇰","FI":"🇫🇮","IS":"🇮🇸","IE":"🇮🇪",
        "GB":"🇬🇧","PL":"🇵🇱","CZ":"🇨🇿","SK":"🇸🇰","HU":"🇭🇺",
        "LV":"🇱🇻","LT":"🇱🇹","LU":"🇱🇺","MT":"🇲🇹","CY":"🇨🇾",
        "EE":"🇪🇪","RU":"🇷🇺","UA":"🇺🇦","BY":"🇧🇾","MD":"🇲🇩",
        "GE":"🇬🇪","AM":"🇦🇲","AE":"🇦🇪","SA":"🇸🇦","QA":"🇶🇦",
        "KW":"🇰🇼","BH":"🇧🇭","OM":"🇴🇲","IL":"🇮🇱","JO":"🇯🇴",
        "JP":"🇯🇵","KR":"🇰🇷","CN":"🇨🇳","IN":"🇮🇳","PK":"🇵🇰",
        "BD":"🇧🇩","SG":"🇸🇬","HK":"🇭🇰","MY":"🇲🇾","TH":"🇹🇭",
        "PH":"🇵🇭","ID":"🇮🇩","VN":"🇻🇳","TW":"🇹🇼","LK":"🇱🇰",
        "ZA":"🇿🇦","EG":"🇪🇬","NG":"🇳🇬","KE":"🇰🇪","MA":"🇲🇦",
        "TN":"🇹🇳","GH":"🇬🇭","ET":"🇪🇹","US":"🇺🇸","CA":"🇨🇦",
        "MX":"🇲🇽","BR":"🇧🇷","AR":"🇦🇷","CL":"🇨🇱","CO":"🇨🇴",
        "PE":"🇵🇪","CR":"🇨🇷","PA":"🇵🇦","UY":"🇺🇾","AU":"🇦🇺",
        "NZ":"🇳🇿",
    }
    flag = flags.get(job.get("country_code",""), "🌍")

    category_label = {
        "courier": "🛵 Courier (Glovo/Wolt/Bolt/Tazz)",
        "construction": "🏗️ Construction worker",
        "factory": "🏭 Factory worker",
        "driver": "🚚 Driver (Truck / Taxi / Uber / Van)",
        "warehouse": "📦 Warehouse (Picker / Packer / Forklift)",
        "hospitality": "🍳 Hospitality (Cook / Waiter / Kitchen)",
        "cleaning": "🧹 Cleaning (Hotel / Office / Domestic)",
        "caregiving": "🧑‍🤝‍🧑 Caregiver (Elderly / Childcare / Nurse)",
        "sales": "🛍️ Sales & Retail (Shop / Cashier)",
        "security": "👮 Security guard",
    }.get(job.get("category",""), job.get("category",""))

    summary = job.get("ad_summary_en") or job.get("title") or "(no summary)"
    phone = job.get("phone_normalized") or ""
    company = job.get("company") or "(unknown employer)"
    portal = job.get("portal_name") or ""

    lines = [
        f"{flag} <b>{job.get('country_name','')}</b>  •  {category_label}",
        f"<b>Summary:</b> {summary}",
        f"<b>Employer:</b> {company}",
    ]
    if phone:
        lines.append(f"<b>Phone:</b> <code>{phone}</code>")
    else:
        lines.append(f"<b>Phone:</b> (not in ad — see screenshot)")
    if portal:
        lines.append(f"<b>Source:</b> {portal}")
    lines.append(f"<a href=\"{job.get('url','')}\">Open original ad</a>")
    return "\n".join(lines)


async def notify_job(job: dict, chat_id_override: Optional[int] = None,
                     caption_override: Optional[str] = None) -> bool:
    """Send a single job alert. If chat_id_override is given, send to that chat;
    otherwise send to the admin chat from settings.
    caption_override lets the freelance pipeline send its own layout."""
    caption = caption_override or build_caption(job)
    chat_id = chat_id_override or int(settings.TELEGRAM_CHAT_ID or 0)
    if not chat_id:
        logger.error("No chat_id to notify")
        return False
    return await send_photo(
        chat_id=chat_id,
        photo_path=job.get("screenshot_path",""),
        caption=caption,
    )


# ---------------------------------------------------------------------------
# Bot webhook/polling for /start
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Bot conversation flow (2026-11 freelancing mode)
#
#   /start → welcome → (if no field) FIELD SELECTION inline keyboard
#          → (if no CV) "upload your CV as a document"
#          → done: "I'll send you freelance gigs matching your field+CV"
#
#   Callback buttons:  field:<key>  → save field of interest
#                      cv_skip      → skip CV upload
#   Documents:         PDF/DOCX/DOC/TXT → parse + analyze + store skills
#   Commands: /field (re-pick field)  /cv (re-upload CV)  /jobs (scan now)
#             /profile (show setup)   /help
#
# Conversation state is in-memory (per process). If the app restarts mid-
# conversation the user simply sends /start again — acceptable for this app.
# ---------------------------------------------------------------------------

# tg_user_id → {"awaiting": "cv" | None}
_bot_states: dict = {}


# ---------------------------------------------------------------------------
# Owner relay (2026-11) — human takeover support
#
# The bot is connected to the "main" Telegram accounts of the owners (the
# app owner + their friend). Every non-command message a REGULAR user sends
# is relayed to each owner with a small header identifying the user. When an
# owner REPLIES to that relayed message, the bot delivers the reply back to
# the original user as a "team reply". This effectively lets the owners
# interfere and chat as the bot.
#
# Owner accounts can be registered in two ways:
#   1. TELEGRAM_OWNER_IDS env var (comma-separated numeric Telegram IDs).
#   2. At runtime: the first accounts to send /iamowner (max 3) — persisted
#      in the bot_meta DB table so they survive restarts.
# ---------------------------------------------------------------------------

# (owner_chat_id, relayed_message_id) → (user_chat_id, user_display_name)
_relay_map: dict = {}
_MAX_OWNERS = 3


def _owner_ids() -> list:
    """Merged owner IDs from env var + bot_meta table (deduplicated, ordered)."""
    ids = []
    raw = (settings.TELEGRAM_OWNER_IDS or "")
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) not in ids:
            ids.append(int(part))
    stored = get_bot_meta("owner_ids") or ""
    for part in stored.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) not in ids:
            ids.append(int(part))
    return ids


def _save_owner_id(tg_user_id: int) -> bool:
    """Persist an owner ID to the bot_meta table (used by /iamowner)."""
    stored = get_bot_meta("owner_ids") or ""
    ids = []
    for part in stored.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) not in ids:
            ids.append(int(part))
    if tg_user_id in ids:
        return True
    if len(ids) >= _MAX_OWNERS:
        return False
    ids.append(tg_user_id)
    return set_bot_meta("owner_ids", ",".join(map(str, ids)))


def _is_owner(tg_user_id: int) -> bool:
    return tg_user_id in _owner_ids()


async def _relay_to_owners(sender: dict, text: str, user_chat_id: int) -> bool:
    """Forward a user's message to every owner account.
    Returns True if at least one owner received it."""
    owners = _owner_ids()
    if not owners:
        return False
    sender = sender or {}
    tid = sender.get("id") or user_chat_id
    first_name = sender.get("first_name") or ""
    uname = sender.get("username") or ""
    display = first_name or (f"@{uname}" if uname else f"user {tid}")
    ident = f"@{uname}" if uname else "(no @username)"
    header = (
        f"📩 <b>User message</b>\n"
        f"👤 <b>{display}</b> {ident} · id=<code>{tid}</code>\n"
        f"↩️ <i>Reply to THIS message to answer them.</i>\n"
        f"─────────────\n"
    )
    delivered = False
    for oc in owners:
        if oc == user_chat_id:
            continue  # never relay a user back to themselves
        mid = await send_text_get_id(oc, header + text[:3500])
        if mid:
            _relay_map[(oc, mid)] = (user_chat_id, display)
            delivered = True
    return delivered


def _field_keyboard():
    """Inline keyboard with all freelance fields (one tap = pick field)."""
    from .config import FREELANCE_FIELDS
    rows = []
    for key, f in FREELANCE_FIELDS.items():
        rows.append([{"text": f"{f.icon} {f.label_ar} — {f.label_en}",
                      "callback_data": f"field:{key}"}])
    return {"inline_keyboard": rows}


async def _send_field_keyboard(chat_id: int, intro_text: str):
    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="sendMessage")
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, data={
                "chat_id": chat_id,
                "text": intro_text[:4096],
                "parse_mode": "HTML",
                "reply_markup": json.dumps(_field_keyboard(), ensure_ascii=False),
            })
            resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"send field keyboard failed: {e}")
        return False


async def _answer_callback(callback_id: str, text: str = ""):
    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="answerCallbackQuery")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(url, data={"callback_query_id": callback_id,
                                         "text": text[:190]})
    except Exception:
        pass


async def _download_telegram_document(file_id: str) -> Optional[bytes]:
    """Download a document the user sent to the bot (getFile API)."""
    base = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="getFile")
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(base, data={"file_id": file_id})
            r.raise_for_status()
            file_path = r.json().get("result", {}).get("file_path")
            if not file_path:
                return None
            dl = f"https://api.telegram.org/file/bot{settings.TELEGRAM_BOT_TOKEN}/{file_path}"
            r2 = await client.get(dl)
            r2.raise_for_status()
            return r2.content
    except Exception as e:
        logger.error(f"document download failed: {e}")
        return None


def _cv_summary_text(first_name: str, field_key: str, skills: list, source: str) -> str:
    from .config import FREELANCE_FIELDS, field_label
    f = FREELANCE_FIELDS.get(field_key)
    icon = f.icon if f else "💼"
    skills_txt = ", ".join(skills[:10]) if skills else "—"
    return (
        f"✅ <b>تم تحليل سيرتك الذاتية بنجاح!</b>\n"
        f"✅ <b>Your CV was analyzed successfully!</b>\n\n"
        f"👤 {first_name or 'there'}\n"
        f"{icon} <b>مجالك:</b> {field_label(field_key, 'ar')} / {field_label(field_key, 'en')}\n"
        f"🛠 <b>مهارات مكتشفة:</b> {skills_txt}\n"
        f"📄 {source}\n\n"
        f"🎯 من الآن سأرسل لك مشاريع فريلانس مطابقة لمجالك ومهاراتك — "
        f"I'll now send you freelance gigs matching your field and CV skills.\n"
        f"ابعت <code>/jobs</code> في أي وقت للبحث فوراً — send /jobs anytime to search now."
    )


async def _process_cv_document(tg_user_id: int, chat_id: int,
                               file_id: str, file_name: str, size_bytes: int) -> None:
    """Receive a CV document from the user: download, parse, analyze, store."""
    from .database import get_user_by_telegram_id, set_user_cv, set_user_field, get_user_cv
    from .profile_analysis import extract_cv_text, analyze_cv_text

    allowed_ext = (".pdf", ".docx", ".doc", ".txt")
    ext = (file_name or "cv.pdf").lower().rsplit(".", 1)[-1]
    ext = f".{ext}" if ext else ".pdf"
    if ext not in allowed_ext:
        await send_text(chat_id,
            "⚠️ من فضلك ابعت السيرة الذاتية كملف <b>PDF أو DOCX أو TXT</b> (أبعتها كـ Document مش صورة).\n"
            "Please send your CV as a <b>PDF, DOCX or TXT document</b> (not a photo).")
        return
    if size_bytes > settings.MAX_RESUME_SIZE_BYTES:
        await send_text(chat_id, "⚠️ الملف كبير جداً — الحد الأقصى 5MB. File too large (max 5MB).")
        return

    data = await _download_telegram_document(file_id)
    if not data:
        await send_text(chat_id, "⚠️ حصلت مشكلة في استلام الملف، حاول تاني. Couldn't download the file, please try again.")
        return

    import os
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    safe_name = f"tg_{tg_user_id}_cv{ext}"
    path = os.path.join(settings.UPLOAD_DIR, safe_name)
    with open(path, "wb") as f:
        f.write(data)

    text, kind = extract_cv_text(path)
    if not text or len(text.strip()) < 40:
        await send_text(chat_id,
            "⚠️ معرفش أقرا محتوى الملف ده — لو PDF ممتاز تصوير قد يكون نص مش قابل للاستخراج، جرّب PDF نصي.\n"
            "Couldn't extract text from this file — try a text-based PDF or DOCX.")
        return

    user = get_user_by_telegram_id(tg_user_id)
    user_id = user["id"] if user else None
    if not user_id:
        await send_text(chat_id, "⚠️ لازم تبعت /start الأول. Please send /start first.")
        return

    analysis = analyze_cv_text(text, field_hint=user.get("field_of_interest"))
    detected_field = analysis.get("suggested_field") or "general"
    skills = analysis.get("skills") or []

    set_user_cv(user_id, path, text, skills)
    # Auto-set the field from the CV if the user hasn't picked one
    newly_set_field = False
    if not user.get("field_of_interest") and detected_field and detected_field != "general":
        set_user_field(user_id, detected_field)
        newly_set_field = True

    final_field = user.get("field_of_interest") or detected_field
    _bot_states[tg_user_id] = {"awaiting": None}
    await send_text(chat_id, _cv_summary_text(
        user.get("first_name"), final_field, skills,
        source=f"📄 {file_name[:60]} ({kind}, {len(text):,} chars analyzed)"
    ))
    if newly_set_field:
        await send_text(chat_id,
            "🎯 <b>حددت مجالك تلقائياً من السيرة الذاتية.</b>\n"
            "I detected your field automatically from your CV. تغييره في أي وقت: /field")


async def _run_user_scan(tg_user_id: int, chat_id: int) -> None:
    """Trigger an on-demand freelance scan and send results to this user."""
    from .database import get_user_by_telegram_id
    from .freelance import scan_freelance

    user = get_user_by_telegram_id(tg_user_id)
    if not user:
        await send_text(chat_id, "⚠️ ابعت /start الأول لتسجيل حسابك. Send /start first to register.")
        return

    field_key = user.get("field_of_interest") or None
    field_txt = field_key or "all fields"
    await send_text(chat_id,
        f"🔎 <b>جاري البحث عن مشاريع فريلانس جديدة</b> ({field_txt})…\n"
        f"Searching multiple freelance platforms now — Freelancer.com, مستقل Mostaql, "
        f"RemoteOK, Remotive, WeWorkRemotely + web search. النتائج هتوصلك هنا خلال دقيقة تقريباً ⏳")
    try:
        summary = await scan_freelance(fields=[field_key] if field_key else None,
                                       user_id=user["id"], notify=True)
        if summary.get("new"):
            await send_text(chat_id,
                f"✅ البحث خلص — لقيت <b>{summary['new']}</b> مشروع جديد "
                f"(من {summary['sources_ok']} منصات). هتلاقيها فوق في الرسائل دي 👆")
        elif summary.get("found"):
            await send_text(chat_id,
                f"ℹ️ البحث خلص — مفيش مشاريع <b>جديدة</b> دلوقتي "
                f"(دورت على {summary['found']} مشروع وكلها كانت بتوصللك قبل كده). جرّب تاني بعد شوية أو ابعت /jobs.")
        else:
            await send_text(chat_id,
                f"⚠️ البحث خلص من غير نتائج — المنصات مشغولة أو محجوبة مؤقتاً. جرّب تاني بعد 10 دقايق.")
    except Exception as e:
        logger.error(f"user scan failed: {e}")
        await send_text(chat_id, "⚠️ حصل خطأ أثناء البحث — جرّب تاني بعد شوية. Search failed, please try again later.")


async def handle_update(update: dict) -> Optional[dict]:
    """Process a single Telegram update (webhook or polling)."""
    # ---- callback queries (inline keyboard taps) ----
    cb = update.get("callback_query") or {}
    if cb:
        data = cb.get("data") or ""
        cb_id = cb.get("id") or ""
        frm = cb.get("from") or {}
        tg_user_id = frm.get("id")
        msg_chat = (cb.get("message") or {}).get("chat", {})
        chat_id = msg_chat.get("id")
        if not tg_user_id or not chat_id:
            return None
        username = frm.get("username") or ""
        first_name = frm.get("first_name") or ""

        if data.startswith("field:"):
            # NOTE: only import set_user_field here — importing
            # get_user_by_telegram_id inside the function would shadow the
            # module-level import for the WHOLE function (UnboundLocalError).
            from .database import set_user_field
            key = data.split(":", 1)[1].strip()
            from .config import FREELANCE_FIELDS
            if key not in FREELANCE_FIELDS:
                await _answer_callback(cb_id, "unknown field")
                return None
            user = get_user_by_telegram_id(tg_user_id)
            if user:
                set_user_field(user["id"], key)
            await _answer_callback(cb_id, "تم اختيار المجال ✓")
            f = FREELANCE_FIELDS[key]
            await send_text(chat_id,
                f"✅ <b>تم تسجيل مجالك: {f.icon} {f.label_ar} ({f.label_en})</b>\n\n"
                f"📄 دلوقتي ابعت <b>سيرتك الذاتية</b> هنا كملف (PDF / DOCX) عشان أحللها "
                f"وأعرف مهاراتك وأصفي المشاريع اللي تناسبك بالظبط.\n\n"
                f"📄 <b>Now send me your CV</b> as a document (PDF / DOCX) so I can "
                f"analyze your skills and send you matching freelance gigs.\n"
                f"(مفيش سيرة ذاتية؟ ابعت /skip — No CV? send /skip)")
            _bot_states[tg_user_id] = {"awaiting": "cv"}
            return {"status": "field_set", "field": key}

        if data == "cv_skip":
            await _answer_callback(cb_id, "تم ✓")
            _bot_states[tg_user_id] = {"awaiting": None}
            await send_text(chat_id,
                "👍 تمام — من غير سيرة ذاتية هبعتلك مشاريع من مجالك بس.\n"
                "OK — without a CV I'll send you gigs from your field only.\n"
                "لرفع سيرة ذاتية في أي وقت: ابعت ملف هنا أو ابعت /cv")
            return {"status": "cv_skipped"}

        return None

    # ---- messages ----
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat_id = message.get("chat", {}).get("id")
    user = message.get("from") or {}
    tg_user_id = user.get("id")
    username = user.get("username") or ""
    first_name = user.get("first_name") or ""

    if not chat_id or not tg_user_id:
        return None

    state = _bot_states.get(tg_user_id, {})

    # ---- document (CV upload) ----
    doc = message.get("document") or {}
    if doc:
        await _process_cv_document(
            tg_user_id, chat_id,
            file_id=doc.get("file_id", ""),
            file_name=doc.get("file_name", "cv.pdf"),
            size_bytes=int(doc.get("file_size") or 0),
        )
        return {"status": "cv_document"}

    # ---- Owner relay: an owner replying to a forwarded user message ----
    # (checked before commands — replies are almost never slash-commands)
    reply = message.get("reply_to_message") or {}
    is_owner = _is_owner(tg_user_id)
    if is_owner and reply and text and not text.startswith("/"):
        mapped = _relay_map.get((chat_id, reply.get("message_id")))
        if mapped:
            uchat, udisp = mapped
            await send_text(uchat,
                f"💬 <b>{settings.APP_NAME} team</b> replied to you:\n\n{text[:3500]}")
            await send_text(chat_id, f"✅ Delivered to {udisp}.")
            return {"status": "owner_reply_relayed"}

    if text.startswith("/start"):
        # Register the user IMMEDIATELY. They can now log in by username + code.
        existing = get_user_by_telegram_id(tg_user_id)
        register_telegram_user(tg_user_id, chat_id, username, first_name)

        # (2026-11 rebrand) The FIRST message every new visitor sees — exact
        # wording per the owner's spec, sent before any onboarding step.
        await send_text(chat_id,
            "Hi we provide You with freelance opportunities as well as low price "
            "subscribtion ai tools...:))"
        )

        bot_link = settings.WEBAPP_PUBLIC_URL or "(the dashboard URL)"
        bot_username = settings.TELEGRAM_BOT_USERNAME or "our_bot"

        # Parse the start payload — format: /start login_<requested_username>
        payload = ""
        if " " in text:
            payload = text.split(" ", 1)[1].strip()

        auto_sent_code = False
        auto_sent_reg_code = False
        if payload.startswith("login_"):
            requested_username = payload[len("login_"):].lstrip("@").strip()
            if requested_username and requested_username.lower() != (username or "").lower():
                await send_text(chat_id,
                    f"📝 Quick note: you typed <code>{requested_username}</code> on the dashboard, "
                    f"but your actual Telegram username is <code>@{username or '(none)'}</code>.\n\n"
                    f"Going forward, please use your real Telegram username on the dashboard."
                )
            try:
                result = await send_login_code_to_user(username or requested_username)
                if result.get("ok"):
                    await send_text(chat_id,
                        f"✅ <b>You're all set, {first_name or username or 'friend'}!</b>\n\n"
                        f"I just sent your 6-digit login code above. Enter it on the dashboard to sign in.\n"
                        f"🌐 Dashboard: {bot_link}"
                    )
                    auto_sent_code = True
                else:
                    err = result.get("error", "")
                    await send_text(chat_id,
                        f"⚠️ Couldn't auto-send your login code: {err}\n\n"
                        f"👉 Go back to the dashboard and click \"Send me a code\" again."
                    )
            except Exception as e:
                logger.error(f"Auto-send code failed: {e}")

        elif payload.startswith("reg_"):
            requested_username = payload[len("reg_"):].lstrip("@").strip()
            if requested_username and requested_username.lower() != (username or "").lower():
                await send_text(chat_id,
                    f"📝 Quick note: you typed <code>{requested_username}</code> on the dashboard, "
                    f"but your actual Telegram username is <code>@{username or '(none)'}</code>.\n\n"
                    f"No worries — I'll send the registration code to your real account now."
                )
            try:
                effective_username = username or requested_username
                result = await send_registration_code_to_user(effective_username)
                if result.get("ok"):
                    await send_text(chat_id,
                        f"✅ <b>Welcome to {settings.APP_NAME}, {first_name or username or 'friend'}!</b>\n\n"
                        f"I just sent your 6-digit registration code above.\n\n"
                        f"👉 Go back to the dashboard, enter the code, then choose a username and password "
                        f"to finish creating your account.\n"
                        f"🌐 Dashboard: {bot_link}"
                    )
                    auto_sent_reg_code = True
                else:
                    err = result.get("error", "")
                    if result.get("already_registered"):
                        await send_text(chat_id,
                            f"ℹ️ <b>You're already registered!</b>\n\n"
                            f"{err}\n\n"
                            f"👉 Go to the dashboard and sign in with your username and password.\n"
                            f"🌐 Dashboard: {bot_link}"
                        )
                    else:
                        await send_text(chat_id,
                            f"⚠️ Couldn't auto-send your registration code: {err}\n\n"
                            f"👉 Go back to the dashboard and click \"Send me a code\" again."
                        )
            except Exception as e:
                logger.error(f"Auto-send registration code failed: {e}")

        elif payload.startswith("order_"):
            # ---- Store order deep-link (2026-11) ----------------------------
            # The public /store page deep-links "Order" buttons here:
            #   https://t.me/<bot>?start=order_<product_id>
            # The bot records the order and notifies every owner account so
            # the team can follow up with the buyer directly in Telegram.
            try:
                pid = int(payload[len("order_"):].strip())
            except ValueError:
                pid = 0
            product = get_product(pid) if pid > 0 else None
            store_link = f"{settings.WEBAPP_PUBLIC_URL}/store".replace("//store", "/store") \
                if settings.WEBAPP_PUBLIC_URL else "/store"
            if not product or not product.get("is_active"):
                await send_text(chat_id,
                    "⚠️ <b>This product is no longer available.</b>\n\n"
                    f"🛍 Browse the full store: {store_link}")
                return {"status": "order_invalid_product"}

            price_txt = f"{product['price']:g} {product['currency']}"
            order_id = create_order(
                product["id"], product["name"],
                telegram_user_id=tg_user_id,
                telegram_username=username,
                first_name=first_name,
                chat_id=chat_id,
            )
            desc = (product.get("description") or "").strip()
            await send_text(chat_id,
                f"🛍 <b>Order #{order_id} received!</b>\n\n"
                f"<b>{product['name']}</b> — {price_txt}\n"
                + (f"{desc[:500]}\n\n" if desc else "\n")
                + f"✅ Our team will contact you here shortly to arrange "
                  f"payment and delivery.\n"
                  f"Thanks for your order, {first_name or username or 'friend'}! 💙")

            # Notify every owner (main) account about the new order.
            for oc in _owner_ids():
                if oc == tg_user_id:
                    continue  # don't notify the buyer about their own order
                await send_text(oc,
                    f"🛒 <b>New order #{order_id}</b>\n"
                    f"📦 {product['name']} ({price_txt})\n"
                    f"👤 {first_name or ''} @{username or 'no username'}"
                    f" (TG id {tg_user_id})\n"
                    f"💬 chat_id {chat_id}\n"
                    f"↩️ Reply to the buyer directly or manage it in the admin portal: "
                    f"{settings.WEBAPP_PUBLIC_URL or ''}/admin")
            return {"status": "order_placed", "order_id": order_id, "product_id": pid}

        if not username and not auto_sent_code and not auto_sent_reg_code:
            await send_text(chat_id,
                f"👋 Welcome to {settings.APP_NAME}, {first_name or 'friend'}!\n\n"
                f"⚠️ <b>Important:</b> Your Telegram account doesn't have a public username set, "
                f"so you can't log in to the dashboard yet.\n\n"
                f"To fix this:\n"
                f"1. Open Telegram Settings → Username\n"
                f"2. Pick a username (e.g. <code>mustafa_ahmed</code>)\n"
                f"3. Send /start to me again\n\n"
                f"Then visit the dashboard and log in with your username."
            )
            return {"status": "no_username"}

        # ---- Freelance onboarding: check field of interest + CV ----
        db_user = get_user_by_telegram_id(tg_user_id)
        if not auto_sent_code and not auto_sent_reg_code and db_user:
            from .database import get_user_cv as _gcv
            field_key = db_user.get("field_of_interest")
            cv = _gcv(db_user["id"])

            if not field_key:
                await _send_field_keyboard(chat_id,
                    f"👋 <b>أهلاً {first_name or username}!</b> أنا بوت <b>{settings.APP_NAME}</b> — "
                    f"بجيبلك أفضل مشاريع <b>الفريلانس</b> من عدة مواقع كل يوم 🇪🇬\n\n"
                    f"<b>الخطوة 1 من 2:</b> اختار مجالك من القايمة: 👇\n\n"
                    f"<i>(Step 1 of 2: pick your freelance field below — "
                    f"I'll use it + your CV to filter gigs just for you)</i>")
                _bot_states[tg_user_id] = {"awaiting": "field"}
                return {"status": "awaiting_field"}
            if not cv.get("skills"):
                await send_text(chat_id,
                    f"✅ مجالك متسجل: <b>{field_key}</b>\n\n"
                    f"<b>الخطوة 2 من 2:</b> ابعت سيرتك الذاتية كملف (PDF / DOCX) عشان أحلل "
                    f"مهاراتك وأرسل لك المشاريع المطابقة بس.\n\n"
                    f"<i>(Step 2 of 2: send your CV as a document — or /skip)</i>")
                _bot_states[tg_user_id] = {"awaiting": "cv"}
                return {"status": "awaiting_cv"}

            # Fully set up
            skills = cv.get("skills") or []
            skills_txt = ", ".join(skills[:8]) if skills else "—"
            from .config import field_label
            await send_text(chat_id,
                f"✅ <b>أنت جاهز!</b> أهلاً {first_name or username} 👋\n\n"
                f"{field_label(field_key, 'en')} 🎯 مجالك: {field_label(field_key, 'ar')}\n"
                f"🛠 مهاراتك: {skills_txt}\n\n"
                f"سأرسل لك مشاريع فريلانس جديدة من Freelancer.com و مستقل و RemoteOK "
                f"و Remotive و WeWorkRemotely والمواقع الإلكترونية كل يوم — "
                f"مطابقة لمجالك ومهاراتك.\n\n"
                f"💡 أوامر سريعة: /jobs بحث فوري · /field تغيير المجال · /cv تحديث السيرة · /profile ملفك")
        return {"status": "registered", "existing_user": bool(existing),
                "auto_sent_code": auto_sent_code, "auto_sent_reg_code": auto_sent_reg_code}

    elif text == "/help":
        await send_text(chat_id,
            f"<b>{settings.APP_NAME} — فريلانس 🇪🇬</b>\n\n"
            "Commands:\n"
            "/start — تسجيل / إعادة الإعداد (Register / setup)\n"
            "/jobs — بحث فوري عن مشاريع جديدة (Search freelance gigs now)\n"
            "/field — تغيير مجالك (Change your field of interest)\n"
            "/cv — تحديث السيرة الذاتية (Upload/replace your CV)\n"
            "/skip — تخطي رفع السيرة (Skip CV upload)\n"
            "/profile — حالة ملفك (Your setup status)\n"
            "/myid — اعرف الـ ID بتاعك (Show your Telegram account ID)\n"
            "/iamowner — تسجيل حسابك كمالك للبوت (Register as a bot owner)\n"
            "/help — المساعدة\n\n"
            "<b>How it works:</b>\n"
            "1. Pick your freelance field\n"
            "2. Send your CV as a document (PDF/DOCX)\n"
            "3. I analyze both and send you matching freelance gigs "
            "from Freelancer.com, مستقل, RemoteOK, Remotive, "
            "WeWorkRemotely and web search."
        )
        return {"status": "help_sent"}

    elif text == "/field":
        await _send_field_keyboard(chat_id, "🎯 اختار مجالك الجديد: / Pick your field:")
        _bot_states[tg_user_id] = {"awaiting": "field"}
        return {"status": "field_keyboard"}

    elif text == "/cv":
        _bot_states[tg_user_id] = {"awaiting": "cv"}
        await send_text(chat_id,
            "📄 ابعت سيرتك الذاتية كملف (PDF / DOCX / TXT).\n"
            "Send your CV as a document now — or /skip to cancel.")
        return {"status": "cv_requested"}

    elif text == "/skip":
        if state.get("awaiting") == "cv":
            _bot_states[tg_user_id] = {"awaiting": None}
            await send_text(chat_id,
                "👍 تخطينا السيرة الذاتية — هبعتلك مشاريع من مجالك بس.\n"
                "Skipped — I'll send gigs from your field only.")
            return {"status": "cv_skipped"}
        await send_text(chat_id, "ℹ️ مفيش حاجة أتخطاها دلوقتي. Nothing to skip right now.")
        return {"status": "skip_noop"}

    elif text == "/profile":
        db_user = get_user_by_telegram_id(tg_user_id)
        if not db_user:
            await send_text(chat_id, "⚠️ ابعت /start الأول. Send /start first.")
            return {"status": "profile_no_user"}
        from .database import get_user_cv as _gcv
        from .config import field_label
        cv = _gcv(db_user["id"])
        field_key = db_user.get("field_of_interest") or ""
        skills = cv.get("skills") or []
        await send_text(chat_id,
            f"👤 <b>ملفك — Your profile</b>\n\n"
            f"🎯 المجال: {field_label(field_key, 'ar') if field_key else '❌ مش متحدد (send /field)'}\n"
            f"📄 السيرة الذاتية: {'✅ متحللة' if cv.get('skills') else '❌ مفيش (send /cv)'}\n"
            f"🛠 المهارات المكتشفة: {', '.join(skills[:10]) if skills else '—'}\n\n"
            f"🌐 Dashboard: {settings.WEBAPP_PUBLIC_URL or '(the dashboard URL)'}")
        return {"status": "profile_sent"}

    elif text == "/jobs":
        await _run_user_scan(tg_user_id, chat_id)
        return {"status": "scan_started"}

    # ---- Owner-relay commands ----
    elif text == "/myid":
        await send_text(chat_id,
            f"🆔 Your Telegram account ID is:\n<code>{tg_user_id}</code>\n\n"
            f"Send <b>/iamowner</b> to register this account as a bot owner — "
            f"users' messages will be forwarded to you and your replies go back to them.")
        return {"status": "myid_sent"}

    elif text == "/iamowner":
        if is_owner:
            await send_text(chat_id, "✅ You are already registered as an owner of this bot.")
        elif _save_owner_id(tg_user_id):
            await send_text(chat_id,
                "👑 <b>You are now a bot owner.</b>\n\n"
                "From now on:\n"
                "• Every message users send to this bot is forwarded to you.\n"
                "• Reply to a forwarded message and your reply is delivered to that user as the bot.\n\n"
                f"Owners so far: {', '.join('<code>' + str(i) + '</code>' for i in _owner_ids())}\n"
                "Let your friend send /iamowner too (max 3 owners).")
        else:
            await send_text(chat_id,
                f"⚠️ Owner slots are full ({_MAX_OWNERS}). "
                f"An existing owner can use /addowner <user_id> to manage the list.")
        return {"status": "iamowner"}

    elif text.startswith("/addowner"):
        if not is_owner:
            await send_text(chat_id, "⚠️ Only owners can add owners.")
            return {"status": "addowner_denied"}
        parts = text.split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await send_text(chat_id,
                "Usage: <code>/addowner &lt;user_id&gt;</code> — ask your friend to send /myid to the bot to get their ID.")
            return {"status": "addowner_usage"}
        new_id = int(parts[1])
        if _save_owner_id(new_id):
            await send_text(chat_id,
                f"👑 Added owner <code>{new_id}</code>. Owners: "
                + ", ".join(f"<code>{i}</code>" for i in _owner_ids()))
            await send_text(new_id,
                "👑 You were added as an owner of this bot. User messages will now be "
                "forwarded to you — reply to any forwarded message to answer the user.")
        else:
            await send_text(chat_id, f"⚠️ Could not add — owner slots full ({_MAX_OWNERS}).")
        return {"status": "addowner"}

    elif text == "/owners":
        if not is_owner:
            await send_text(chat_id, "⚠️ Owners only.")
            return {"status": "owners_denied"}
        ids = _owner_ids()
        await send_text(chat_id,
            "👑 Current owners:\n" +
            ("\n".join(f"• <code>{i}</code>" for i in ids) or "(none)"))
        return {"status": "owners_list"}

    elif text.startswith("/reply"):
        if not is_owner:
            await send_text(chat_id, "⚠️ Owners only.")
            return {"status": "reply_denied"}
        parts = text.split(None, 2)
        if len(parts) < 3 or not parts[1].lstrip("-").isdigit():
            await send_text(chat_id, "Usage: <code>/reply &lt;user_id&gt; &lt;text&gt;</code>")
            return {"status": "reply_usage"}
        target, msg = int(parts[1]), parts[2]
        ok = await send_text(target,
            f"💬 <b>{settings.APP_NAME} team</b> replied to you:\n\n{msg[:3500]}")
        await send_text(chat_id,
            "✅ Delivered." if ok else "⚠️ Could not deliver — the user may have never sent /start to the bot.")
        return {"status": "owner_reply_direct"}

    # Any other text → relay to the owners (human takeover) or fall back to a hint
    elif text:
        if is_owner:
            await send_text(chat_id,
                "ℹ️ You're an owner — to answer a user, reply to one of their forwarded "
                "messages (or use /reply <user_id> <text>).")
            return {"status": "owner_plain_text"}
        relayed = await _relay_to_owners(message.get("from") or {}, text, chat_id)
        if relayed:
            await send_text(chat_id,
                "📩 Your message has been forwarded to our team — they will reply to you here shortly.")
            return {"status": "relayed_to_owners"}
        bot_link = settings.WEBAPP_PUBLIC_URL or "(the dashboard URL)"
        await send_text(chat_id,
            f"👋 Hi {first_name or 'there'}! أنا بوت الفريلانس 🇪🇬\n\n"
            f"ابعت /start لتحديد مجالك ورفع سيرتك الذاتية، و /jobs للبحث الفوري.\n"
            f"To get started, send /start — then pick your freelance field and "
            f"upload your CV. Dashboard: {bot_link}"
        )
        return {"status": "hint_sent"}

    return None


# ---------------------------------------------------------------------------
# Login code dispatch — called from the webapp when user requests a code
# ---------------------------------------------------------------------------

async def send_login_code_to_user(username: str) -> dict:
    """Generate a 6-digit login code and send it to the user's Telegram chat.

    Returns: {"ok": bool, "error": str?, "deep_link": str?}
    If the user hasn't sent /start to the bot yet, we return a deep_link
    that the website can show as a clickable button.
    """
    if not settings.TELEGRAM_BOT_TOKEN:
        return {"ok": False,
                "error": "The Telegram bot is not configured on the server. "
                         "Please contact the administrator."}

    clean_username = (username or "").strip().lstrip("@").strip()
    if not clean_username:
        return {"ok": False, "error": "Please enter a valid Telegram username."}

    bot_username = settings.TELEGRAM_BOT_USERNAME
    if not bot_username:
        return {"ok": False,
                "error": "TELEGRAM_BOT_USERNAME is not configured on the server."}

    user = get_user_by_username(clean_username)

    if not user:
        # Build a simple deep link to open the bot in Telegram. We use the bare
        # t.me/<bot> URL (no ?start= param) because the start parameter was
        # causing 404s in some Telegram clients. The user just needs to press
        # "Start" in the bot chat manually.
        deep_link = f"https://t.me/{bot_username}"
        return {
            "ok": False,
            "needs_start": True,
            "deep_link": deep_link,
            "bot_username": bot_username,
            "error": (
                f"You haven't connected your Telegram to @{bot_username} yet. "
                f"Tap the button below to open the bot in Telegram, then press "
                f"Start. After that, come back here and click \"Send me a code\" again."
            ),
        }

    chat_id = int(user.get("telegram_chat_id") or 0)
    if not chat_id:
        deep_link = f"https://t.me/{bot_username}"
        return {
            "ok": False,
            "needs_start": True,
            "deep_link": deep_link,
            "bot_username": bot_username,
            "error": "Your account is missing a chat_id. Tap the button below to refresh.",
        }

    # Create the 6-digit code (also expires old ones)
    code = create_login_code(
        telegram_user_id=int(user["telegram_user_id"]),
        telegram_chat_id=chat_id,
        username=user.get("username") or "",
        first_name=user.get("first_name") or "",
    )

    # Always prefer the user's real Telegram handle. Per the user's explicit
    # instruction, NEVER fall back to the website `username` field — that's
    # the name they chose for the website, not their Telegram identity, and
    # using it in a Telegram chat is confusing. If telegram_username is missing
    # (rare — means they sent /start before setting a Telegram @handle), use
    # first_name (always set by Telegram on /start).
    tg_handle = user.get("telegram_username") or ""
    if tg_handle:
        display = f"@{tg_handle}"
    else:
        display = user.get("first_name") or "there"
    msg = (
        f"🔐 <b>{settings.APP_NAME} Login Code</b>\n\n"
        f"Hi {display}, here is your one-time login code:\n\n"
        f"<code>{code}</code>\n\n"
        f"⏱️ It expires in 10 minutes.\n"
        f"Enter it on the dashboard to sign in.\n\n"
        f"If you didn't request this code, just ignore this message."
    )
    sent = await send_text(chat_id, msg)
    if not sent:
        return {"ok": False, "error": "Failed to send code via Telegram. Try again in a moment."}
    return {"ok": True}


async def send_registration_code_to_user(username: str) -> dict:
    """Generate a 6-digit REGISTRATION code and send it to the user's Telegram
    chat. This is for NEW user registration (the new unified framework).

    Unlike send_login_code_to_user (which auto-logs-in existing users), this
    function issues a code in the `registration_codes` table. The user must
    then enter the code on the dashboard AND set a username + password to
    finish creating their account.

    Returns: {"ok": bool, "error": str?, "deep_link": str?, "bot_username": str?}
    """
    if not settings.TELEGRAM_BOT_TOKEN:
        return {"ok": False,
                "error": "The Telegram bot is not configured on the server. "
                         "Please contact the administrator."}

    clean_username = (username or "").strip().lstrip("@").strip()
    if not clean_username:
        return {"ok": False, "error": "Please enter a valid Telegram username."}

    bot_username = settings.TELEGRAM_BOT_USERNAME
    if not bot_username:
        return {"ok": False,
                "error": "TELEGRAM_BOT_USERNAME is not configured on the server."}

    # Look up the user — they must have sent /start to the bot first so we
    # have their chat_id (Telegram doesn't allow bots to DM users who haven't
    # initiated the conversation).
    user = get_user_by_username(clean_username)
    if not user:
        deep_link = f"https://t.me/{bot_username}"
        return {
            "ok": False,
            "needs_start": True,
            "deep_link": deep_link,
            "bot_username": bot_username,
            "error": (
                f"You haven't connected your Telegram to @{bot_username} yet. "
                f"Tap the button below to open the bot in Telegram, then press "
                f"Start. After that, come back here and click \"Send me a code\" again."
            ),
        }

    chat_id = int(user.get("telegram_chat_id") or 0)
    if not chat_id:
        deep_link = f"https://t.me/{bot_username}"
        return {
            "ok": False,
            "needs_start": True,
            "deep_link": deep_link,
            "bot_username": bot_username,
            "error": "Your account is missing a chat_id. Tap the button below to refresh.",
        }

    # If this user already has a password, they're already registered — refuse
    # to send a registration code (they should log in instead).
    if user.get("password_hash"):
        return {
            "ok": False,
            "already_registered": True,
            "error": (
                "You're already registered with this Telegram account. "
                "Please sign in with your username and password instead."
            ),
        }

    # Create the 6-digit REGISTRATION code (also expires old ones)
    code = create_registration_code(
        method="telegram",
        identifier=clean_username.lower(),
        telegram_user_id=int(user["telegram_user_id"]),
        telegram_chat_id=chat_id,
        first_name=user.get("first_name") or "",
    )

    # Always prefer the user's real Telegram handle. Per the user's explicit
    # instruction, NEVER fall back to the website `username` field.
    tg_handle = user.get("telegram_username") or ""
    if tg_handle:
        display = f"@{tg_handle}"
    else:
        display = user.get("first_name") or "there"
    msg = (
        f"📝 <b>{settings.APP_NAME} Registration Code</b>\n\n"
        f"Hi {display}, here is your one-time registration code:\n\n"
        f"<code>{code}</code>\n\n"
        f"⏱️ It expires in 10 minutes.\n"
        f"Enter it on the dashboard, then choose a username and password to "
        f"finish creating your account.\n\n"
        f"If you didn't request this code, just ignore this message."
    )
    sent = await send_text(chat_id, msg)
    if not sent:
        return {"ok": False, "error": "Failed to send code via Telegram. Try again in a moment."}
    return {"ok": True, "bot_username": bot_username}


# ---------------------------------------------------------------------------
# Store broadcasts (2026-11)
#
#   * broadcast_new_product  — fired automatically when an admin adds a new
#     product in the admin portal; every registered user gets it immediately.
#   * broadcast_store_catalog — fired twice daily by the scheduler; sends the
#     current catalog of active products to every registered user.
#
# "Registered user" = anyone who has ever sent /start to the bot (so we have
# their chat_id). Send failures (user blocked the bot, deactivated account)
# are logged and skipped — one bad chat never aborts the whole broadcast.
# ---------------------------------------------------------------------------

_BROADCAST_MSG_DELAY = 0.35   # seconds between sends (~3 msg/s, well under limits)
_BROADCAST_CATALOG_MAX = 10   # cap items in a scheduled catalog push


def _product_photo_fs_path(photo_path: str) -> str:
    """Map a product's public URL (/static/product_photos/x.jpg) to its
    filesystem path so send_photo can attach it."""
    if not photo_path:
        return ""
    if photo_path.startswith("/static/"):
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(project_root, photo_path.lstrip("/"))
    return photo_path


def _store_link() -> str:
    url = (settings.WEBAPP_PUBLIC_URL or "").rstrip("/")
    return f"{url}/store" if url else "/store"


def _product_caption(product: dict, header: str = "") -> str:
    """Telegram caption for one product, with a tappable order deep-link."""
    price_txt = f"{float(product.get('price') or 0):g} {product.get('currency') or 'USD'}"
    desc = (product.get("description") or "").strip()
    bot = settings.TELEGRAM_BOT_USERNAME or ""
    order_link = f"https://t.me/{bot}?start=order_{product['id']}" if bot else _store_link()
    lines = []
    if header:
        lines.append(header + "\n")
    lines.append(f"🛍 <b>{product['name']}</b> — 💰 {price_txt}")
    if desc:
        lines.append(f"\n{desc[:700]}")
    lines.append(
        f"\n\n🛒 <a href=\"{order_link}\">Order in one tap</a>  ·  "
        f"🌐 <a href=\"{_store_link()}\">Browse the store</a>"
    )
    return "\n".join(lines)


async def _send_product_to_chat(chat_id: int, product: dict, header: str = "") -> bool:
    """Send one product (photo when available, text otherwise) to a chat."""
    fs_path = _product_photo_fs_path(product.get("photo_path") or "")
    return await send_photo(chat_id, fs_path, _product_caption(product, header))


async def _broadcast(fn, header: str = "") -> dict:
    """Core fan-out loop: run `fn(chat_id)` for every registered chat."""
    chat_ids = list_broadcast_chat_ids()
    sent, failed = 0, 0
    for cid in chat_ids:
        try:
            ok = await fn(cid)
        except Exception as e:
            logger.warning(f"broadcast to {cid} errored: {e}")
            ok = False
        if ok:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(_BROADCAST_MSG_DELAY)
    logger.info(f"Broadcast done ({header or 'store'}): sent={sent} failed={failed} "
                f"total={len(chat_ids)}")
    return {"ok": True, "sent": sent, "failed": failed,
            "total": len(chat_ids), "skipped": not chat_ids}


async def broadcast_new_product(product: dict) -> dict:
    """Send ONE newly-added product to every registered user, immediately."""
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.info("broadcast_new_product skipped — bot token not configured")
        return {"ok": False, "reason": "bot_not_configured"}
    product = product or {}
    if not product.get("id"):
        return {"ok": False, "reason": "no_product"}
    header = "🆕 <b>New in our store!</b>"
    return await _broadcast(lambda cid: _send_product_to_chat(cid, product, header),
                            header=f"new product #{product['id']}")


async def broadcast_store_catalog(reason: str = "scheduled") -> dict:
    """Send the FULL catalog of active products to every registered user.
    Called twice daily by the scheduler and via the admin portal button."""
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.info("broadcast_store_catalog skipped — bot token not configured")
        return {"ok": False, "reason": "bot_not_configured"}
    products = [p for p in list_products(active_only=True)][: _BROADCAST_CATALOG_MAX]
    if not products:
        logger.info("broadcast_store_catalog skipped — no active products")
        return {"ok": False, "reason": "no_products"}

    intro = (
        f"🛍 <b>{settings.APP_NAME} store — today's items</b>\n"
        f"<i>{len(products)} digital product(s) — tap any item to order, "
        f"or browse the store on the website.</i>\n"
        f"🌐 {_store_link()}"
    )

    async def _send_all(cid: int) -> bool:
        ok_intro = await send_text(cid, intro)
        await asyncio.sleep(_BROADCAST_MSG_DELAY)
        ok_items = True
        for p in products:
            r = await _send_product_to_chat(cid, p)
            ok_items = ok_items and r
            await asyncio.sleep(_BROADCAST_MSG_DELAY)
        return ok_intro and ok_items

    return await _broadcast(_send_all, header=f"catalog({reason}, {len(products)} items)")


async def poll_updates():
    """Long-poll Telegram for updates. Run as a background task."""
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.warning("Telegram bot token not set — polling disabled")
        return

    url = TELEGRAM_API.format(token=settings.TELEGRAM_BOT_TOKEN, method="getUpdates")
    offset = 0
    logger.info("Telegram polling started")
    while True:
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(url, data={"offset": offset, "timeout": 50})
                resp.raise_for_status()
                data = resp.json()
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                try:
                    await handle_update(update)
                except Exception as e:
                    logger.error(f"Error handling Telegram update: {e}")
        except asyncio.CancelledError:
            logger.info("Telegram polling cancelled")
            break
        except Exception as e:
            logger.error(f"Telegram poll error: {e}")
            await asyncio.sleep(5)
