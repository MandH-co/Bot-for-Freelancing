"""
Visit tracking (2026-11) — page-view analytics for the admin portal.

Design notes:
  * A single daemon thread consumes visit events from a queue, so HTTP
    requests are never blocked by DB writes or geo lookups.
  * Geo resolution is best-effort, per-IP cached:
      1. Cloudflare's CF-IPCountry header (instant, no network) when present.
      2. ip-api.com free endpoint (http, 45 req/min — fine because results
         are cached per IP forever).
      3. Private/loopback addresses are labelled "Local network".
  * Failure anywhere degrades to unknown country — analytics still work.
"""

import ipaddress
import logging
import queue
import threading
from typing import Optional, Tuple

import requests

from .database import record_visit

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Geo lookup (per-IP cache, thread-safe via GIL-protected dict ops)
# ---------------------------------------------------------------------------

_GEO_CACHE: dict = {}


def _is_private_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified
    except ValueError:
        return True  # unparseable → treat as local


def _lookup_ip_api(ip: str) -> Tuple[str, str, str]:
    """Return (country_code, country_name, city) via the free ip-api service."""
    try:
        r = requests.get(
            f"http://ip-api.com/json/{ip}",
            params={"fields": "status,country,countryCode,city"},
            timeout=3,
        )
        data = r.json()
        if data.get("status") == "success":
            return (data.get("countryCode") or "",
                    data.get("country") or "Unknown",
                    data.get("city") or "")
    except Exception as e:
        logger.debug(f"geo lookup failed for {ip}: {e}")
    return ("", "Unknown", "")


def geo_lookup(ip: str, cf_country: str = "") -> Tuple[str, str, str]:
    """Resolve (country_code, country_name, city) for an IP. Cached per IP."""
    if not ip or _is_private_ip(ip):
        return ("--", "Local network", "")
    cached = _GEO_CACHE.get(ip)
    if cached is not None:
        # Cached entry may still have empty code (failed lookup) — keep it,
        # but prefer a CF header code that arrived later.
        code, name, city = cached
        if cf_country and not code:
            return (cf_country, name if name not in ("", "Unknown") else cf_country, city)
        return cached
    if cf_country:
        # Cloudflare gives us the country instantly; still cache it under the IP.
        result = (cf_country, cf_country, "")
        _GEO_CACHE[ip] = result
        return result
    result = _lookup_ip_api(ip)
    _GEO_CACHE[ip] = result
    return result


# ---------------------------------------------------------------------------
# Background writer — a single consumer thread + a queue of visit events
# ---------------------------------------------------------------------------

_q: "queue.Queue" = queue.Queue(maxsize=5000)


def _writer_loop():
    while True:
        try:
            event = _q.get(timeout=1.0)
        except queue.Empty:
            continue
        if event is None:  # shutdown sentinel
            break
        try:
            record_visit(**event)
        except Exception as e:
            logger.warning(f"visit insert failed: {e}")
        finally:
            _q.task_done()


_thread: Optional[threading.Thread] = None


def start_visit_writer():
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_writer_loop, name="visit-writer", daemon=True)
        _thread.start()


def stop_visit_writer():
    try:
        _q.put_nowait(None)
    except Exception:
        pass


def track_visit(visitor_id: str, user_id: Optional[int], ip: str,
                path: str, referrer: str, user_agent: str,
                cf_country: str = ""):
    """Queue a visit for background insertion (never raises, never blocks)."""
    event = {
        "visitor_id": (visitor_id or "")[:64],
        "user_id": user_id,
        "ip": (ip or "")[:64],
        "path": path,
        "referrer": referrer,
        "user_agent": user_agent,
    }
    try:
        code, name, city = geo_lookup(ip or "", cf_country)
        event.update({"country_code": code, "country_name": name, "city": city})
    except Exception as e:
        logger.debug(f"geo resolve error: {e}")
        event.update({"country_code": "", "country_name": "Unknown", "city": ""})
    try:
        _q.put_nowait(event)
    except queue.Full:
        pass  # analytics must never break the app
