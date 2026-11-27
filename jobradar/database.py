"""
SQLite database layer — multi-user edition.
Adds users table, login_codes table, user_searches, user_job_notifications.
"""

import sqlite3
import json
import secrets
import logging
from datetime import datetime, timedelta
from contextlib import contextmanager
from typing import Optional, List, Dict, Any

from .config import settings

logger = logging.getLogger(__name__)


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER UNIQUE,
    telegram_chat_id INTEGER,
    username TEXT,
    -- Telegram username (kept SEPARATE from the website username so that
    -- picking a different website username during registration does NOT
    -- overwrite the user's real Telegram handle). Used for Telegram-side
    -- display ("Hi @tg_username") and for looking up users who log in
    -- with their Telegram handle.
    telegram_username TEXT,
    first_name TEXT,
    email TEXT UNIQUE,
    password_hash TEXT,
    auth_provider TEXT DEFAULT 'telegram',
    -- Profile fields (2026-07)
    profile_photo_path TEXT,
    bio TEXT,
    job_title TEXT,
    location TEXT,
    phone TEXT,
    skills TEXT,
    experience_years INTEGER,
    website TEXT,
    linkedin TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS login_codes (
    code TEXT PRIMARY KEY,
    telegram_user_id INTEGER NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    username TEXT,
    first_name TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_sessions (
    session_token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS user_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    countries TEXT NOT NULL,        -- JSON list
    categories TEXT NOT NULL,       -- JSON list
    created_at TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT UNIQUE NOT NULL,
    title TEXT,
    company TEXT,
    country_code TEXT NOT NULL,
    country_name TEXT,
    category TEXT NOT NULL,
    portal_name TEXT,
    phone_raw TEXT,
    phone_normalized TEXT,
    ad_summary TEXT,
    ad_summary_en TEXT,
    full_text TEXT,
    screenshot_path TEXT,
    rejects_foreigners INTEGER DEFAULT 0,
    has_phone INTEGER DEFAULT 0,
    posted_at TEXT,
    discovered_at TEXT NOT NULL,
    status TEXT DEFAULT 'new'
);

CREATE INDEX IF NOT EXISTS idx_jobs_country ON jobs(country_code);
CREATE INDEX IF NOT EXISTS idx_jobs_category ON jobs(category);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS user_job_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    notified_at TEXT NOT NULL,
    UNIQUE(user_id, job_id),
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS scan_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    user_id INTEGER,
    countries TEXT,
    categories TEXT,
    jobs_found INTEGER DEFAULT 0,
    jobs_new INTEGER DEFAULT 0,
    error TEXT
);

-- Phase 2 tables
CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    countries TEXT NOT NULL,        -- JSON list of country codes
    categories TEXT NOT NULL,       -- JSON list of category keys
    keywords TEXT,                  -- optional extra keywords
    created_at TEXT NOT NULL,
    last_run_at TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, job_id),
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'applied',  -- applied | interview | offer | rejected
    applied_at TEXT NOT NULL,
    notes TEXT,
    UNIQUE(user_id, job_id),
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER PRIMARY KEY,
    notify_telegram INTEGER DEFAULT 1,
    notify_email INTEGER DEFAULT 0,
    email TEXT,
    min_salary TEXT,
    max_commute_km INTEGER,
    resume_path TEXT,
    email_digest INTEGER DEFAULT 0,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

-- Phase 3 tables
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,           -- login | favorite_add | favorite_remove | application_* | saved_search_* | scan_* | settings_update
    entity_type TEXT,               -- job | saved_search | application | settings
    entity_id INTEGER,
    details TEXT,                   -- JSON blob
    created_at TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_activity_user ON activity_log(user_id);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_log(created_at);

CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    to_email TEXT NOT NULL,
    subject TEXT,
    body_preview TEXT,
    status TEXT NOT NULL,           -- sent | failed
    error TEXT,
    sent_at TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS job_alert_digest (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    saved_search_id INTEGER,
    new_jobs_count INTEGER DEFAULT 0,
    sent_at TEXT NOT NULL,
    channel TEXT NOT NULL,           -- telegram | email
    FOREIGN KEY(user_id) REFERENCES users(id),
    FOREIGN KEY(saved_search_id) REFERENCES saved_searches(id)
);

-- Registration codes (new unified framework, 2026-07)
-- Stores 6-digit verification codes for BOTH email and Telegram registration.
-- A code is issued when the user requests registration; it's consumed when
-- they finish creating their account (set username + password).
CREATE TABLE IF NOT EXISTS registration_codes (
    code TEXT PRIMARY KEY,
    method TEXT NOT NULL,            -- 'email' | 'telegram'
    identifier TEXT NOT NULL,        -- email address OR telegram username (lowercase, no @)
    telegram_user_id INTEGER,        -- nullable, only for telegram method
    telegram_chat_id INTEGER,        -- nullable, only for telegram method
    first_name TEXT,                 -- nullable, only for telegram method
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_reg_codes_method_identifier
    ON registration_codes(method, identifier, used);

-- Profile fields (2026-07) — let users build a profile with photo, bio, skills, etc.
-- Added via idempotent ALTER TABLE migrations below for existing databases.

-- Bot metadata (2026-11) — tiny key-value store for bot-level settings that
-- must survive restarts. Used mainly for the owner-relay feature: the list
-- of "main" Telegram accounts (owner IDs) that user messages get forwarded
-- to, and that can reply back through the bot.
CREATE TABLE IF NOT EXISTS bot_meta (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);

-- Admin portal accounts (2026-11) — the site owners. SEPARATE from the
-- regular `users` table: they log in with username + password at /admin
-- (no Telegram involvement) and get traffic analytics + store management.
CREATE TABLE IF NOT EXISTS admin_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    display_name TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token TEXT PRIMARY KEY,
    admin_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY(admin_id) REFERENCES admin_users(id)
);

-- Digital products store (2026-11). Admins add/edit products from the
-- admin portal; visitors browse them on the public /store page.
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    price REAL NOT NULL DEFAULT 0,
    currency TEXT DEFAULT 'USD',
    photo_path TEXT,
    is_active INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

-- Store orders. Created when a visitor taps "Order" on the storefront,
-- which deep-links them into the Telegram bot with /start order_<id>;
-- the bot records the order here and notifies the owner accounts.
CREATE TABLE IF NOT EXISTS store_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    product_name TEXT,
    telegram_user_id INTEGER,
    telegram_username TEXT,
    first_name TEXT,
    chat_id INTEGER,
    status TEXT DEFAULT 'new',      -- new | contacted | done | cancelled
    created_at TEXT NOT NULL,
    FOREIGN KEY(product_id) REFERENCES products(id)
);

-- Visit analytics (2026-11). One row per page view (GET requests that are
-- not /api/, /static/ or screenshots). Geo resolved best-effort from IP.
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    visitor_id TEXT,                -- long-lived cookie identifying the browser
    user_id INTEGER,                -- logged-in user (nullable for anonymous)
    ip TEXT,
    country_code TEXT,
    country_name TEXT,
    city TEXT,
    path TEXT,
    referrer TEXT,
    user_agent TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visits_created ON visits(created_at);
