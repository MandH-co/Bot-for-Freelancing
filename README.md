# Freelancer_Bot 🚀

Freelance-opportunities bot for **Egypt-based users** with low-price subscription AI tools.
Scans multiple freelance platforms, matches gigs to each user's **field of interest + CV**,
and delivers everything on **Telegram** — with a human-takeover support relay built in.

> Rebranded from the old "Elyano Job Finder" / "European Job Bot". Same engine, new identity.

## What it does

1. User taps **"Start on Telegram — Register in one tap"** on the dashboard
   (opens `t.me/Freelance159_bot`) — no forms, no password needed to start the service.
2. The bot welcomes them:
   *"Hi we provide You with freelance opportunities as well as low price subscribtion ai tools...:))"*
3. User picks their **freelance field** (design, web dev, writing, translation, marketing, …)
   and sends their **CV** (PDF/DOCX).
4. The CV is parsed and analyzed — skills are extracted, the field is auto-detected if missing.
5. The scanner checks **Freelancer.com, مستقل Mostaql, RemoteOK, Remotive,
   WeWorkRemotely** + web search and pushes matching gigs to the user's Telegram
   chat in real time (with budget, skills and direct link).
6. Scheduled scans run twice a day (Africa/Cairo) plus on-demand via `/jobs`.

## Owner relay (human takeover)

User messages sent to the bot are **forwarded to the owner accounts** (you + your friend).
Reply to any forwarded message and the bot delivers your reply back to the user —
you can interfere and chat *as* the bot.

- Register owners: send `/iamowner` to the bot (up to 3 owners, stored in DB), or set
  `TELEGRAM_OWNER_IDS` (comma-separated Telegram user IDs) in the environment.
- `/myid` shows a user's Telegram ID (needed for `/addowner <id>`).
- `/reply <user_id> <text>` answers a user without a forwarded message.

## Admin portal (`/admin`)

- Two admin accounts are seeded automatically: **Hassan.Mamdouh** and
  **Mustafa.Elyan** (password set at seed time — change via the portal).
- **Live analytics**: currently-active users (10-minute activity window),
  total website visits, and a per-region visit breakdown chart
  (which places visit the site the most).
- **Digital products store management**: add products with a photo, price,
  description and currency; edit/retire them; see buyer orders with a status
  workflow (new / contacted / done / cancelled).

## Store for users (`/store`)

- Every logged-in user sees a **store square parallel to the "Choose your
  field" picker (to its right)** on the Scan tab, previewing up to 6 products
  with a link to open the full store page.
- The store page lists all active products (photo, price, description);
  **Order** deep-links into the bot (`?start=order_<id>`), which records the
  order and notifies the owners.

## Bot broadcasts

- **Twice daily** (11:00 & 19:00 Africa/Cairo by default, `STORE_BROADCAST_HOURS`)
  the bot messages every registered user with the current store items.
- **Whenever a new product is added** via the admin portal, the bot pushes it
  to all registered users immediately.

## Dashboard

- **Light (white) theme by default**, dark mode via the floating 🌙 toggle (bottom-left) —
  the choice persists in `localStorage`.
- Scan tab: pick fields, scan now, live results table.
- Profile tab: photo, skills, CV upload, field selection.
- Favorites, applications, saved searches, stats, activity, settings, admin tabs.

## Setup

### 1. Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium   # only needed for the screenshot scraper
```

### 2. Environment variables (`.env` or Railway)

| Variable | Required | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | The new bot's token (`Freelance159_bot`) |
| `TELEGRAM_BOT_USERNAME` | recommended | Must be `Freelance159_bot`; the legacy `EuropaElyano_bot` value is ignored automatically |
| `WEBAPP_PUBLIC_URL` | recommended | e.g. `https://your-app.up.railway.app` |
| `TELEGRAM_OWNER_IDS` | optional | Comma-separated owner Telegram IDs (or use `/iamowner`) |
| `GEMINI_API_KEY` | optional | Enables richer CV analysis |
| `DATABASE_PATH` | optional | Defaults to `jobradar.db` |

### 3. Run

```bash
python run.py          # binds 0.0.0.0:8000 (Railway PORT honored)
```

## Bot commands

| Command | Who | What |
|---|---|---|
| `/start` | everyone | Welcome + register + field/CV onboarding |
| `/jobs` | everyone | On-demand freelance scan |
| `/field` | everyone | Re-pick field of interest |
| `/cv` | everyone | Upload/replace CV (PDF/DOCX/TXT) |
| `/skip` | everyone | Skip CV upload |
| `/profile` | everyone | Show setup status |
| `/myid` | everyone | Show your Telegram account ID |
| `/iamowner` | everyone (first 3) | Register as a bot owner |
| `/addowner <id>` | owners | Add another owner |
| `/owners` | owners | List owners |
| `/reply <id> <text>` | owners | Answer a user directly |
| `/help` | everyone | Command list |

## Notes

- Only Egypt-based users are targeted; gigs are filtered per user's field + CV skills.
- Messages always go to the user's **real Telegram @handle / chat**, never the website username.
- Only reads public pages; polite scan cadence (2/day + on-demand).
