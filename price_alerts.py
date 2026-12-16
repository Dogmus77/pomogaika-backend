"""
Daily «Цена упала» push (contract: docs/api-contract-2.4.0.md, section 3).

Once a day after 11:00 Europe/Madrid, every device with price_alerts on gets at most
one push listing its favorites whose current price is <= 95% of the reference price.

Reference price per (device, wine), stored in device_favorites.reference_price:
- starts at the price the app showed when the wine was synced (price_seen);
- moves UP to the current price whenever the price rises above it;
- is set to the notified price after a push.
So each new promo notifies once, and a price that just stays low does not.

Texts come from templates in the five app languages (no Claude call per push).

Safety:
- an app_state row ('price_drop_job') records the last completed run date and is
  claimed with a compare-and-set, so a restart or an overlapping deploy does not
  run the job twice; an asyncio.Lock does the same inside the process;
- devices already notified today (last_notified_at) are skipped, so even a repeated
  run never sends a second price push the same day;
- prices are taken from a catalogue refreshed just before the run, never older
  than MAX_CATALOGUE_AGE.

Admin: POST /admin/jobs/price-drops?dry_run=true shows who would get which text.
"""

import asyncio
import logging
import time
import os
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from postgrest.types import ReturnMethod

import prices
from auth import require_admin
from prices import IMPLAUSIBLE_DISCOUNT, effective_price, parse_ts, select_all
from push_notifications import send_push_to_devices
from supabase_client import get_supabase

logger = logging.getLogger(__name__)

MADRID = ZoneInfo("Europe/Madrid")
RUN_FROM_HOUR = 11          # local Madrid time; no price pushes before 11:00 ...
RUN_UNTIL_HOUR = 21         # ... or after 21:00 (a day missed is caught up tomorrow)
CHECK_EVERY = 600           # seconds between scheduler checks
DROP_RATIO = 0.95           # push when current <= 95% of the reference price
MAX_CATALOGUE_AGE = 2 * 3600
CATALOGUE_WAIT = 300        # seconds to wait for a fresh catalogue before a run
RUNNING_STALE = timedelta(minutes=30)   # a "running" claim older than this was a crash
STATE_KEY = "price_drop_job"

LANGS = ("ru", "uk", "be", "en", "es")


# --- texts ------------------------------------------------------------------------------

STORE_NAMES = {
    "consum": "Consum", "mercadona": "Mercadona", "masymas": "Masymas", "condis": "Condis",
    "froiz": "Froiz", "hiperber": "Hiperber", "alcampo": "Alcampo", "dia": "DIA",
}

# one: a single wine; many: several wines (count >= 2). Slavic languages pick the noun
# and verb form by number: 1 / 2-4 / 5+ (21 -> 1, 12 -> 5+).
TEXTS = {
    "ru": {
        "title_one": "\U0001F3F7️ Цена упала",
        "title_many": "\U0001F3F7️ Цены упали",
        "one": "{name} подешевело: {old} → {new} € в {store}",
        "many": "{count} {wines} из избранного {verb}",
        "wines": ("вино", "вина", "вин"),
        "verb": ("подешевело", "подешевели", "подешевели"),
    },
    "uk": {
        "title_one": "\U0001F3F7️ Ціна впала",
        "title_many": "\U0001F3F7️ Ціни впали",
        "one": "{name} подешевшало: {old} → {new} € у {store}",
        "many": "{count} {wines} з обраного {verb}",
        "wines": ("вино", "вина", "вин"),
        "verb": ("подешевшало", "подешевшали", "подешевшали"),
    },
    "be": {
        "title_one": "\U0001F3F7️ Цана ўпала",
        "title_many": "\U0001F3F7️ Цэны ўпалі",
        "one": "{name} патаннела: {old} → {new} € у {store}",
        "many": "{count} {wines} з абранага {verb}",
        "wines": ("віно", "віны", "він"),
        "verb": ("патаннела", "патаннелі", "патаннелі"),
    },
    "en": {
        "title_one": "\U0001F3F7️ Price drop",
        "title_many": "\U0001F3F7️ Prices dropped",
        "one": "{name}: €{old} → €{new} at {store}",
        "many": "{count} wines from your favorites are cheaper now",
    },
    "es": {
        "title_one": "\U0001F3F7️ Bajada de precio",
        "title_many": "\U0001F3F7️ Bajadas de precio",
        "one": "{name}: {old} → {new} € en {store}",
        "many": "{count} vinos de tus favoritos han bajado de precio",
    },
}