CREATE INDEX IF NOT EXISTS idx_visits_visitor ON visits(visitor_id);
CREATE INDEX IF NOT EXISTS idx_visits_user ON visits(user_id);
"""

# Migrations for existing databases (idempotent — safe to run multiple times)
MIGRATIONS = [
    "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
    "CREATE INDEX IF NOT EXISTS idx_favorites_user ON favorites(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_applications_user ON applications(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_saved_searches_user ON saved_searches(user_id)",
    # Phase 3 — add new columns to existing tables (idempotent: wrapped in try/except)
    "ALTER TABLE user_settings ADD COLUMN resume_path TEXT",
    "ALTER TABLE user_settings ADD COLUMN email_digest INTEGER DEFAULT 0",
    "ALTER TABLE saved_searches ADD COLUMN schedule_frequency TEXT DEFAULT 'off'",  # off | daily | weekly
    "ALTER TABLE saved_searches ADD COLUMN last_notified_at TEXT",
    # Multi-auth: add email/password columns to users table
    "ALTER TABLE users ADD COLUMN email TEXT",
    "ALTER TABLE users ADD COLUMN password_hash TEXT",
    "ALTER TABLE users ADD COLUMN auth_provider TEXT DEFAULT 'telegram'",
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    # Profile fields (2026-07) — profile photo, bio, professional details
    "ALTER TABLE users ADD COLUMN profile_photo_path TEXT",
    "ALTER TABLE users ADD COLUMN bio TEXT",
    "ALTER TABLE users ADD COLUMN job_title TEXT",
    "ALTER TABLE users ADD COLUMN location TEXT",
    "ALTER TABLE users ADD COLUMN phone TEXT",
    "ALTER TABLE users ADD COLUMN skills TEXT",
    "ALTER TABLE users ADD COLUMN experience_years INTEGER",
    "ALTER TABLE users ADD COLUMN website TEXT",
    "ALTER TABLE users ADD COLUMN linkedin TEXT",
    # Freelancing mode (2026-11) — field of interest + CV per user
    "ALTER TABLE users ADD COLUMN field_of_interest TEXT",
    "ALTER TABLE users ADD COLUMN cv_path TEXT",
    "ALTER TABLE users ADD COLUMN cv_text TEXT",
    "ALTER TABLE users ADD COLUMN cv_skills TEXT",          # JSON list of detected skills
    "ALTER TABLE users ADD COLUMN cv_updated_at TEXT",
    # Freelancing mode (2026-11) — richer job rows
    "ALTER TABLE jobs ADD COLUMN job_type TEXT DEFAULT 'job'",   # 'freelance' | 'job'
    "ALTER TABLE jobs ADD COLUMN budget TEXT",                   # e.g. "$250-750 USD"
    "ALTER TABLE jobs ADD COLUMN skills TEXT",                   # JSON list of platform tags
    # Telegram username (separate from website username). Idempotent —
    # existing rows get NULL, which we then backfill from `username` for
    # telegram-registered users (see init_db backfill below).
    "ALTER TABLE users ADD COLUMN telegram_username TEXT",
]


def _migrate_users_table_drop_notnull(conn):
    """SQLite cannot remove NOT NULL constraints via ALTER TABLE. To support
    email-only users (who have no telegram_user_id), we rebuild the users
    table with the new nullable schema and copy existing data over.

    This is idempotent — if the table already has the new schema (nullable
    telegram_user_id), it's a no-op.
    """
    try:
        cur = conn.execute("PRAGMA table_info(users)")
        cols = {row[1]: row for row in cur.fetchall()}
        tg_col = cols.get("telegram_user_id")
        if not tg_col:
            return  # table doesn't exist yet (will be created by SCHEMA)
        notnull = tg_col[3]  # 3 = notnull flag
        if not notnull:
            return  # already nullable, nothing to do

        logger.info("Migrating users table: dropping NOT NULL on telegram_user_id/telegram_chat_id")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER UNIQUE,
                telegram_chat_id INTEGER,
                username TEXT,
                first_name TEXT,
                email TEXT UNIQUE,
                password_hash TEXT,
                auth_provider TEXT DEFAULT 'telegram',
                created_at TEXT NOT NULL,
                last_login_at TEXT
            );
            INSERT OR IGNORE INTO users_new
                (id, telegram_user_id, telegram_chat_id, username, first_name,
                 email, password_hash, auth_provider, created_at, last_login_at)
            SELECT
                id, telegram_user_id, telegram_chat_id, username, first_name,
                NULL, NULL, 'telegram', created_at, last_login_at
            FROM users;
            DROP TABLE users;
            ALTER TABLE users_new RENAME TO users;
            CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
        """)
        logger.info("users table migration complete")
    except Exception as e:
        logger.warning(f"users table migration skipped: {e}")


@contextmanager
def get_conn():
    conn = sqlite3.connect(settings.DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        # Run the users-table migration first (drops NOT NULL on telegram_user_id)
        # so the ALTER TABLE migrations below don't conflict.
        _migrate_users_table_drop_notnull(conn)
        for stmt in MIGRATIONS:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                # Likely "duplicate column name" — idempotent, ignore.
                pass

        # Backfill telegram_username for existing Telegram-registered users.
        # Before this migration, the Telegram username was stored in `username`
        # and got overwritten when the user picked a different website username
        # during registration. We can't recover the original Telegram handle
        # in that case, but for users who NEVER changed it (username still
        # equals the Telegram handle), we copy it across so the new column is
        # populated. Users who did change it will have telegram_username=NULL
        # and the display logic will fall back to first_name.
        try:
            # Get column list to check if telegram_username exists yet
            cur = conn.execute("PRAGMA table_info(users)")
            col_names = {row[1] for row in cur.fetchall()}
            if "telegram_username" in col_names:
                # Copy username → telegram_username for telegram-authenticated
                # users where telegram_username is still NULL. We can't tell
                # with 100% certainty which `username` values are real TG
                # handles vs. website-chosen ones, so we only backfill when
                # auth_provider='telegram' AND the user has a telegram_user_id
                # (i.e. they really did come via Telegram).
                conn.execute("""
                    UPDATE users
                       SET telegram_username = username
                     WHERE telegram_username IS NULL
                       AND auth_provider = 'telegram'
                       AND telegram_user_id IS NOT NULL
                       AND username IS NOT NULL
                       AND username != ''
                """)
                # Also create an index on telegram_username for fast lookups
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_users_telegram_username "
                    "ON users(LOWER(telegram_username))"
                )
        except Exception as e:
            logger.warning(f"telegram_username backfill skipped: {e}")

    # Seed the two owner accounts (idempotent) so they can always log in
    # at /admin with the credentials the site owner chose.
    # NOTE: deliberately OUTSIDE the `with get_conn()` block above — seeding
    # opens its own connection, and SQLite would deadlock (database is
    # locked) if it ran while init_db's connection still held the write lock.
    try:
        seed_admin_accounts()
    except Exception as e:
        logger.warning(f"admin seed skipped: {e}")


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def upsert_job(job: Dict[str, Any]) -> bool:
    """Insert a new job or skip if URL exists. Returns True if newly inserted."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO jobs
            (url, title, company, country_code, country_name, category, portal_name,
             phone_raw, phone_normalized, ad_summary, ad_summary_en, full_text,
             screenshot_path, rejects_foreigners, has_phone, posted_at, discovered_at, status,
             job_type, budget, skills)
            VALUES
            (:url, :title, :company, :country_code, :country_name, :category, :portal_name,
             :phone_raw, :phone_normalized, :ad_summary, :ad_summary_en, :full_text,
             :screenshot_path, :rejects_foreigners, :has_phone, :posted_at, :discovered_at, 'new',
             :job_type, :budget, :skills)
            """,
            {
                "url": job["url"],
                "title": job.get("title", ""),
                "company": job.get("company", ""),
                "country_code": job["country_code"],
                "country_name": job.get("country_name", ""),
                "category": job["category"],
                "portal_name": job.get("portal_name", ""),
                "phone_raw": job.get("phone_raw", ""),
                "phone_normalized": job.get("phone_normalized", ""),
                "ad_summary": job.get("ad_summary", ""),
                "ad_summary_en": job.get("ad_summary_en", ""),
                "full_text": job.get("full_text", ""),
                "screenshot_path": job.get("screenshot_path", ""),
                "rejects_foreigners": int(job.get("rejects_foreigners", False)),
                "has_phone": int(job.get("has_phone", False)),
                "posted_at": job.get("posted_at", ""),
                "discovered_at": datetime.utcnow().isoformat(),
                "job_type": job.get("job_type", "freelance"),
                "budget": job.get("budget", ""),
                "skills": job.get("skills", ""),
            },
        )
        return cur.rowcount > 0


