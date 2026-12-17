"""
Usage analytics, phase 1 (contract: docs/analytics-contract.md).

Six app endpoints (/recommend, /search, /ask, /scan, /deals, /pairings) each leave
one row in `usage_events` (migrations/003_usage_events.sql): which feature, platform
and build from the User-Agent, language, the user's choices, a daily anonymous
visitor hash, the HTTP status and latency. Admins read it via GET /admin/analytics.

Privacy:
- No IP address is ever stored. The visitor hash is sha256(daily salt + IP + UA),
  cut to 16 hex. The salt is random per Madrid day and kept in app_state
  ('usage_salt') so a restart keeps it for the day; the next day's salt replaces it,
  so hashes can't be linked across days or reversed.
- Requests from browsers (platform "web": the pomogaika.info live demo) are not
  logged at all: the site promises no analytics.
- Free texts (sommelier question, search query) are nulled after 90 days.

Never in the request's way: the middleware only appends a dict to an in-memory
queue after the response has been sent; a background task writes batches every
FLUSH_EVERY seconds (sooner at FLUSH_BATCH events). A Supabase error or a missing
table is logged (at most once per WARN_EVERY per kind of problem) and the API keeps
working. USAGE_ANALYTICS=off disables it (e.g. local runs).

main.py wires it in: app.add_middleware(UsageMiddleware), start_usage_writer() at
startup, shutdown_flush() at shutdown, include_router(admin_router). Endpoints add
what only they know with note(request, ...).
"""

import asyncio
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from postgrest.exceptions import APIError
from postgrest.types import ReturnMethod
from starlette.datastructures import Headers, QueryParams

from auth import require_admin
from supabase_client import get_supabase, reset_supabase

logger = logging.getLogger(__name__)

MADRID = ZoneInfo("Europe/Madrid")
TABLE = "usage_events"

KINDS = ("recommend", "search", "ask", "scan", "deals", "pairings")
APP_PLATFORMS = ("ios", "android")
LOGGED_PLATFORMS = ("ios", "android", "other")      # "web" is never logged

# (method, path) -> kind. Nothing else is logged (/health, /version, /admin/*, ...).
ROUTES = {
    ("GET", "/recommend"): "recommend",
    ("GET", "/search"): "search",
    ("POST", "/ask"): "ask",
    ("POST", "/scan"): "scan",
    ("GET", "/deals"): "deals",
    ("POST", "/pairings"): "pairings",
}

FLUSH_EVERY = 10            # seconds between writes
FLUSH_BATCH = 50            # write sooner once this many events are waiting
INSERT_CHUNK = 500          # rows per insert request
QUEUE_MAX = 5000            # waiting events kept while Supabase is down; oldest dropped
BACKOFF_MIN, BACKOFF_MAX = 30, 600
WARN_EVERY = 600            # at most one warning per problem per 10 minutes
TEXT_MAX = 500
TEXT_RETENTION_DAYS = 90
SALT_KEY = "usage_salt"
SHUTDOWN_FLUSH_TIMEOUT = 5
PAGE = 1000                 # PostgREST's default max rows per select

ENABLED = os.environ.get("USAGE_ANALYTICS", "on").strip().lower() not in ("off", "0", "false", "no")

# --- User-Agent, visitor -----------------------------------------------------------------

_UA_PRODUCT = re.compile(r"^([^\s/]+)/([^\s/]+)")
_BUILD = re.compile(r"[0-9][0-9A-Za-z.\-]{0,19}")


def parse_user_agent(ua: Optional[str]) -> tuple[str, Optional[str]]:
    """(platform, app build) from a User-Agent.
    iOS (URLSession default): 'Pomogaika/15 CFNetwork/3826.500.111.2.2 Darwin/25.0.0'
    -> ('ios', '15'); the product name may be URL-encoded. Android (OkHttp default):
    'okhttp/4.12.0' -> ('android', None). Browsers -> 'web'. Anything else -> 'other'."""
    ua = (ua or "").strip()
    if "CFNetwork" in ua or "Darwin" in ua:
        build = None
        m = _UA_PRODUCT.match(ua)
        if m and m.group(1) not in ("CFNetwork", "Darwin") and _BUILD.fullmatch(m.group(2)):
            build = m.group(2)
        return "ios", build
    if ua.lower().startswith("okhttp"):
        return "android", None
    if "Mozilla" in ua:
        return "web", None
    return "other", None