MAX_NAME_LEN = 48             # a product name on its own
MAX_NAME_WITH_BRAND_LEN = 58  # 'name (brand)', for stores whose names lack the brand
_VOLUME_RE = re.compile(r"\s*\b\d+(?:[.,]\d+)?\s*(?:cl|ml|l|litros?)\.?\s*$", re.IGNORECASE)
_SMALL_WORDS = {"de", "del", "la", "las", "los", "el", "y", "en", "i", "a"}


def format_price(value: float, lang: str) -> str:
    """7.95 -> '7,95' (ru/uk/be/es) or '7.95' (en)."""
    text = f"{value:.2f}"
    return text if lang == "en" else text.replace(".", ",")


def _slavic_form(n: int, forms: tuple) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return forms[2]
    n %= 10
    if n == 1:
        return forms[0]
    if 2 <= n <= 4:
        return forms[1]
    return forms[2]


def _tidy(text: Optional[str]) -> str:
    """Collapse whitespace; 'VINO TORO BAJOZ TINTO' -> 'Vino Toro Bajoz Tinto'."""
    text = " ".join((text or "").split())
    letters = [c for c in text if c.isalpha()]
    if len(letters) > 3 and all(c.isupper() for c in letters):
        words = text.lower().split(" ")
        text = " ".join(w if i and w in _SMALL_WORDS else w.title() for i, w in enumerate(words))
    return text


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,.;:-–(") + "…"


def short_wine_name(name: Optional[str], brand: Optional[str] = None) -> str:
    """A push-sized product name. Drops the bottle size, de-capitalizes ALL-CAPS names,
    adds the brand when the name lacks it (Consum: 'Vino Tinto Crianza D.O. Rioja'),
    and cuts at a word boundary with '…'."""
    text = _VOLUME_RE.sub("", _tidy(name))
    label = _tidy(brand)
    if not text:
        return _cut(label, MAX_NAME_LEN)
    if label and label.lower() not in text.lower():
        room = MAX_NAME_WITH_BRAND_LEN - len(label) - 3
        if room >= 16:
            return f"{_cut(text, room)} ({label})"
    return _cut(text, MAX_NAME_LEN)


@dataclass
class Drop:
    wine_id: str
    name: str
    brand: str
    store: str
    old: float      # reference price
    new: float      # current price

    @property
    def ratio(self) -> float:
        return (self.old - self.new) / self.old if self.old else 0.0


def push_text(lang: str, drops: list[Drop]) -> tuple[str, str]:
    """(title, body) in `lang` for one device's drops (biggest drop first)."""
    t = TEXTS.get(lang) or TEXTS["ru"]
    if len(drops) == 1:
        d = drops[0]
        body = t["one"].format(
            name=short_wine_name(d.name, d.brand) or d.wine_id,
            old=format_price(d.old, lang), new=format_price(d.new, lang),
            store=STORE_NAMES.get(d.store, d.store.title()),
        )
        return t["title_one"], body
    n = len(drops)
    if "wines" in t:
        body = t["many"].format(count=n, wines=_slavic_form(n, t["wines"]), verb=_slavic_form(n, t["verb"]))
    else:
        body = t["many"].format(count=n)
    return t["title_many"], body


# --- planning (pure) ------------------------------------------------------------------

@dataclass
class DevicePush:
    device_id: str
    fcm_token: str
    platform: Optional[str]
    lang: str
    drops: list[Drop]
    title: str
    body: str
    data: dict


@dataclass
class Plan:
    pushes: list[DevicePush] = field(default_factory=list)
    raise_refs: dict[str, float] = field(default_factory=dict)  # wine -> price, refs below it go up
    init_refs: dict[str, float] = field(default_factory=dict)   # wine -> price, for refs still NULL
    stats: Counter = field(default_factory=Counter)


def _num(value: Any) -> Optional[float]:
    try:
        return round(float(value), 2) if value is not None else None
    except (TypeError, ValueError):
        return None


def devices_notified_on(favorites: list[dict], day: date) -> set[str]:
    out = set()
    for f in favorites:
        ts = parse_ts(f.get("last_notified_at"))
        if ts and ts.astimezone(MADRID).date() == day:
            out.add(f["device_id"])
    return out


def plan_price_drops(favorites: list[dict], tokens: dict[str, dict], catalogue: dict[str, Any],
                     notified_today: set[str]) -> Plan:
    """Decide today's pushes and reference-price updates.

    favorites: device_favorites rows; tokens: device_id -> device_tokens row, only
    devices with price_alerts on; catalogue: wine id -> current wine (price,
    discount_price, name, brand, store); notified_today: devices already pushed today.
    """
    plan = Plan()
    drops_by_device: dict[str, list[Drop]] = defaultdict(list)
    plan.stats["favorites"] = len(favorites)
    for f in favorites:
        wine = catalogue.get(f["wine_id"])
        current = effective_price(getattr(wine, "price", None), getattr(wine, "discount_price", None)) if wine else None
        if current is None:
            plan.stats["not_in_catalogue"] += 1        # unknown now: leave the reference alone
            continue
        ref = _num(f.get("reference_price"))
        if ref is None:
            plan.init_refs[f["wine_id"]] = current
        elif current > ref:
            plan.raise_refs[f["wine_id"]] = current
        elif current <= ref * DROP_RATIO + 1e-9:
            if current < ref * (1 - IMPLAUSIBLE_DISCOUNT):
                plan.stats["implausible_drop"] += 1
                logger.warning(f"Price drop {f['wine_id']} {ref} -> {current} looks like a parser "
                               f"error, not notifying")
                continue
            drops_by_device[f["device_id"]].append(Drop(
                wine_id=f["wine_id"], name=getattr(wine, "name", "") or "",
                brand=getattr(wine, "brand", "") or "", store=getattr(wine, "store", "") or "",
                old=ref, new=current,
            ))

    for device_id in sorted(drops_by_device):
        drops = drops_by_device[device_id]
        token = tokens.get(device_id)
        if not token or not token.get("fcm_token"):
            plan.stats["no_token_or_alerts_off"] += 1
            continue
        if device_id in notified_today:
            plan.stats["already_notified_today"] += 1
            continue
        drops.sort(key=lambda d: (-d.ratio, d.wine_id))
        lang = token.get("language") if token.get("language") in LANGS else "ru"
        title, body = push_text(lang, drops)
        data = {"type": "price_drop", "wine_id": drops[0].wine_id} if len(drops) == 1 else {"type": "price_drop"}
        plan.pushes.append(DevicePush(device_id, token["fcm_token"], token.get("platform"), lang,
                                      drops, title, body, data))
    return plan


# --- Supabase side ----------------------------------------------------------------------

class JobError(Exception):
    """The run could not be completed; the scheduler retries later the same day."""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _load() -> tuple[list[dict], dict[str, dict]]:
    sb = get_supabase()
    favorites = select_all(lambda: sb.table("device_favorites")
                           .select("device_id, wine_id, reference_price, last_notified_at")
                           .order("device_id").order("wine_id"))
    token_rows = select_all(lambda: sb.table("device_tokens")
                            .select("device_id, fcm_token, platform, language")
                            .eq("price_alerts", True).order("device_id"))
    return favorites, {r["device_id"]: r for r in token_rows}


def _apply(plan: Plan, delivered: set[str], now: datetime) -> Counter:
    """Write the reference prices. One request per wine; a failed request is logged and
    the rest still go through."""
    sb = get_supabase()
    done = Counter()
    notified: dict[str, tuple[float, list[str]]] = {}
    for push in plan.pushes:
        if push.device_id in delivered:
            for d in push.drops:
                notified.setdefault(d.wine_id, (d.new, []))[1].append(push.device_id)

    def run(label: str, query) -> None:
        # One retry: the pushes have already gone out, so a lost "notified" update would
        # let the same drop push again tomorrow.
        for attempt in (1, 2):
            try:
                query.execute()
                done[label] += 1
                return
            except Exception as e:
                if attempt == 1:
                    time.sleep(2)
                    continue
                done[f"{label}_failed"] += 1
                logger.error(f"Price-drop job: {label} update failed after a retry "
                             f"(may push the same drop again tomorrow): {type(e).__name__}: {e}")

    for wine_id, (price, devices) in notified.items():
        for i in range(0, len(devices), 100):
            run("notified", sb.table("device_favorites").update(
                {"reference_price": price, "last_notified_at": _iso(now), "last_notified_price": price},
                returning=ReturnMethod.minimal,
            ).eq("wine_id", wine_id).in_("device_id", devices[i:i + 100]))
    # Conditional updates, so a favorite synced after we read the table is handled too.
    for wine_id, price in plan.raise_refs.items():
        run("raised", sb.table("device_favorites").update(
            {"reference_price": price}, returning=ReturnMethod.minimal,
        ).eq("wine_id", wine_id).lt("reference_price", price))
    for wine_id, price in plan.init_refs.items():
        run("initialized", sb.table("device_favorites").update(
            {"reference_price": price}, returning=ReturnMethod.minimal,
        ).eq("wine_id", wine_id).is_("reference_price", "null"))
    return done


def _claim(now: datetime, today: date, force: bool) -> dict:
    """Take the app_state row for this run (compare-and-set on its run_id), so two
    processes (an overlapping Render deploy) never run the job together."""
    sb = get_supabase()
    rows = sb.table("app_state").select("value").eq("key", STATE_KEY).execute().data
    if not rows:
        sb.table("app_state").upsert({"key": STATE_KEY, "value": {"run_id": "init"}},
                                     on_conflict="key", ignore_duplicates=True).execute()
        rows = sb.table("app_state").select("value").eq("key", STATE_KEY).execute().data
    state = (rows[0].get("value") if rows else None) or {}

    if not force and state.get("last_run") == today.isoformat():
        return {"status": "already_done", "last_run": state["last_run"]}
    started = parse_ts(state.get("started_at"))
    if state.get("status") == "running" and started and now - started < RUNNING_STALE:
        return {"status": "busy", "started_at": state.get("started_at")}

    run_id = uuid.uuid4().hex
    new_state = {**state, "status": "running", "run_id": run_id, "started_at": _iso(now)}
    query = sb.table("app_state").update({"value": new_state, "updated_at": _iso(now)}).eq("key", STATE_KEY)
    query = (query.eq("value->>run_id", state["run_id"]) if state.get("run_id")
             else query.is_("value->>run_id", "null"))
    if not query.execute().data:
        return {"status": "busy"}
    return {"status": "claimed", "run_id": run_id, "state": new_state}


def _finish(state: dict, today: date, ok: bool, summary: dict) -> None:
    sb = get_supabase()
    now = datetime.now(timezone.utc)
    value = {**state, "status": "done" if ok else "failed", "finished_at": _iso(now), "summary": summary}
    if ok:
        value["last_run"] = today.isoformat()
    sb.table("app_state").update({"value": value, "updated_at": _iso(now)}).eq(
        "key", STATE_KEY).eq("value->>run_id", state["run_id"]).execute()


# --- the job ----------------------------------------------------------------------------

_job_lock = asyncio.Lock()
_pushed_on: dict[str, date] = {}       # device -> day of its last price push (this process)
_done_date: Optional[date] = None      # day of the last completed run (this process)


def _report(plan: Plan, *, dry_run: bool, today: date, wines: int, age: Optional[float],
            sent: Optional[dict] = None, applied: Optional[Counter] = None) -> dict:
    report = {
        "dry_run": dry_run,
        "date": today.isoformat(),
        "catalogue": {"wines": wines, "age_seconds": round(age) if age is not None else None},
        "favorites": plan.stats["favorites"],
        "pushes": [{
            "device_id": p.device_id, "platform": p.platform, "lang": p.lang,
            "title": p.title, "body": p.body, "data": p.data,
            "wines": [{"id": d.wine_id, "store": d.store, "name": d.name, "from": d.old, "to": d.new}
                      for d in p.drops],
        } for p in plan.pushes],
        "reference_updates": {"raise": len(plan.raise_refs), "initialize": len(plan.init_refs)},
        "skipped": {k: v for k, v in plan.stats.items() if k != "favorites"},
    }
    if sent is not None:
        report["sent"] = {k: v for k, v in sent.items() if k != "delivered"}
    if applied is not None:
        report["applied"] = dict(applied)
    return report


async def _execute(*, dry_run: bool, now: datetime, today: date) -> dict:
    wines, last_update = await prices.current_catalogue(wait_fresh=not dry_run, timeout=CATALOGUE_WAIT)
    if not wines:
        raise JobError("the wine catalogue is empty")
    age = (datetime.now(timezone.utc).timestamp() - last_update) if last_update else None
    if not dry_run and (age is None or age > MAX_CATALOGUE_AGE):
        raise JobError(f"the wine catalogue is stale ({age and round(age)} s old)")

    favorites, tokens = await asyncio.to_thread(_load)
    notified = devices_notified_on(favorites, today) | {d for d, day in _pushed_on.items() if day == today}
    plan = plan_price_drops(favorites, tokens, {w.id: w for w in wines}, notified)
    if dry_run:
        return _report(plan, dry_run=True, today=today, wines=len(wines), age=age)

    sent = await asyncio.to_thread(send_push_to_devices, [
        {"device_id": p.device_id, "fcm_token": p.fcm_token, "title": p.title, "body": p.body, "data": p.data}
        for p in plan.pushes
    ])
    delivered = set(sent.get("delivered") or [])
    for device_id in delivered:
        _pushed_on[device_id] = today
    applied = await asyncio.to_thread(_apply, plan, delivered, now)
    report = _report(plan, dry_run=False, today=today, wines=len(wines), age=age, sent=sent, applied=applied)
    logger.info(f"Price-drop job {today}: {len(plan.pushes)} pushes planned, {len(delivered)} delivered, "
                f"refs raised for {len(plan.raise_refs)} wines, skipped {report['skipped']}")
    if plan.pushes and not delivered:
        raise JobError(f"no price push was delivered ({report['sent']})")
    return report


async def run_price_drop_job(*, dry_run: bool, force: bool = False, now: Optional[datetime] = None) -> dict:
    """Run the daily job. dry_run: compute and report only, nothing is sent or written.
    Otherwise at most one run per Madrid day (force=True skips that check, not the
    one-push-per-device-per-day rule). Returns a report, or {"status": "busy" |
    "already_done"} when it did not run. Raises JobError / Supabase errors on failure."""
    global _done_date
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(MADRID).date()
    if dry_run:
        return await _execute(dry_run=True, now=now, today=today)
    if _job_lock.locked():
        return {"status": "busy"}
    async with _job_lock:
        claim = await asyncio.to_thread(_claim, now, today, force)
        if claim["status"] != "claimed":
            if claim["status"] == "already_done":
                _done_date = today
            return claim
        try:
            report = await _execute(dry_run=False, now=now, today=today)
        except Exception as e:
            try:
                await asyncio.to_thread(_finish, claim["state"], today, False,
                                        {"error": f"{type(e).__name__}: {e}"})
            except Exception as e2:
                logger.error(f"Price-drop job: could not record the failure: {e2}")
            raise
        _done_date = today
        summary = {"pushes": len(report["pushes"]), "sent": report.get("sent"), "skipped": report["skipped"]}
        try:
            await asyncio.to_thread(_finish, claim["state"], today, True, summary)
        except Exception as e:
            # Pushes are out and marked per device; only the day marker is missing.
            logger.error(f"Price-drop job: could not record the completed run: {e}")
        return report


# --- scheduler ----------------------------------------------------------------------------

_scheduler_task: Optional[asyncio.Task] = None


def in_run_window(now: datetime) -> bool:
    return RUN_FROM_HOUR <= now.astimezone(MADRID).hour < RUN_UNTIL_HOUR


async def scheduler_tick(now: Optional[datetime] = None) -> Optional[dict]:
    """One scheduler check: run the job if it's run time and today's run isn't done."""
    now = now or datetime.now(timezone.utc)
    if not in_run_window(now) or _done_date == now.astimezone(MADRID).date():
        return None
    return await run_price_drop_job(dry_run=False, now=now)


async def _scheduler_loop() -> None:
    while True:
        try:
            await scheduler_tick()
        except Exception as e:
            logger.error(f"Price-drop job failed, retrying in {CHECK_EVERY // 60} min: "
                         f"{type(e).__name__}: {e}")
        await asyncio.sleep(CHECK_EVERY)


def start_price_drop_scheduler() -> None:
    """Hook for main's startup. PRICE_DROP_JOB=off disables it (e.g. local runs)."""
    global _scheduler_task
    if os.environ.get("PRICE_DROP_JOB", "on").strip().lower() in ("off", "0", "false", "no"):
        logger.info("Price-drop job disabled by PRICE_DROP_JOB")
        return
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.get_running_loop().create_task(_scheduler_loop())
        logger.info(f"Price-drop job scheduled daily after {RUN_FROM_HOUR}:00 Europe/Madrid")


# --- admin trigger ------------------------------------------------------------------------

admin_router = APIRouter(prefix="/admin", tags=["admin"])


@admin_router.post("/jobs/price-drops")
async def trigger_price_drops(
    dry_run: bool = Query(True, description="true: only show who would get which push"),
    user=Depends(require_admin),
):
    """Run the price-drop job now. dry_run (the default) sends and writes nothing.
    A real run still sends at most one price push per device per day."""
    try:
        result = await run_price_drop_job(dry_run=dry_run, force=True)
    except Exception as e:
        logger.error(f"Price-drop job ({'dry run' if dry_run else 'admin run'}) failed: {e}")
        raise HTTPException(status_code=502, detail=f"Price-drop job failed: {type(e).__name__}: {e}")
    if result.get("status") == "busy":
        raise HTTPException(status_code=409, detail="The price-drop job is already running")
    return result