def update_job_analysis(job_id: int, *, ad_summary_en: str, rejects_foreigners: bool,
                       phone_raw: str, phone_normalized: str, has_phone: bool):
    with get_conn() as conn:
        conn.execute(
            """UPDATE jobs SET ad_summary_en=?, rejects_foreigners=?, phone_raw=?,
               phone_normalized=?, has_phone=? WHERE id=?""",
            (ad_summary_en, int(rejects_foreigners), phone_raw, phone_normalized,
             int(has_phone), job_id),
        )


def get_job_by_url(url: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE url=?", (url,)).fetchone()
        return dict(row) if row else None


def mark_job_notified_for_user(user_id: int, job_id: int):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO user_job_notifications (user_id, job_id, notified_at) VALUES (?, ?, ?)",
            (user_id, job_id, datetime.utcnow().isoformat()),
        )


def get_unnotified_jobs_for_user(user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    """Get jobs this user hasn't been notified about yet (and which are eligible)."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT j.* FROM jobs j
            LEFT JOIN user_job_notifications ujn ON j.id = ujn.job_id AND ujn.user_id = ?
            WHERE ujn.id IS NULL
              AND j.rejects_foreigners = 0
              AND j.ad_summary_en != '(analysis failed)'
              AND j.ad_summary_en != ''
            ORDER BY j.discovered_at ASC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def list_jobs(country_codes: Optional[List[str]] = None,
              categories: Optional[List[str]] = None,
              status: Optional[str] = None, limit: int = 300) -> List[Dict[str, Any]]:
    query = "SELECT * FROM jobs WHERE 1=1"
    params: list = []
    if country_codes:
        placeholders = ",".join("?" * len(country_codes))
        query += f" AND country_code IN ({placeholders})"
        params.extend(country_codes)
    if categories:
        placeholders = ",".join("?" * len(categories))
        query += f" AND category IN ({placeholders})"
        params.extend(categories)
    if status:
        query += " AND status = ?"
        params.append(status)
    query += " ORDER BY discovered_at DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_job(job_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None


def set_job_status(job_id: int, status: str):
    with get_conn() as conn:
        conn.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))


def count_jobs() -> Dict[str, int]:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        eligible = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE rejects_foreigners=0 AND ad_summary_en != '' AND ad_summary_en != '(analysis failed)'"
        ).fetchone()[0]
        return {"total": total, "eligible": eligible}


def update_job_full_text_and_screenshot(job_id: int, full_text: str, screenshot_path: str):
    """Update a job's full_text + screenshot_path after a detail-page upgrade fetch.
    Used by the listing-first scraper to enrich jobs in-place."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET full_text=?, screenshot_path=? WHERE id=?",
            (full_text[:6000], screenshot_path, job_id),
        )


def list_recent_jobs_for_portal(country_code: str, category: str,
                                portal_name: str, limit: int = 15) -> List[Dict[str, Any]]:
    """Return the most recently-inserted jobs for a given (country, category, portal).
    Used by the scraper to enrich+analyze the batch of jobs it just inserted."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM jobs
               WHERE country_code=? AND category=? AND portal_name=?
               ORDER BY discovered_at DESC LIMIT ?""",
            (country_code, category, portal_name, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def count_jobs_since(since_iso: str) -> int:
    """Count jobs discovered since the given ISO timestamp (used by /api/scan/status)."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE discovered_at > ?", (since_iso,),
        ).fetchone()[0]


# ---------------------------------------------------------------------------
# Users & auth
# ---------------------------------------------------------------------------

def create_login_code(telegram_user_id: int, telegram_chat_id: int,
                      username: str = "", first_name: str = "") -> str:
    code = f"{secrets.randbelow(1000000):06d}"
    expires = (datetime.utcnow() + timedelta(minutes=10)).isoformat()
    with get_conn() as conn:
        # Invalidate previous unused codes for this user
        conn.execute(
            "UPDATE login_codes SET used=1 WHERE telegram_user_id=? AND used=0",
            (telegram_user_id,)
        )
        conn.execute(
            """INSERT INTO login_codes
               (code, telegram_user_id, telegram_chat_id, username, first_name, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (code, telegram_user_id, telegram_chat_id, username, first_name,
             datetime.utcnow().isoformat(), expires)
        )
    return code


def consume_login_code(code: str) -> Optional[Dict[str, Any]]:
    """Try to use a login code. Returns user info if valid, None otherwise."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM login_codes WHERE code=? AND used=0",
            (code,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        # Check expiry
        expires = datetime.fromisoformat(d["expires_at"])
        if datetime.utcnow() > expires:
            return None
        # Mark as used
        conn.execute("UPDATE login_codes SET used=1 WHERE code=?", (code,))
        # Create or update user
        now = datetime.utcnow().isoformat()
        cur = conn.execute(
            """INSERT INTO users (telegram_user_id, telegram_chat_id, username, first_name, created_at, last_login_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(telegram_user_id) DO UPDATE SET
                 telegram_chat_id=excluded.telegram_chat_id,
                 username=excluded.username,
                 first_name=excluded.first_name,
                 last_login_at=excluded.last_login_at""",
            (d["telegram_user_id"], d["telegram_chat_id"], d["username"],
             d["first_name"], now, now)
        )
        user_id = cur.lastrowid
        if not user_id:
            # User already existed — fetch id
            u = conn.execute(
                "SELECT id FROM users WHERE telegram_user_id=?",
                (d["telegram_user_id"],)
            ).fetchone()
            user_id = u["id"] if u else None
        if not user_id:
            return None
        # Create session
        session_token = secrets.token_urlsafe(32)
        session_expires = (datetime.utcnow() + timedelta(days=30)).isoformat()
        conn.execute(
            """INSERT INTO user_sessions (session_token, user_id, created_at, expires_at)
               VALUES (?, ?, ?, ?)""",
            (session_token, user_id, now, session_expires)
        )
        return {
            "user_id": user_id,
            "session_token": session_token,
            "telegram_user_id": d["telegram_user_id"],
            "telegram_chat_id": d["telegram_chat_id"],
            "username": d["username"],
            "first_name": d["first_name"],
        }


# ---------------------------------------------------------------------------
# Registration codes (new unified framework, 2026-07)
# ---------------------------------------------------------------------------
# A registration code is a 6-digit one-time code issued for EITHER email or
# Telegram registration. The flow is:
#   1. User enters email (or Telegram username) → backend creates a code and
#      sends it via email (or Telegram bot).
#   2. User enters the code → backend verifies it (peek_registration_code)
#      and issues a one-time registration_token that proves "this identifier
#      was verified".
#   3. User submits final username + password → backend calls
#      consume_registration_code(registration_token) to atomically mark the
#      code as used and create the user account.
#
# The registration_token IS the same as the 6-digit code — we keep it simple
# and don't issue a second token. consume_registration_code is idempotent:
# calling it twice with the same code returns None the second time.

def create_registration_code(method: str, identifier: str,
                             telegram_user_id: Optional[int] = None,
                             telegram_chat_id: Optional[int] = None,
                             first_name: str = "",
                             expires_minutes: int = 10) -> str:
    """Create a new 6-digit registration code. Invalidates any previous
    unused codes for the same (method, identifier) pair. Returns the code.

    method: 'email' or 'telegram'
    identifier: email address (lowercase) or Telegram username (lowercase, no @)
    """
    if method not in ("email", "telegram"):
        raise ValueError(f"Invalid method: {method}")
    if not identifier:
        raise ValueError("Identifier is required")

    code = f"{secrets.randbelow(1000000):06d}"
    now = datetime.utcnow()
    expires = now + timedelta(minutes=expires_minutes)

    with get_conn() as conn:
        # Invalidate previous unused codes for this method+identifier
        conn.execute(
            """UPDATE registration_codes SET used=1
               WHERE method=? AND identifier=? AND used=0""",
            (method, identifier)
        )
        conn.execute(
            """INSERT INTO registration_codes
               (code, method, identifier, telegram_user_id, telegram_chat_id,
                first_name, created_at, expires_at, used)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (code, method, identifier, telegram_user_id, telegram_chat_id,
             first_name or "", now.isoformat(), expires.isoformat())
        )
    return code


def peek_registration_code(code: str) -> Optional[Dict[str, Any]]:
    """Validate a registration code WITHOUT consuming it. Used for the
    "verify code" step. Returns the code's row dict if valid, None otherwise.

    The code is NOT marked as used — the caller must later call
    consume_registration_code() when the user finishes setting their
    username + password. This way, if the user abandons the flow mid-way,
    they can re-enter the same code to continue.
    """
    if not code:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM registration_codes WHERE code=? AND used=0",
            (code,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        # Check expiry
        try:
            expires = datetime.fromisoformat(d["expires_at"])
            if datetime.utcnow() > expires:
                return None
        except Exception:
            return None
        return d


def consume_registration_code(code: str) -> Optional[Dict[str, Any]]:
    """Atomically consume a registration code. Returns the code's row dict
    if valid (and marks it as used), None otherwise. Safe to call multiple
    times — only the first call succeeds."""
    if not code:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM registration_codes WHERE code=? AND used=0",
            (code,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            expires = datetime.fromisoformat(d["expires_at"])
            if datetime.utcnow() > expires:
                # Mark expired code as used so it can't be retried
                conn.execute(
                    "UPDATE registration_codes SET used=1 WHERE code=?",
                    (code,)
                )
                return None
        except Exception:
            return None
        # Mark as used
        conn.execute(
            "UPDATE registration_codes SET used=1 WHERE code=?",
            (code,)
        )
        return d


def get_user_by_session(session_token: str) -> Optional[Dict[str, Any]]:
    if not session_token:
        return None
    with get_conn() as conn:
        row = conn.execute(
            """SELECT u.* FROM user_sessions s
               JOIN users u ON s.user_id = u.id
               WHERE s.session_token=? AND s.expires_at > ?""",
            (session_token, datetime.utcnow().isoformat())
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Bot metadata (key-value store) — used by the owner-relay feature
# ---------------------------------------------------------------------------

def get_bot_meta(key: str) -> Optional[str]:
    """Read a value from the bot_meta key-value table (None if missing)."""
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM bot_meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None
    except Exception as e:
        logger.error(f"get_bot_meta({key}) failed: {e}")
        return None


def set_bot_meta(key: str, value: str) -> bool:
    """Upsert a value into the bot_meta key-value table."""
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO bot_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, datetime.utcnow().isoformat()),
            )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"set_bot_meta({key}) failed: {e}")
        return False


def get_user_by_telegram_id(telegram_user_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_user_id=?",
            (telegram_user_id,)
        ).fetchone()
        return dict(row) if row else None


def list_users() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def list_broadcast_chat_ids() -> List[int]:
    """Every Telegram chat_id the bot can message — i.e. users who have sent
    /start to the bot at least once (so a chat_id was recorded).

    Used by the store broadcasts: twice-daily catalog + new-product pushes.
    Deduplicated and ordered for deterministic send order."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT telegram_chat_id FROM users
               WHERE telegram_chat_id IS NOT NULL AND telegram_chat_id > 0
               ORDER BY telegram_chat_id"""
        ).fetchall()
        return [int(r["telegram_chat_id"]) for r in rows]