def client_ip(scope: dict, headers: Headers) -> str:
    """First X-Forwarded-For entry (Render's proxy), like ai_routes._client_ip."""
    forwarded = headers.get("x-forwarded-for", "")
    client = scope.get("client")
    return forwarded.split(",")[0].strip() or (client[0] if client else "?")


def visitor_hash(salt: bytes, ip: str, ua: str) -> str:
    h = hashlib.sha256(salt)
    h.update(ip.encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(ua.encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def madrid_today(now: Optional[datetime] = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(MADRID).date()


# --- daily salt ----------------------------------------------------------------------------

@dataclass(frozen=True)
class _Salt:
    day: date
    key: bytes
    persisted: bool          # False: Supabase was unreachable, this process made it up


_salt: Optional[_Salt] = None
_salt_lock = threading.Lock()
_salt_retry_at = 0.0        # monotonic; a process-local salt is persisted again after this
SALT_RETRY = 60


def _read_salt_row(sb) -> tuple[bool, dict]:
    rows = sb.table("app_state").select("value").eq("key", SALT_KEY).execute().data or []
    return bool(rows), ((rows[0].get("value") if rows else None) or {})


def _valid_salt(value: dict, day: date) -> Optional[bytes]:
    if value.get("date") != day.isoformat():
        return None
    try:
        key = bytes.fromhex(str(value.get("salt") or ""))
    except ValueError:
        return None
    return key if len(key) >= 16 else None


def _load_or_rotate_salt(day: date, candidate: Optional[bytes] = None) -> bytes:
    """Blocking. The salt for `day` from app_state; when the stored one is from another
    day, a new one REPLACES it (compare-and-set on the stored date, so two processes
    during a deploy agree on one salt). Raises on a Supabase error."""
    sb = get_supabase()
    exists, value = _read_salt_row(sb)
    key = _valid_salt(value, day)
    if key:
        return key
    if str(value.get("date") or "") > day.isoformat():
        raise RuntimeError("the stored usage salt is from a later day (clock skew?)")
    new = {"date": day.isoformat(), "salt": (candidate or secrets.token_bytes(32)).hex()}
    now_iso = datetime.now(timezone.utc).isoformat()
    if not exists:
        sb.table("app_state").upsert({"key": SALT_KEY, "value": new, "updated_at": now_iso},
                                     on_conflict="key", ignore_duplicates=True).execute()
    else:
        query = sb.table("app_state").update({"value": new, "updated_at": now_iso}).eq("key", SALT_KEY)
        old = value.get("date")
        query = query.eq("value->>date", old) if old else query.is_("value->>date", "null")
        query.execute()
    _, value = _read_salt_row(sb)          # whoever won the race
    key = _valid_salt(value, day)
    if not key:
        raise RuntimeError("usage salt was not stored")
    return key


def ensure_salt(day: date) -> _Salt:
    """Blocking, never raises. The salt for `day`, loading or rotating it in app_state.
    If Supabase is unreachable, a process-local salt is used and persisted later."""
    global _salt, _salt_retry_at
    with _salt_lock:
        current = _salt
        if current and current.day == day and current.persisted:
            return current
        candidate = current.key if current and current.day == day else None
        try:
            _salt = _Salt(day, _load_or_rotate_salt(day, candidate), True)
        except Exception as e:
            _salt_retry_at = time.monotonic() + SALT_RETRY
            _warn("salt", f"Usage analytics: daily salt not loaded from app_state "
                          f"({type(e).__name__}: {e}); using a process-local one")
            if not current or current.day != day:
                _salt = _Salt(day, secrets.token_bytes(32), False)
        return _salt


# --- the event queue ------------------------------------------------------------------------

STATE_KEY = "usage_event"
_queue: deque = deque()
_dropped = 0
_last_warned: dict[str, float] = {}
_wake: Optional[asyncio.Event] = None
_retry_at = 0.0             # monotonic time before which no write is tried
_backoff = 0.0


def _warn(key: str, message: str) -> None:
    now = time.monotonic()
    last = _last_warned.get(key)
    if last is None or now - last >= WARN_EVERY:
        _last_warned[key] = now
        logger.warning(message)


def _clip(value: Any, limit: int = 100) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(str(value).split())[:limit]
    return text or None


def _number(value: Optional[str]) -> Any:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _clip(value, 30)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number.is_integer() and "." not in str(value) else number


def _store_list(value: Optional[str]) -> Optional[list[str]]:
    if value is None or not value.strip():
        return None
    return [s.strip().lower()[:30] for s in value.split(",") if s.strip()][:12]


# Query params kept per GET kind: name -> converter.
_STR, _NUM = _clip, _number
_QUERY_PARAMS: dict[str, dict[str, Callable]] = {
    "recommend": {"dish": _STR, "cooking_method": _STR, "meal_time": _STR, "cuisine": _STR,
                  "min_price": _NUM, "max_price": _NUM, "stores": _store_list},
    "search": {"wine_type": _STR, "region": _STR, "min_price": _NUM, "max_price": _NUM,
               "store": _STR, "stores": _store_list},
    "deals": {"wine_type": _STR, "offset": _NUM, "limit": _NUM, "stores": _store_list},
}


def _from_query(kind: str, info: dict, query_string: bytes) -> None:
    query = QueryParams(query_string)
    info["lang"] = _clip(query.get("lang"), 8)
    wanted = _QUERY_PARAMS.get(kind, {})
    for name, value in query.multi_items():
        if name in wanted:
            converted = wanted[name](value)
            if converted is not None:
                info["params"][name] = converted
        elif kind == "recommend" and name.startswith("party_") and len(info["params"]) < 20:
            info["params"][name[:40]] = _clip(value)       # party flow fields, if ever sent
    if kind == "search":
        q = (query.get("query") or "").strip().lower()
        # The apps' party flow runs /search too (1-5 parallel requests per pick, with
        # app-made queries like "semidulce"), always with the quiz budget's min_price
        # (>= 2 €); the Search tab always sends min_price=0. Party queries are not the
        # user's words, so they don't go to `text`.
        min_price = info["params"].get("min_price")
        if isinstance(min_price, (int, float)) and min_price > 0:
            info["params"]["flow"] = "party"
            if q:
                info["params"]["party_query"] = _clip(q)
        else:
            info["params"]["flow"] = "search"
            info["text"] = q[:TEXT_MAX] or None


def start_event(kind: str, scope: dict) -> Optional[dict]:
    """A new event for this request, or None when it must not be logged (browsers)."""
    headers = Headers(scope=scope)
    ua = headers.get("user-agent", "")
    platform, build = parse_user_agent(ua)
    if platform not in LOGGED_PLATFORMS:
        return None
    now = datetime.now(timezone.utc)
    day = madrid_today(now)
    info = {
        "ts": now.isoformat(), "kind": kind, "platform": platform,
        "app_build": _clip(headers.get("x-app-version"), 32) or build,
        "lang": None, "visitor": None,
        # Phase 1 promises no device id (privacy policy 3.11): X-Device-Id is NOT read
        # until phase 2 ships together with the policy update that announces it.
        "device_id": None,
        "params": {}, "text": None, "result_count": None,
        "_day": day, "_t0": time.monotonic(),
    }
    ip = client_ip(scope, headers)
    salt = _salt
    if salt and salt.day == day:
        info["visitor"] = visitor_hash(salt.key, ip, ua)
    else:
        info["_src"] = (ip, ua)            # hashed by the writer once the salt is loaded
    if scope.get("method") == "GET":
        _from_query(kind, info, scope.get("query_string") or b"")
    return info


def finish_event(info: dict, status: int) -> None:
    global _dropped
    info["status"] = int(status)
    info["latency_ms"] = int((time.monotonic() - info.pop("_t0")) * 1000)
    text = info.get("text")
    info["text"] = (" ".join(str(text).split())[:TEXT_MAX] or None) if text else None
    info["lang"] = _clip(info.get("lang"), 8)
    _queue.append(info)
    if len(_queue) > QUEUE_MAX:
        _queue.popleft()
        _dropped += 1
        _warn("dropped", f"Usage analytics: queue full, dropping the oldest events ({_dropped} so far)")
    if _wake is not None and len(_queue) >= FLUSH_BATCH and time.monotonic() >= _retry_at:
        _wake.set()


def note(request: Request, *, lang: Optional[str] = None, text: Optional[str] = None,
         result_count: Optional[int] = None, params: Optional[dict] = None) -> None:
    """For endpoints: add what only the handler knows to this request's event.
    A no-op when the request isn't logged. Never raises."""
    try:
        info = (request.scope.get("state") or {}).get(STATE_KEY)
        if info is None:
            return
        if lang is not None:
            info["lang"] = lang
        if text is not None:
            info["text"] = text
        if result_count is not None:
            info["result_count"] = int(result_count)
        if params:
            info["params"].update(params)
    except Exception as e:
        _warn("note", f"Usage analytics: note() failed: {type(e).__name__}: {e}")


class UsageMiddleware:
    """Pure ASGI middleware: times the logged endpoints and records their status
    (including 4xx/5xx) after the response has gone out."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = ROUTES.get((scope.get("method"), scope.get("path"))) \
            if scope["type"] == "http" and ENABLED else None
        info = None
        if kind:
            try:
                info = start_event(kind, scope)
            except Exception as e:
                _warn("start", f"Usage analytics: event not started: {type(e).__name__}: {e}")
        if info is None:
            await self.app(scope, receive, send)
            return

        scope.setdefault("state", {})[STATE_KEY] = info
        status = None

        async def send_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_status)
        finally:
            try:
                finish_event(info, status or 500)
            except Exception as e:
                _warn("finish", f"Usage analytics: event not recorded: {type(e).__name__}: {e}")


# --- writer -----------------------------------------------------------------------------------

def _resolve_visitors(events: list[dict]) -> None:
    """Hash the events queued before the day's salt was in memory. Blocking."""
    pending = sorted({e["_day"] for e in events if "_src" in e})
    for day in pending:
        current = _salt
        if current and current.day == day:
            key = current.key
        elif day == madrid_today():
            key = ensure_salt(day).key
        else:
            key = None                    # a past day whose salt is gone: no visitor
        for e in events:
            if e.get("_day") == day and "_src" in e:
                ip, ua = e.pop("_src")
                e["visitor"] = visitor_hash(key, ip, ua) if key else None


def _row(event: dict) -> dict:
    return {k: v for k, v in event.items() if not k.startswith("_")}


def _write(events: list[dict], progress: list[int]) -> None:
    """Blocking. Insert `events`; progress[0] counts the rows written."""
    _resolve_visitors(events)
    sb = get_supabase()
    for i in range(0, len(events), INSERT_CHUNK):
        chunk = events[i:i + INSERT_CHUNK]
        sb.table(TABLE).insert([_row(e) for e in chunk], returning=ReturnMethod.minimal).execute()
        progress[0] += len(chunk)


_flush_lock = asyncio.Lock()


async def flush() -> int:
    """Write the waiting events. Never raises; on failure the unwritten events go back
    to the front of the queue and writes pause (30 s, doubling up to 10 min)."""
    global _retry_at, _backoff, _dropped
    if not _queue or _flush_lock.locked():
        return 0
    async with _flush_lock:
        events = list(_queue)
        _queue.clear()
        progress = [0]
        try:
            await asyncio.to_thread(_write, events, progress)
            _backoff = 0.0
            return progress[0]
        except Exception as e:
            rest = events[progress[0]:]
            _queue.extendleft(reversed(rest))
            while len(_queue) > QUEUE_MAX:
                _queue.popleft()
                _dropped += 1
            _backoff = min(BACKOFF_MAX, _backoff * 2) if _backoff else BACKOFF_MIN
            _retry_at = time.monotonic() + _backoff
            hint = (" (has migrations/003_usage_events.sql been run?)"
                    if isinstance(e, APIError) else "")
            _warn("write", f"Usage analytics: {len(rest)} events not written{hint}: "
                           f"{type(e).__name__}: {e}; retrying in {int(_backoff)} s")
            if not isinstance(e, APIError):
                reset_supabase()          # a dropped connection: reconnect next time
            return progress[0]


def purge_old_texts(now: Optional[datetime] = None) -> None:
    """Blocking. Erase free texts older than TEXT_RETENTION_DAYS (rows stay)."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=TEXT_RETENTION_DAYS)).isoformat()
    get_supabase().table(TABLE).update({"text": None}, returning=ReturnMethod.minimal) \
        .lt("ts", cutoff).not_.is_("text", "null").execute()


_retention_day: Optional[date] = None


async def daily_maintenance() -> None:
    """Once per Madrid day (per process): rotate the salt, erase old texts. Never raises."""
    global _retention_day
    today = madrid_today()
    current = _salt
    if current is None or current.day != today or (
            not current.persisted and time.monotonic() >= _salt_retry_at):
        await asyncio.to_thread(ensure_salt, today)
    if _retention_day != today and time.monotonic() >= _retry_at:
        _retention_day = today            # a failure is retried tomorrow (the purge is cumulative)
        try:
            await asyncio.to_thread(purge_old_texts)
            logger.info(f"Usage analytics: texts older than {TEXT_RETENTION_DAYS} days erased")
        except Exception as e:
            _warn("purge", f"Usage analytics: old texts not erased: {type(e).__name__}: {e}")


_writer_task: Optional[asyncio.Task] = None


async def _writer_loop() -> None:
    while True:
        try:
            try:
                await asyncio.wait_for(_wake.wait(), timeout=FLUSH_EVERY)
            except asyncio.TimeoutError:
                pass
            _wake.clear()
            if time.monotonic() >= _retry_at:
                await flush()
            await daily_maintenance()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _warn("loop", f"Usage analytics writer: {type(e).__name__}: {e}")
            await asyncio.sleep(FLUSH_EVERY)


def start_usage_writer() -> None:
    """Hook for main's startup."""
    global _writer_task, _wake
    if not ENABLED:
        logger.info("Usage analytics disabled by USAGE_ANALYTICS")
        return
    if _writer_task is None or _writer_task.done():
        _wake = asyncio.Event()
        _writer_task = asyncio.get_running_loop().create_task(_writer_loop())
        logger.info("Usage analytics writer started")


async def shutdown_flush() -> None:
    """Hook for main's shutdown: write what's waiting (a deploy would lose it)."""
    global _writer_task
    task, _writer_task = _writer_task, None
    if task is not None:
        task.cancel()
        await asyncio.wait({task}, timeout=2)     # let it release the flush lock
    try:
        await asyncio.wait_for(flush(), timeout=SHUTDOWN_FLUSH_TIMEOUT)
    except Exception as e:
        logger.warning(f"Usage analytics: final flush failed: {type(e).__name__}: {e}")


# --- admin: aggregation ------------------------------------------------------------------------

TOP_N = 30
BUDGET_BUCKETS = (("2-6", 6.0), ("6-15", 15.0), ("15-30", 30.0))
BUDGET_LABELS = tuple(label for label, _ in BUDGET_BUCKETS) + ("30+",)
DEVICES_NOTE = ("Android registers its push token on every launch; iOS only with push "
                "permission. Favorites sync (apps 2.4+) also refreshes it.")


def budget_bucket(max_price: Any) -> Optional[str]:
    """The quiz budget by its upper bound: <=6 '2-6', <=15 '6-15', <=30 '15-30', else '30+'."""
    if isinstance(max_price, bool) or not isinstance(max_price, (int, float)):
        return None
    for label, upper in BUDGET_BUCKETS:
        if max_price <= upper:
            return label
    return "30+"


def parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _top(counter: Counter, n: int = TOP_N) -> list[list]:
    return [[k, c] for k, c in sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))[:n]]


def _ok(status: Any) -> bool:
    return isinstance(status, int) and 200 <= status < 300


def _positive(value: Any) -> bool:
    if value is True:
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def aggregate(rows: list[dict], *, today: date, days: int, devices: Optional[dict] = None,
              collecting_since: Optional[date] = None) -> dict:
    """GET /admin/analytics from usage_events rows (pure). Madrid days; only ios/android
    count, except daily visitors of 'other'. Feature numbers count answered requests
    (2xx); failed ones are in `errors`."""
    day_list = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    visitors = {d: {p: set() for p in LOGGED_PLATFORMS} for d in day_list}
    events = {d: Counter() for d in day_list}
    totals, err_kind, err_status, langs = Counter(), Counter(), Counter(), Counter()
    builds = {p: defaultdict(set) for p in APP_PLATFORMS}
    rec = {k: Counter() for k in ("dish", "cooking_method", "meal_time", "cuisine", "stores")}
    budget, rec_zero = Counter(), 0
    search_top, search_zero, search_types = Counter(), Counter(), Counter()
    search_with_text = 0
    party_requests, party_types = 0, Counter()
    ask_understood, ask_modes = 0, Counter()
    scan_recognized = scan_matched = 0
    deals_views, deals_types = 0, Counter()
    pairings_cached = 0
    first_seen: Optional[date] = None

    for r in rows:
        ts = parse_ts(r.get("ts"))
        if ts is None:
            continue
        d = ts.astimezone(MADRID).date()
        if d not in events:
            continue
        first_seen = d if first_seen is None or d < first_seen else first_seen
        platform, visitor = r.get("platform"), r.get("visitor")
        if platform in LOGGED_PLATFORMS and visitor:
            visitors[d][platform].add(visitor)
        kind = r.get("kind")
        if platform not in APP_PLATFORMS or kind not in KINDS:
            continue
        if not _ok(r.get("status")):
            err_kind[kind] += 1
            err_status[str(r.get("status"))] += 1
            continue
        if r.get("app_build") and visitor:
            builds[platform][r["app_build"]].add((d, visitor))
        params = r.get("params") if isinstance(r.get("params"), dict) else {}
        if kind == "search" and params.get("flow") == "party":
            party_requests += 1           # not a Search-tab search: counted apart
            party_types[params.get("wine_type") or params.get("party_query") or "?"] += 1
            continue
        events[d][kind] += 1
        totals[kind] += 1
        if r.get("lang"):
            langs[r["lang"]] += 1
        count = r.get("result_count")

        if kind == "recommend":
            for dish in str(params.get("dish") or "").split(","):
                if dish.strip():
                    rec["dish"][dish.strip().lower()] += 1
            for key in ("cooking_method", "meal_time", "cuisine"):
                value = params.get(key)
                if isinstance(value, str) and value.strip():
                    rec[key][value.strip().lower()] += 1
            bucket = budget_bucket(params.get("max_price"))
            if bucket:
                budget[bucket] += 1
            for store in params.get("stores") or []:
                rec["stores"][store] += 1
            rec_zero += count == 0
        elif kind == "search":
            text = r.get("text")
            if params.get("wine_type"):
                search_types[params["wine_type"]] += 1
            if text:
                search_with_text += 1
                search_top[text] += 1
                if count == 0:
                    search_zero[text] += 1
        elif kind == "ask":
            if params.get("understood") is True:
                ask_understood += 1
                ask_modes[params.get("mode") or "?"] += 1
        elif kind == "scan":
            scan_recognized += params.get("recognized") is True
            scan_matched += _positive(params.get("matched"))
        elif kind == "deals":
            if not params.get("offset"):
                deals_views += 1
                deals_types[params.get("wine_type") or "all"] += 1
        elif kind == "pairings":
            pairings_cached += params.get("cached") is True

    # Averages over whole days since collection started (today is still running).
    since = collecting_since or first_seen
    avg_days: list[date] = []
    if since is not None:
        avg_days = [d for d in day_list if since <= d < today] or ([today] if since <= today else [])
    avg = {p: round(sum(len(visitors[d][p]) for d in avg_days) / len(avg_days), 1) if avg_days else 0.0
           for p in LOGGED_PLATFORMS}

    return {
        "range": {"from": day_list[0].isoformat(), "to": today.isoformat(), "days": days,
                  "tz": "Europe/Madrid"},
        "collecting_since": collecting_since.isoformat() if collecting_since else None,
        "daily": [{"date": d.isoformat(),
                   "visitors": {p: len(visitors[d][p]) for p in LOGGED_PLATFORMS},
                   "events": {k: events[d][k] for k in KINDS}} for d in day_list],
        "totals": {"events": {k: totals[k] for k in KINDS}, "avg_daily_visitors": avg,
                   "avg_days": len(avg_days)},
        "errors": {"by_kind": {k: err_kind[k] for k in KINDS}, "by_status": dict(sorted(err_status.items()))},
        "devices": devices,
        "recommend": {
            "dish": _top(rec["dish"]), "cooking_method": _top(rec["cooking_method"]),
            "meal_time": _top(rec["meal_time"]), "cuisine": _top(rec["cuisine"]),
            "budget": [[label, budget[label]] for label in BUDGET_LABELS],
            "stores": _top(rec["stores"]), "zero_results": rec_zero,
        },
        "lang": _top(langs),
        "app_builds": {p: _top(Counter({b: len(s) for b, s in builds[p].items()})) for p in APP_PLATFORMS},
        "search": {"total": totals["search"], "with_text": search_with_text, "top": _top(search_top),
                   "zero_results": _top(search_zero), "wine_type": _top(search_types)},
        "party": {"requests": party_requests, "filters": _top(party_types)},
        "ask": {"total": totals["ask"], "understood": ask_understood, "modes": _top(ask_modes)},
        "scan": {"total": totals["scan"], "recognized": scan_recognized, "matched": scan_matched},
        "deals": {"views": deals_views, "pages": totals["deals"], "wine_type": _top(deals_types)},
        "pairings": {"total": totals["pairings"], "cached": pairings_cached},
    }


# --- admin: Supabase side -----------------------------------------------------------------------

EVENT_COLUMNS = "id, ts, kind, platform, app_build, lang, visitor, params, text, result_count, status"


def _select_all(build: Callable[[], Any]) -> list[dict]:
    """Every row of an ordered select, paging past PostgREST's 1000-row limit."""
    rows: list[dict] = []
    while True:
        batch = build().range(len(rows), len(rows) + PAGE - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < PAGE:
            return rows


def _madrid_midnight_utc(day: date) -> str:
    return datetime.combine(day, dtime.min, MADRID).astimezone(timezone.utc).isoformat()


def device_stats(sb, now: datetime) -> dict:
    """Push-token and favorites counts from device_tokens / device_favorites. A part
    that can't be read is null."""
    out: dict[str, Any] = {"push_tokens": None, "active_push_tokens": None,
                           "favorites_devices": None, "note": DEVICES_NOTE}
    try:
        tokens = _select_all(lambda: sb.table("device_tokens")
                             .select("device_id, platform, updated_at").order("device_id"))
        out["push_tokens"] = {p: sum(1 for t in tokens if t.get("platform") == p) for p in APP_PLATFORMS}
        active = {}
        for n in (1, 7, 30):
            since = now - timedelta(days=n)
            active[f"{n}d"] = {p: sum(1 for t in tokens if t.get("platform") == p
                                      and (parse_ts(t.get("updated_at")) or since) > since)
                               for p in APP_PLATFORMS}
        out["active_push_tokens"] = active
    except Exception as e:
        logger.warning(f"Analytics: device_tokens not read: {type(e).__name__}: {e}")
    try:
        favorites = _select_all(lambda: sb.table("device_favorites")
                                .select("device_id").order("device_id").order("wine_id"))
        out["favorites_devices"] = len({f["device_id"] for f in favorites})
    except Exception as e:
        logger.warning(f"Analytics: device_favorites not read: {type(e).__name__}: {e}")
    return out


def build_analytics(days: int, now: Optional[datetime] = None) -> dict:
    """Blocking. Raises when usage_events can't be read."""
    now = now or datetime.now(timezone.utc)
    today = madrid_today(now)
    start = _madrid_midnight_utc(today - timedelta(days=days - 1))
    sb = get_supabase()
    rows = _select_all(lambda: sb.table(TABLE).select(EVENT_COLUMNS).gte("ts", start).order("id"))
    first = sb.table(TABLE).select("ts").order("ts").range(0, 0).execute().data or []
    first_ts = parse_ts(first[0].get("ts")) if first else None
    return aggregate(rows, today=today, days=days, devices=device_stats(sb, now),
                     collecting_since=first_ts.astimezone(MADRID).date() if first_ts else None)


def latest_texts(kind: str, days: int, limit: int, offset: int, platforms: tuple,
                 now: Optional[datetime] = None) -> dict:
    """Blocking. Newest free texts of `kind` with their outcome."""
    now = now or datetime.now(timezone.utc)
    start = _madrid_midnight_utc(madrid_today(now) - timedelta(days=days - 1))
    result = (get_supabase().table(TABLE)
              .select("id, ts, platform, lang, text, params, result_count", count="exact")
              .eq("kind", kind).in_("platform", list(platforms)).gte("ts", start)
              .not_.is_("text", "null")
              .order("ts", desc=True).order("id", desc=True)
              .range(offset, offset + limit - 1).execute())
    items = []
    for r in result.data or []:
        item = {"ts": r.get("ts"), "platform": r.get("platform"), "lang": r.get("lang"), "text": r.get("text")}
        if kind == "ask":
            item["understood"] = (r.get("params") or {}).get("understood")
        else:
            item["result_count"] = r.get("result_count")
        items.append(item)
    total = getattr(result, "count", None)
    return {"items": items, "total": total if total is not None else offset + len(items)}


admin_router = APIRouter(prefix="/admin", tags=["admin"])

_UNAVAILABLE = ("Analytics unavailable ({error}). If the usage_events table is missing, "
                "run migrations/003_usage_events.sql in the Supabase SQL Editor.")


async def _with_retry(func, *args):
    try:
        return await asyncio.to_thread(func, *args)
    except Exception as e:
        logger.warning(f"Analytics query failed ({type(e).__name__}: {e}), retrying with a new client")
        reset_supabase()
    try:
        return await asyncio.to_thread(func, *args)
    except Exception as e:
        logger.error(f"Analytics query failed twice: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail=_UNAVAILABLE.format(error=f"{type(e).__name__}: {e}"))


@admin_router.get("/analytics")
async def analytics(
    days: int = Query(30, ge=1, le=365, description="Madrid calendar days, today included"),
    user=Depends(require_admin),
):
    """Usage dashboard: daily visitors, feature use, quiz answers, searches, devices."""
    return await _with_retry(build_analytics, days)


@admin_router.get("/analytics/texts")
async def analytics_texts(
    kind: str = Query(..., pattern="^(ask|search)$"),
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    platform: Optional[str] = Query(None, pattern="^(ios|android|other)$",
                                    description="Only this platform; default: ios and android"),
    user=Depends(require_admin),
):
    """Latest free texts (sommelier questions or search queries), newest first. Texts
    older than 90 days have been erased."""
    platforms = (platform,) if platform else APP_PLATFORMS
    return await _with_retry(latest_texts, kind, days, limit, offset, platforms)