# ---------------------------------------------------------------------------
# Scan log
# ---------------------------------------------------------------------------

def log_scan_start(countries: List[str], categories: List[str],
                   user_id: Optional[int] = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO scan_log
               (started_at, user_id, countries, categories)
               VALUES (?, ?, ?, ?)""",
            (datetime.utcnow().isoformat(), user_id,
             json.dumps(countries), json.dumps(categories))
        )
        return cur.lastrowid


def log_scan_finish(scan_id: int, jobs_found: int, jobs_new: int, error: str = ""):
    with get_conn() as conn:
        conn.execute(
            "UPDATE scan_log SET finished_at=?, jobs_found=?, jobs_new=?, error=? WHERE id=?",
            (datetime.utcnow().isoformat(), jobs_found, jobs_new, error, scan_id),
        )


# ---------------------------------------------------------------------------
# Phase 2: username-based login + saved searches + favorites + applications
# ---------------------------------------------------------------------------

def register_telegram_user(telegram_user_id: int, telegram_chat_id: int,
                           username: str = "", first_name: str = "") -> Dict[str, Any]:
    """Called when user messages the bot. Creates/updates user record immediately
    so they can log in by username later — no code flow needed.

    The Telegram username is saved in BOTH `username` (as a default website
    username — the user can change it later during registration) AND in
    `telegram_username` (which is NEVER overwritten, so we always know their
    real Telegram handle for routing/display).
    """
    now = datetime.utcnow().isoformat()
    # Normalize username: lowercase, strip leading @
    if username:
        username = username.lstrip("@").lower()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO users (telegram_user_id, telegram_chat_id, username, telegram_username, first_name, created_at, last_login_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(telegram_user_id) DO UPDATE SET
                 telegram_chat_id=excluded.telegram_chat_id,
                 username=COALESCE(NULLIF(excluded.username, ''), users.username),
                 telegram_username=COALESCE(NULLIF(excluded.telegram_username, ''), users.telegram_username, excluded.telegram_username),
                 first_name=COALESCE(NULLIF(excluded.first_name, ''), users.first_name)""",
            (telegram_user_id, telegram_chat_id, username or None, username or None, first_name or None, now, now)
        )
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_user_id=?", (telegram_user_id,)
        ).fetchone()
        return dict(row) if row else {}


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    """Look up a user by their username (case-insensitive, no leading @).

    Matches EITHER the website `username` OR the `telegram_username` —
    so a user can log in with their Telegram handle even after changing
    their website username during registration.
    """
    if not username:
        return None
    clean = username.strip().lstrip("@").lower()
    if not clean:
        return None
    with get_conn() as conn:
        # Try website username first
        row = conn.execute(
            "SELECT * FROM users WHERE LOWER(username) = ?", (clean,)
        ).fetchone()
        if row:
            return dict(row)
        # Fall back to telegram_username (so users can log in with either)
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(telegram_username) = ?", (clean,)
            ).fetchone()
            if row:
                return dict(row)
        except sqlite3.OperationalError:
            # telegram_username column might not exist yet on very old DBs
            pass
        return None


def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """Look up a user by email (case-insensitive). Returns the user dict or None."""
    if not email:
        return None
    clean = email.strip().lower()
    if not clean:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = ?", (clean,)
        ).fetchone()
        return dict(row) if row else None


def create_email_user(email: str, password_hash: str, first_name: str = "",
                      auth_provider: str = "email") -> Dict[str, Any]:
    """Create a new user with email + password (no Telegram required).
    Returns the new user dict. Raises ValueError if the email is already
    registered."""
    if get_user_by_email(email):
        raise ValueError("Email already registered")
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO users
               (email, password_hash, auth_provider, first_name, created_at, last_login_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (email.strip().lower(), password_hash, auth_provider,
             first_name or "", now, now),
        )
        user_id = cur.lastrowid
        # Create default user_settings row
        try:
            conn.execute(
                """INSERT INTO user_settings
                   (user_id, notify_telegram, notify_email, email, min_salary,
                    max_commute_km, resume_path, email_digest)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, 0, 0, email.strip().lower(), 0, 0, "", 0),
            )
        except Exception:
            pass  # idempotent
    # Return the new user
    return get_user_by_email(email)


def create_user_with_credentials(
    username: str,
    password_hash: str,
    email: Optional[str] = None,
    first_name: str = "",
    auth_provider: str = "email",
    telegram_user_id: Optional[int] = None,
    telegram_chat_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a new user with a chosen username + password (the new unified
    registration framework). Used by BOTH the email-registration flow and the
    Telegram-registration flow.

    - For email registration: pass email + username + password_hash.
    - For Telegram registration: pass username + password_hash +
      telegram_user_id + telegram_chat_id (+ optional email).

    Returns the new user dict. Raises ValueError on conflict (duplicate
    username or email).
    """
    clean_username = (username or "").strip().lstrip("@")
    if not clean_username:
        raise ValueError("Username is required")
    if len(clean_username) < 3:
        raise ValueError("Username must be at least 3 characters")
    if len(clean_username) > 32:
        raise ValueError("Username must be at most 32 characters")
    if not all(c.isalnum() or c in "_." for c in clean_username):
        raise ValueError("Username can only contain letters, numbers, underscores, and dots")
    clean_username_lower = clean_username.lower()

    # For Telegram registration, the /start command already created a user row
    # (via register_telegram_user) with the user's telegram_user_id, chat_id,
    # Telegram username, and first_name — but NO password_hash. We need to
    # detect that pre-existing row so we can UPDATE it instead of INSERTing a
    # duplicate (which would fail with "username already taken" if the user
    # kept their Telegram username, or a UNIQUE(telegram_user_id) constraint
    # violation if they picked a different username).
    existing_tg_user = None
    if auth_provider == "telegram" and telegram_user_id:
        existing_tg_user = get_user_by_telegram_id(telegram_user_id)

    # Check for duplicate username (case-insensitive) — but allow it if the
    # duplicate is the same Telegram user we're about to UPDATE.
    existing_by_username = get_user_by_username(clean_username_lower)
    if existing_by_username:
        if (existing_tg_user
                and existing_by_username.get("id") == existing_tg_user.get("id")):
            # Same user — we'll UPDATE below, so this is fine.
            pass
        else:
            raise ValueError("That username is already taken. Please choose another.")

    # Check for duplicate email if provided
    clean_email = ""
    if email:
        clean_email = email.strip().lower()
        existing_by_email = get_user_by_email(clean_email)
        if existing_by_email:
            if (existing_tg_user
                    and existing_by_email.get("id") == existing_tg_user.get("id")):
                # Same user — we'll UPDATE below.
                pass
            else:
                raise ValueError("An account with this email already exists.")

    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        if existing_tg_user:
            # UPDATE the pre-existing row (created by /start) with the chosen
            # credentials. Preserve first_name if the caller didn't supply one.
            # IMPORTANT: telegram_username is NOT updated here — it was set by
            # register_telegram_user() when the user messaged /start, and it
            # must remain their real Telegram handle even if they pick a
            # different website username. We only preserve it if it's somehow
            # NULL (defensive COALESCE).
            conn.execute(
                """UPDATE users SET
                     username = ?,
                     email = COALESCE(?, email),
                     password_hash = ?,
                     auth_provider = ?,
                     first_name = COALESCE(NULLIF(?, ''), first_name),
                     telegram_chat_id = COALESCE(?, telegram_chat_id),
                     telegram_username = COALESCE(telegram_username, ?),
                     last_login_at = ?
                   WHERE id = ?""",
                (clean_username_lower,
                 clean_email or None,
                 password_hash,
                 auth_provider,
                 first_name or "",
                 telegram_chat_id,
                 existing_tg_user.get("telegram_username") or clean_username_lower,
                 now,
                 existing_tg_user["id"]),
            )
            user_id = existing_tg_user["id"]
        else:
            # For Telegram-registered users with no pre-existing row (rare),
            # save the chosen username as BOTH the website username and the
            # telegram_username (best-effort — they can update later).
            cur = conn.execute(
                """INSERT INTO users
                   (username, email, password_hash, auth_provider, first_name,
                    telegram_user_id, telegram_chat_id, telegram_username,
                    created_at, last_login_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (clean_username_lower, clean_email or None, password_hash,
                 auth_provider, first_name or "",
                 telegram_user_id, telegram_chat_id,
                 clean_username_lower if auth_provider == "telegram" else None,
                 now, now),
            )
            user_id = cur.lastrowid
        # Create default user_settings row
        try:
            conn.execute(
                """INSERT INTO user_settings
                   (user_id, notify_telegram, notify_email, email, min_salary,
                    max_commute_km, resume_path, email_digest)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id,
                 1 if telegram_user_id else 0,
                 1 if clean_email else 0,
                 clean_email or "",
                 0, 0, "", 0),
            )
        except Exception:
            pass  # idempotent
    # Fetch the new user
    return get_user_by_username(clean_username_lower)


def hash_password(password: str) -> str:
    """Hash a password using bcrypt. Returns a UTF-8 string safe for DB storage."""
    import bcrypt
    if not password:
        raise ValueError("Password cannot be empty")
    if len(password) > 72:
        # bcrypt truncates at 72 bytes; hash the SHA-256 of longer passwords
        import hashlib
        password = hashlib.sha256(password.encode("utf-8")).hexdigest()
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against a bcrypt hash. Returns True on match."""
    if not password or not password_hash:
        return False
    try:
        import bcrypt
        if len(password) > 72:
            import hashlib
            password = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return bcrypt.checkpw(password.encode("utf-8"),
                              password_hash.encode("utf-8"))
    except Exception:
        return False


def create_session_for_user(user_id: int) -> str:
    """Create a fresh session for an existing user. Returns the session token."""
    now = datetime.utcnow().isoformat()
    expires = (datetime.utcnow() + timedelta(days=30)).isoformat()
    token = secrets.token_urlsafe(32)
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET last_login_at=? WHERE id=?", (now, user_id)
        )
        conn.execute(
            """INSERT INTO user_sessions (session_token, user_id, created_at, expires_at)
               VALUES (?, ?, ?, ?)""",
            (token, user_id, now, expires)
        )
    return token


# Saved searches ----------------------------------------------------------

def create_saved_search(user_id: int, name: str, countries: List[str],
                        categories: List[str], keywords: str = "") -> Dict[str, Any]:
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO saved_searches (user_id, name, countries, categories, keywords, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, name, json.dumps(countries), json.dumps(categories),
             keywords or "", now)
        )
        sid = cur.lastrowid
        return {"id": sid, "user_id": user_id, "name": name,
                "countries": countries, "categories": categories,
                "keywords": keywords, "created_at": now, "last_run_at": None}


def list_saved_searches(user_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM saved_searches WHERE user_id=? ORDER BY created_at DESC",
            (user_id,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["countries"] = json.loads(d.get("countries") or "[]")
            d["categories"] = json.loads(d.get("categories") or "[]")
            out.append(d)
        return out


def delete_saved_search(user_id: int, search_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM saved_searches WHERE id=? AND user_id=?",
            (search_id, user_id)
        )
        return cur.rowcount > 0


def touch_saved_search(search_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE saved_searches SET last_run_at=? WHERE id=?",
            (datetime.utcnow().isoformat(), search_id)
        )


# Favorites ---------------------------------------------------------------

def add_favorite(user_id: int, job_id: int):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO favorites (user_id, job_id, created_at) VALUES (?, ?, ?)",
            (user_id, job_id, datetime.utcnow().isoformat())
        )


def remove_favorite(user_id: int, job_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM favorites WHERE user_id=? AND job_id=?",
            (user_id, job_id)
        )


def list_favorites(user_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT j.*, f.created_at AS favorited_at
               FROM favorites f
               JOIN jobs j ON f.job_id = j.id
               WHERE f.user_id=?
               ORDER BY f.created_at DESC""",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def is_favorite(user_id: int, job_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM favorites WHERE user_id=? AND job_id=?",
            (user_id, job_id)
        ).fetchone()
        return bool(row)


# Applications ------------------------------------------------------------

VALID_APP_STATUSES = {"applied", "interview", "offer", "rejected"}


def upsert_application(user_id: int, job_id: int, status: str, notes: str = ""):
    if status not in VALID_APP_STATUSES:
        raise ValueError(f"Invalid status: {status}")
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO applications (user_id, job_id, status, applied_at, notes)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id, job_id) DO UPDATE SET
                 status=excluded.status,
                 notes=COALESCE(NULLIF(excluded.notes, ''), applications.notes)""",
            (user_id, job_id, status, now, notes)
        )


def remove_application(user_id: int, job_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM applications WHERE user_id=? AND job_id=?",
            (user_id, job_id)
        )


def list_applications(user_id: int) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT j.*, a.status AS app_status, a.applied_at, a.notes AS app_notes
               FROM applications a
               JOIN jobs j ON a.job_id = j.id
               WHERE a.user_id=?
               ORDER BY a.applied_at DESC""",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


# User settings -----------------------------------------------------------

def get_user_settings(user_id: int) -> Dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM user_settings WHERE user_id=?", (user_id,)
        ).fetchone()
        if not row:
            return {
                "user_id": user_id,
                "notify_telegram": True,
                "notify_email": False,
                "email": "",
                "min_salary": "",
                "max_commute_km": None,
                "resume_path": "",
                "email_digest": False,
            }
        d = dict(row)
        d["notify_telegram"] = bool(d.get("notify_telegram"))
        d["notify_email"] = bool(d.get("notify_email"))
        d["email_digest"] = bool(d.get("email_digest"))
        d.setdefault("resume_path", "")
        return d


def update_user_settings(user_id: int, **kwargs):
    allowed = {"notify_telegram", "notify_email", "email", "min_salary",
               "max_commute_km", "resume_path", "email_digest"}
    # Filter & normalize
    cleaned = {}
    for k, v in kwargs.items():
        if k not in allowed:
            continue
        if k in ("notify_telegram", "notify_email", "email_digest"):
            v = 1 if v else 0
        if k == "max_commute_km" and v == "":
            v = None
        cleaned[k] = v
    if not cleaned:
        return
    with get_conn() as conn:
        # First, ensure the row exists with defaults (incl. Phase 3 cols)
        conn.execute(
            """INSERT OR IGNORE INTO user_settings
               (user_id, notify_telegram, notify_email, email, min_salary, max_commute_km, resume_path, email_digest)
               VALUES (?, 1, 0, '', '', NULL, NULL, 0)""",
            (user_id,)
        )
        # Then update only the fields provided
        assignments = ", ".join(f"{k}=?" for k in cleaned)
        values = list(cleaned.values()) + [user_id]
        conn.execute(
            f"UPDATE user_settings SET {assignments} WHERE user_id=?",
            values
        )


# User profile helpers ----------------------------------------------------

def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None


# Allowed profile fields for update (whitelist — never allow password_hash,
# auth_provider, telegram_user_id, etc. to be set via the profile form).
_PROFILE_FIELDS = {
    "first_name", "bio", "job_title", "location", "phone",
    "skills", "experience_years", "website", "linkedin",
}


def update_user_profile(user_id: int, **kwargs) -> bool:
    """Update editable profile fields for a user. Only whitelisted fields are
    accepted; everything else is silently ignored. Returns True on success.

    Fields: first_name, bio, job_title, location, phone, skills,
            experience_years, website, linkedin
    """
    cleaned = {}
    for k, v in kwargs.items():
        if k not in _PROFILE_FIELDS:
            continue
        if k == "experience_years":
            try:
                v = int(v) if v not in (None, "", "null") else None
            except (ValueError, TypeError):
                continue
        else:
            # Strip whitespace from string fields, allow empty strings
            v = (v or "").strip() if isinstance(v, str) else v
        cleaned[k] = v
    if not cleaned:
        return False
    with get_conn() as conn:
        assignments = ", ".join(f"{k}=?" for k in cleaned)
        values = list(cleaned.values()) + [user_id]
        cur = conn.execute(
            f"UPDATE users SET {assignments} WHERE id=?",
            values
        )
        return cur.rowcount > 0


def set_profile_photo_path(user_id: int, path: str):
    """Set the profile photo path for a user."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET profile_photo_path=? WHERE id=?",
            (path, user_id)
        )


# ---------------------------------------------------------------------------
# Phase 3: Activity log, email log, statistics, scheduled searches
# ---------------------------------------------------------------------------

def log_activity(user_id: int, action: str, entity_type: str = "",
                 entity_id: Optional[int] = None, details: Optional[Dict[str, Any]] = None):
    """Record a user action. Non-fatal: errors are swallowed."""
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO activity_log (user_id, action, entity_type, entity_id, details, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, action, entity_type, entity_id or None,
                 json.dumps(details) if details else None,
                 datetime.utcnow().isoformat())
            )
    except Exception:
        pass


def list_activity(user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM activity_log WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit)
        ).fetchall()
        return [dict(r) for r in rows]


def log_email(user_id: Optional[int], to_email: str, subject: str,
              body_preview: str, status: str, error: str = ""):
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO email_log (user_id, to_email, subject, body_preview, status, error, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, to_email, subject, body_preview[:300], status, error,
                 datetime.utcnow().isoformat())
            )
    except Exception:
        pass


def list_email_log(user_id: int, limit: int = 30) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM email_log WHERE user_id=? ORDER BY sent_at DESC LIMIT ?",
            (user_id, limit)
        ).fetchall()
        return [dict(r) for r in rows]


# Statistics --------------------------------------------------------------

def user_stats(user_id: int) -> Dict[str, Any]:
    """Per-user dashboard stats."""
    with get_conn() as conn:
        favorites = conn.execute(
            "SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,)
        ).fetchone()[0]
        applications = conn.execute(
            "SELECT COUNT(*) FROM applications WHERE user_id=?", (user_id,)
        ).fetchone()[0]
        saved_searches = conn.execute(
            "SELECT COUNT(*) FROM saved_searches WHERE user_id=?", (user_id,)
        ).fetchone()[0]
        # Application breakdown by status
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM applications WHERE user_id=? GROUP BY status",
            (user_id,)
        ).fetchall()
        by_status = {r["status"]: r["n"] for r in status_rows}
        # Last login
        u = conn.execute("SELECT last_login_at, created_at FROM users WHERE id=?", (user_id,)).fetchone()
        return {
            "favorites": favorites,
            "applications": applications,
            "saved_searches": saved_searches,
            "applications_by_status": {
                "applied": by_status.get("applied", 0),
                "interview": by_status.get("interview", 0),
                "offer": by_status.get("offer", 0),
                "rejected": by_status.get("rejected", 0),
            },
            "last_login_at": dict(u).get("last_login_at") if u else None,
            "member_since": dict(u).get("created_at") if u else None,
        }


def global_stats() -> Dict[str, Any]:
    """Admin stats across all users."""
    with get_conn() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        eligible_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE rejects_foreigners=0 AND ad_summary_en != '' AND ad_summary_en != '(analysis failed)'"
        ).fetchone()[0]
        total_favorites = conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
        total_applications = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
        total_saved_searches = conn.execute("SELECT COUNT(*) FROM saved_searches").fetchone()[0]
        # Jobs by country (top 10)
        by_country = conn.execute(
            "SELECT country_code, country_name, COUNT(*) AS n FROM jobs GROUP BY country_code ORDER BY n DESC LIMIT 10"
        ).fetchall()
        by_category = conn.execute(
            "SELECT category, COUNT(*) AS n FROM jobs GROUP BY category ORDER BY n DESC"
        ).fetchall()
        # Recent scans
        recent_scans = conn.execute(
            "SELECT * FROM scan_log ORDER BY started_at DESC LIMIT 10"
        ).fetchall()
        return {
            "total_users": total_users,
            "total_jobs": total_jobs,
            "eligible_jobs": eligible_jobs,
            "total_favorites": total_favorites,
            "total_applications": total_applications,
            "total_saved_searches": total_saved_searches,
            "jobs_by_country": [dict(r) for r in by_country],
            "jobs_by_category": [dict(r) for r in by_category],
            "recent_scans": [dict(r) for r in recent_scans],
        }


# Saved search scheduling -------------------------------------------------

VALID_SCHEDULE_FREQUENCIES = {"off", "daily", "weekly"}


def set_saved_search_schedule(user_id: int, search_id: int, frequency: str) -> bool:
    if frequency not in VALID_SCHEDULE_FREQUENCIES:
        raise ValueError(f"Invalid frequency: {frequency}")
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE saved_searches SET schedule_frequency=? WHERE id=? AND user_id=?",
            (frequency, search_id, user_id)
        )
        return cur.rowcount > 0


def list_scheduled_searches(frequency: str) -> List[Dict[str, Any]]:
    """Get all saved searches with a given schedule frequency, across all users."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT s.*, u.telegram_chat_id, u.username, u.id AS user_id
               FROM saved_searches s
               JOIN users u ON s.user_id = u.id
               WHERE s.schedule_frequency=?""",
            (frequency,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["countries"] = json.loads(d.get("countries") or "[]")
            d["categories"] = json.loads(d.get("categories") or "[]")
            out.append(d)
        return out


def touch_saved_search_notified(search_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE saved_searches SET last_notified_at=? WHERE id=?",
            (datetime.utcnow().isoformat(), search_id)
        )


def log_digest(user_id: int, saved_search_id: Optional[int], new_jobs_count: int, channel: str):
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO job_alert_digest (user_id, saved_search_id, new_jobs_count, sent_at, channel)
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, saved_search_id, new_jobs_count,
                 datetime.utcnow().isoformat(), channel)
            )
    except Exception:
        pass


# Resume path helper ------------------------------------------------------

def set_resume_path(user_id: int, path: str):
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        # Ensure row exists
        conn.execute(
            """INSERT OR IGNORE INTO user_settings
               (user_id, notify_telegram, notify_email, email, min_salary, max_commute_km, resume_path, email_digest)
               VALUES (?, 1, 0, '', '', NULL, ?, 0)""",
            (user_id, path)
        )
        conn.execute(
            "UPDATE user_settings SET resume_path=? WHERE user_id=?",
            (path, user_id)
        )


# ---------------------------------------------------------------------------
# Freelancing mode (2026-11) — field of interest + CV helpers
# ---------------------------------------------------------------------------

def set_user_field(user_id: int, field_key: str) -> bool:
    """Store the user's chosen freelance field of interest."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET field_of_interest=? WHERE id=?",
            (field_key, user_id),
        )
        return cur.rowcount > 0


def set_user_cv(user_id: int, cv_path: str, cv_text: str, cv_skills: List[str]) -> bool:
    """Store the user's CV file path, extracted text and detected skills."""
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE users
                 SET cv_path=?, cv_text=?, cv_skills=?, cv_updated_at=?
               WHERE id=?""",
            (cv_path, cv_text[:60000], json.dumps(cv_skills, ensure_ascii=False),
             datetime.utcnow().isoformat(), user_id),
        )
        return cur.rowcount > 0


def get_user_cv(user_id: int) -> Dict[str, Any]:
    """Return the user's CV info: {path, text, skills[], updated_at}."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT cv_path, cv_text, cv_skills, cv_updated_at FROM users WHERE id=?",
            (user_id,),
        ).fetchone()
        if not row:
            return {"path": "", "text": "", "skills": [], "updated_at": ""}
        skills = []
        try:
            skills = json.loads(row["cv_skills"] or "[]")
        except Exception:
            skills = []
        return {
            "path": row["cv_path"] or "",
            "text": row["cv_text"] or "",
            "skills": skills,
            "updated_at": row["cv_updated_at"] or "",
        }


def list_users_by_field(field_key: str) -> List[Dict[str, Any]]:
    """All registered users with a telegram chat who picked the given field."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM users
                WHERE field_of_interest=? AND telegram_chat_id IS NOT NULL""",
            (field_key,),
        ).fetchall()
        return [dict(r) for r in rows]


# Scan log list helper ----------------------------------------------------

def list_scan_log(limit: int = 20) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scan_log ORDER BY started_at DESC LIMIT ?",
            (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Admin portal accounts (2026-11) — site owners with username/password login
# ---------------------------------------------------------------------------

# The two owner accounts requested by the site owner. Seeded (idempotently)
# on every init_db() so they always exist. Passwords are stored bcrypt-hashed.
SEED_ADMINS = [
    {"username": "Hassan.Mamdouh", "password": "123456", "display_name": "Hassan Mamdouh"},
    {"username": "Mustafa.Elyan", "password": "123456", "display_name": "Mustafa Elyan"},
]

# --- credential normalization -------------------------------------------
# Typing credentials on Arabic/RTL keyboards or pasting from RTL text often
# injects characters that are INVISIBLE on screen but break the bcrypt hash
# comparison: RTL/LTR marks (U+200E/U+200F), zero-width chars, non-breaking
# spaces, and Arabic-Indic digits (\u0660-\u0669 / \u06F0-\u06F9) instead of
# ASCII digits. Normalize before hashing/verifying so "\u0661\u0662\u0663\u0664\u0665\u0666"
# and "123456 " both match "123456".

_INVISIBLE_CREDS_CHARS = "\u200b\u200c\u200d\u200e\u200f"      # zero-width + bidi marks
_INVISIBLE_CREDS_CHARS += "\u202a\u202b\u202c\u202d\u202e"      # bidi embedding overrides
_INVISIBLE_CREDS_CHARS += "\u2060\u2061\u2062\u2063\u2064"      # invisible operators
_INVISIBLE_CREDS_CHARS += "\u2066\u2067\u2068\u2069"            # bidi isolates
_INVISIBLE_CREDS_CHARS += "\u00a0\u2007\u202f\ufeff"            # NBSP variants + BOM
_ARABIC_DIGIT_MAP = str.maketrans("\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"
                                  "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9",
                                  "0123456789" * 2)


def normalize_credential(value: str) -> str:
    """Clean a username/password typed or pasted on RTL keyboards:
    strip invisible bidi/zero-width/NBSP characters, map Arabic-Indic
    digits to ASCII, collapse inner whitespace and trim both ends."""
    if not value:
        return ""
    v = value.translate(_ARABIC_DIGIT_MAP)
    for ch in _INVISIBLE_CREDS_CHARS:
        v = v.replace(ch, "")
    # collapse any remaining whitespace runs (e.g. autocorrect-inserted
    # spaces) that are NOT part of the credential itself: strip edges,
    # and remove spaces entirely for passwords (bcrypt passwords for these
    # accounts contain none; users typing on phones often get auto-spaces).
    return v.strip()



def seed_admin_accounts():
    """Insert the owner accounts if they don't exist yet. Idempotent."""
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        for a in SEED_ADMINS:
            row = conn.execute(
                "SELECT id FROM admin_users WHERE LOWER(username)=LOWER(?)",
                (a["username"],),
            ).fetchone()
            if row:
                continue
            conn.execute(
                """INSERT INTO admin_users (username, password_hash, display_name, created_at)
                   VALUES (?, ?, ?, ?)""",
                (a["username"], hash_password(a["password"]), a["display_name"], now),
            )
            logger.info(f"Seeded admin account: {a['username']}")


def verify_admin_login(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Check username+password against admin_users. Updates last_login_at on
    success and returns the admin row; returns None on failure."""
    username = normalize_credential(username or "")
    password = normalize_credential(password or "")
    if not username or not password:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM admin_users WHERE LOWER(username)=LOWER(?)",
            (username,),
        ).fetchone()
        if not row:
            logger.info("admin login failed for %r: unknown username", username)
            return None
        admin = dict(row)
    if not verify_password(password, admin.get("password_hash") or ""):
        logger.info("admin login failed for %r: password mismatch (len=%d)",
                    username, len(password))
        return None
    with get_conn() as conn:
        conn.execute(
            "UPDATE admin_users SET last_login_at=? WHERE id=?",
            (datetime.utcnow().isoformat(), admin["id"]),
        )
    return admin


def create_admin_session(admin_id: int, hours: int = 12) -> str:
    now = datetime.utcnow().isoformat()
    expires = (datetime.utcnow() + timedelta(hours=hours)).isoformat()
    token = secrets.token_urlsafe(32)
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO admin_sessions (token, admin_id, created_at, expires_at)
               VALUES (?, ?, ?, ?)""",
            (token, admin_id, now, expires),
        )
    return token


def get_admin_by_session(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    with get_conn() as conn:
        row = conn.execute(
            """SELECT a.* FROM admin_sessions s
               JOIN admin_users a ON a.id = s.admin_id
               WHERE s.token=? AND s.expires_at > ?""",
            (token, datetime.utcnow().isoformat()),
        ).fetchone()
        return dict(row) if row else None


def delete_admin_session(token: str):
    if not token:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM admin_sessions WHERE token=?", (token,))


def cleanup_expired_sessions():
    """Housekeeping: drop expired admin + user sessions. Cheap, run occasionally."""
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (now,))


# ---------------------------------------------------------------------------
# Store — products (managed by admins) + orders (placed via Telegram bot)
# ---------------------------------------------------------------------------

def create_product(name: str, description: str = "", price: float = 0.0,
                   currency: str = "USD", photo_path: str = "",
                   is_active: bool = True) -> Dict[str, Any]:
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO products (name, description, price, currency, photo_path,
                                     is_active, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name.strip(), description, float(price), currency,
             photo_path, 1 if is_active else 0, now, now),
        )
        pid = cur.lastrowid
    return get_product(pid)


def update_product(product_id: int, **fields) -> Optional[Dict[str, Any]]:
    """Update the given columns of a product (only provided keys)."""
    allowed = {"name", "description", "price", "currency", "photo_path", "is_active"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_product(product_id)
    updates["updated_at"] = datetime.utcnow().isoformat()
    set_clause = ", ".join(f"{k}=?" for k in updates)
    values = list(updates.values()) + [product_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE products SET {set_clause} WHERE id=?", values)
    return get_product(product_id)


def delete_product(product_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM products WHERE id=?", (product_id,))
        # keep orders rows (they snapshot product_name) but drop the link
        conn.execute("UPDATE store_orders SET product_id=-1 WHERE product_id=?", (product_id,))
        return cur.rowcount > 0


def get_product(product_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        return dict(row) if row else None


def list_products(active_only: bool = False) -> List[Dict[str, Any]]:
    q = "SELECT * FROM products"
    if active_only:
        q += " WHERE is_active=1"
    q += " ORDER BY created_at DESC"
    with get_conn() as conn:
        rows = conn.execute(q).fetchall()
        return [dict(r) for r in rows]


def create_order(product_id: int, product_name: str,
                 telegram_user_id: int = None, telegram_username: str = "",
                 first_name: str = "", chat_id: int = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO store_orders (product_id, product_name, telegram_user_id,
                                         telegram_username, first_name, chat_id, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'new', ?)""",
            (product_id, product_name, telegram_user_id, telegram_username,
             first_name, chat_id, datetime.utcnow().isoformat()),
        )
        return cur.lastrowid


def list_orders(limit: int = 100) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM store_orders ORDER BY created_at DESC LIMIT ?",
            (min(limit, 500),),
        ).fetchall()
        return [dict(r) for r in rows]


def update_order_status(order_id: int, status: str) -> bool:
    if status not in ("new", "contacted", "done", "cancelled"):
        return False
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE store_orders SET status=? WHERE id=?", (status, order_id)
        )
        return cur.rowcount > 0


def store_stats() -> Dict[str, int]:
    with get_conn() as conn:
        products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        active = conn.execute(
            "SELECT COUNT(*) FROM products WHERE is_active=1").fetchone()[0]
        orders = conn.execute("SELECT COUNT(*) FROM store_orders").fetchone()[0]
        new_orders = conn.execute(
            "SELECT COUNT(*) FROM store_orders WHERE status='new'").fetchone()[0]
        return {"total_products": products, "active_products": active,
                "total_orders": orders, "new_orders": new_orders}


# ---------------------------------------------------------------------------
# Visit analytics (2026-11)
# ---------------------------------------------------------------------------

def record_visit(visitor_id: str, user_id: Optional[int], ip: str,
                 country_code: str, country_name: str, city: str,
                 path: str, referrer: str, user_agent: str):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO visits (visitor_id, user_id, ip, country_code, country_name,
                                   city, path, referrer, user_agent, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (visitor_id, user_id, ip, country_code, country_name, city,
             path[:512], (referrer or "")[:512], (user_agent or "")[:256],
             datetime.utcnow().isoformat()),
        )


def visit_totals() -> Dict[str, Any]:
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    month_ago = (now - timedelta(days=30)).isoformat()
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM visits").fetchone()[0]
        uniq = conn.execute(
            "SELECT COUNT(DISTINCT visitor_id) FROM visits").fetchone()[0]
        today = conn.execute(
            "SELECT COUNT(*) FROM visits WHERE created_at >= ?",
            (today_start,)).fetchone()[0]
        week = conn.execute(
            "SELECT COUNT(*) FROM visits WHERE created_at >= ?",
            (week_ago,)).fetchone()[0]
        month = conn.execute(
            "SELECT COUNT(*) FROM visits WHERE created_at >= ?",
            (month_ago,)).fetchone()[0]
        users_total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        users_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?",
            (today_start,)).fetchone()[0]
        return {
            "total_visits": total,
            "unique_visitors": uniq,
            "visits_today": today,
            "visits_week": week,
            "visits_month": month,
            "registered_users": users_total,
            "new_users_today": users_today,
        }


def visits_by_day(days: int = 14) -> List[Dict[str, Any]]:
    """Page views per day for the last N days (fill-in-zero days included)."""
    since = (datetime.utcnow() - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT SUBSTR(created_at, 1, 10) AS day, COUNT(*) AS n
               FROM visits WHERE created_at >= ?
               GROUP BY day ORDER BY day""",
            (since.isoformat(),),
        ).fetchall()
    counts = {r["day"]: r["n"] for r in rows}
    out = []
    for i in range(days):
        d = (since + timedelta(days=i)).date().isoformat()
        out.append({"day": d, "n": counts.get(d, 0)})
    return out


def visits_by_country(limit: int = 10) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT COALESCE(NULLIF(country_code,''), '--') AS country_code,
                      COALESCE(NULLIF(country_name,''), 'Unknown') AS country_name,
                      COUNT(*) AS n, COUNT(DISTINCT visitor_id) AS visitors
               FROM visits GROUP BY country_code ORDER BY n DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def top_pages(limit: int = 8) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT path, COUNT(*) AS n FROM visits
               GROUP BY path ORDER BY n DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def online_visitors(minutes: int = 5) -> List[Dict[str, Any]]:
    """Visitors seen in the last N minutes. Returns one row per visitor:
    the logged-in user (if any) + country + the page they're on + last seen."""
    since = (datetime.utcnow() - timedelta(minutes=minutes)).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT v.visitor_id, v.user_id, v.path, v.country_code, v.country_name,
                      v.created_at, u.username, u.first_name, u.email
               FROM visits v
               LEFT JOIN users u ON u.id = v.user_id
               WHERE v.created_at >= ?
               ORDER BY v.created_at DESC""",
            (since,),
        ).fetchall()
    seen = set()
    out = []
    for r in rows:
        key = r["visitor_id"] or f"anon-{r['created_at']}"
        if key in seen:
            continue
        seen.add(key)
        d = dict(r)
        seconds = max(0, int((datetime.utcnow() - datetime.fromisoformat(
            r["created_at"])).total_seconds()))
        if seconds < 60:
            d["last_seen_ago"] = f"{seconds}s ago"
        elif seconds < 3600:
            d["last_seen_ago"] = f"{seconds // 60}m ago"
        else:
            d["last_seen_ago"] = f"{seconds // 3600}h ago"
        out.append(d)
    return out


def recent_visits(limit: int = 60) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT v.*, u.username, u.first_name
               FROM visits v LEFT JOIN users u ON u.id = v.user_id
               ORDER BY v.created_at DESC LIMIT ?""",
            (min(limit, 300),),
        ).fetchall()
        return [dict(r) for r in rows]
