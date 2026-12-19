"""
Price tracking for 2.4.0 (contract: docs/api-contract-2.4.0.md, sections 2 and 4).

- Catalogue snapshot: after every catalogue refresh the wines go to Supabase in the
  background. `catalog_prices` holds each wine's latest price; `price_history` gets a
  row only when a wine's effective price (discount_price ?? price) changes.
- POST /favorites/sync: the app's favorites for one device, fully replaced; answers
  with each wine's current price from `catalog_prices`.
- GET /deals: wines on promotion now, from the in-memory catalogue.

The daily price-drop push lives in price_alerts.py.

main.py wires this module in with three hooks: bind_catalogue() once at import,
schedule_snapshot(fresh) after each successful refresh, and include_router(router).
"""

import asyncio
import logging
import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from postgrest.types import ReturnMethod
from pydantic import BaseModel, Field, field_validator

import usage
from ai_routes import _check_rate
from supabase_client import get_supabase, reset_supabase

logger = logging.getLogger(__name__)

router = APIRouter(tags=["prices"])

Lang = Literal["ru", "uk", "be", "en", "es"]

# Store ids in 2.4 (contract section 1). /deals without `stores` covers all of them.
STORES_2_4 = ("mercadona", "consum", "masymas", "condis", "froiz", "hiperber")  # Alcampo: blocked by AWS WAF, not in 2.4

AVAILABLE_FOR = timedelta(days=7)     # /favorites/sync: unseen this long = not on sale
SNAPSHOT_BATCH = 500                  # rows per Supabase request
PAGE = 1000                           # PostgREST's default max rows per select

# A cut bigger than this is treated as a parser error, not a promotion: it is left out
# of /deals and never triggers a price-drop push. 2x1 (50%) is the deepest real
# supermarket promo seen so far.
IMPLAUSIBLE_DISCOUNT = 0.70


def effective_price(price: Optional[float], discount_price: Optional[float]) -> Optional[float]:
    """What the shopper pays, the way the apps compute it: discount_price ?? price."""
    if discount_price is not None and discount_price > 0:
        return round(float(discount_price), 2)
    if price is not None and price > 0:
        return round(float(price), 2)
    return None


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: Any) -> Optional[datetime]:
    """A timestamptz from PostgREST ('2026-12-17T09:00:00.123+00:00') as aware UTC."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def select_all(build: Callable[[], Any]) -> list[dict]:
    """Every row of a select, paging past PostgREST's 1000-row limit.
    `build` returns a fresh, ordered select query (stable paging needs an order)."""
    rows: list[dict] = []
    while True:
        batch = build().range(len(rows), len(rows) + PAGE - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < PAGE:
            return rows


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# --- catalogue binding ------------------------------------------------------------
# main.py owns the cache; it hands it over here instead of us importing main
# (which imports this module).

@dataclass
class _Catalogue:
    get_wines: Callable[[], Awaitable[list]]
    wine_cache: dict
    cache_ready: asyncio.Event


_catalogue: Optional[_Catalogue] = None


def bind_catalogue(get_wines: Callable[[], Awaitable[list]], wine_cache: dict,
                   cache_ready: asyncio.Event) -> None:
    global _catalogue
    _catalogue = _Catalogue(get_wines, wine_cache, cache_ready)


async def current_catalogue(wait_fresh: bool = False, timeout: float = 90) -> tuple[list, Optional[float]]:
    """(wines, last_update epoch seconds). With wait_fresh, a stale catalogue is
    refreshed first and we wait for that refresh (the daily push must not quote
    yesterday's prices)."""
    if _catalogue is None:
        raise RuntimeError("catalogue not bound: main.py must call prices.bind_catalogue()")
    try:
        await asyncio.wait_for(_catalogue.cache_ready.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    wines = await _catalogue.get_wines()          # schedules a refresh when stale
    if wait_fresh:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while _catalogue.wine_cache.get("is_loading") and loop.time() < deadline:
            await asyncio.sleep(2)
        wines = _catalogue.wine_cache.get("wines") or wines
    return wines, _catalogue.wine_cache.get("last_update")


# --- catalogue snapshot -------------------------------------------------------------

_last_effective: Optional[dict[str, float]] = None   # wine id -> last recorded effective price
_snapshot_pending: Optional[list] = None
_snapshot_task: Optional[asyncio.Task] = None


def _catalog_row(w: Any, now_iso: str) -> Optional[dict]:
    price = getattr(w, "price", None)
    eff = effective_price(price, getattr(w, "discount_price", None))
    wine_id = getattr(w, "id", None)
    if not wine_id or eff is None or price is None or price <= 0:
        return None
    dp = getattr(w, "discount_price", None)
    return {
        "id": wine_id,
        "store": getattr(w, "store", "") or "",
        "name": getattr(w, "name", "") or "",
        "brand": getattr(w, "brand", None),
        "image_url": getattr(w, "image_url", None),
        "url": getattr(w, "url", None),
        "wine_type": getattr(w, "wine_type", None),
        "region": getattr(w, "region", None),
        "price": round(float(price), 2),
        "discount_price": round(float(dp), 2) if dp is not None else None,
        "discount_percent": getattr(w, "discount_percent", None),
        "effective_price": eff,
        "last_seen_at": now_iso,
    }


def write_snapshot(wines: list, now: Optional[datetime] = None) -> dict:
    """Blocking: record the catalogue in Supabase. Raises on a Supabase error; the
    caller logs it. History rows go first and the in-memory "last price" only moves
    for rows that were written, so a failed run is simply redone next refresh."""
    global _last_effective
    now = now or datetime.now(timezone.utc)
    now_iso = _iso(now)
    rows, seen = [], set()
    for w in wines:
        row = _catalog_row(w, now_iso)
        if row and row["id"] not in seen:
            seen.add(row["id"])
            rows.append(row)
    if not rows:
        return {"wines": 0, "history": 0}

    sb = get_supabase()
    if _last_effective is None:
        # Loaded once per process. catalog_prices.effective_price is the price of the
        # last history row written for that wine.
        loaded = select_all(lambda: sb.table("catalog_prices").select("id, effective_price").order("id"))
        _last_effective = {r["id"]: round(float(r["effective_price"]), 2)
                           for r in loaded if r.get("effective_price") is not None}

    changed = [r for r in rows if _last_effective.get(r["id"]) != r["effective_price"]]
    for chunk in _chunks(changed, SNAPSHOT_BATCH):
        sb.table("price_history").insert([
            {"wine_id": r["id"], "effective_price": r["effective_price"],
             "regular_price": r["price"], "seen_at": now_iso}
            for r in chunk
        ], returning=ReturnMethod.minimal).execute()
        for r in chunk:
            _last_effective[r["id"]] = r["effective_price"]

    for chunk in _chunks(rows, SNAPSHOT_BATCH):
        sb.table("catalog_prices").upsert(chunk, on_conflict="id",
                                          returning=ReturnMethod.minimal).execute()
    return {"wines": len(rows), "history": len(changed)}


def schedule_snapshot(wines: list) -> None:
    """Hook for main._refresh_wines: record `wines` (the freshly fetched ones) in the
    background. Returns at once and never raises. If a snapshot is still running, the
    newest list waits for it; older pending lists are dropped."""
    global _snapshot_pending, _snapshot_task
    try:
        if not wines:
            return
        _snapshot_pending = list(wines)
        if _snapshot_task is None or _snapshot_task.done():
            _snapshot_task = asyncio.get_running_loop().create_task(_drain_snapshots())
    except Exception as e:
        logger.error(f"Price snapshot not scheduled: {type(e).__name__}: {e}")


async def _drain_snapshots() -> None:
    global _snapshot_pending
    while _snapshot_pending is not None:
        wines, _snapshot_pending = _snapshot_pending, None
        try:
            stats = await asyncio.to_thread(write_snapshot, wines)
            logger.info(f"Price snapshot: {stats['wines']} wines, {stats['history']} price changes")
        except Exception as e:
            logger.warning(f"Price snapshot failed (will retry on the next refresh): "
                           f"{type(e).__name__}: {e}")


# --- POST /favorites/sync -------------------------------------------------------------

MAX_FAVORITES = 300


class FavoriteWine(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    # The price the app shows now; only used when the wine is new to the server's list.
    price_seen: Optional[float] = Field(default=None, ge=0, le=10000, allow_inf_nan=False)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("id must not be blank")
        return v


class FavoritesSyncRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=100)
    lang: Optional[Lang] = None              # also the push language of this device
    price_alerts: Optional[bool] = None      # Settings toggle; absent = leave as is
    wines: list[FavoriteWine] = Field(max_length=MAX_FAVORITES)

    @field_validator("device_id")
    @classmethod
    def _strip_device(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 8:
            raise ValueError("device_id must be 8..100 characters")
        return v


def _price_entry(wine_id: str, row: Optional[dict], now: datetime) -> dict:
    seen = parse_ts(row.get("last_seen_at")) if row else None
    if not row or not seen or now - seen > AVAILABLE_FOR:
        return {"id": wine_id, "available": False, "price": None, "discount_price": None,
                "discount_percent": None, "checked_at": None}
    return {
        "id": wine_id,
        "available": True,
        "price": row.get("price"),
        "discount_price": row.get("discount_price"),
        "discount_percent": row.get("discount_percent"),
        "checked_at": _iso(seen),
    }


def sync_favorites(req: FavoritesSyncRequest, now: Optional[datetime] = None) -> dict:
    """Blocking. Makes the server's favorites for req.device_id exactly req.wines and
    returns the current prices. Safe to repeat (the endpoint retries it once)."""
    now = now or datetime.now(timezone.utc)
    sb = get_supabase()
    device = req.device_id

    wanted: dict[str, Optional[float]] = {}
    for w in req.wines:                       # first occurrence wins
        wanted.setdefault(w.id, w.price_seen)
    ids = list(wanted)

    catalog: dict[str, dict] = {}
    for chunk in _chunks(ids, 100):
        for row in sb.table("catalog_prices").select(
                "id, price, discount_price, discount_percent, effective_price, last_seen_at"
        ).in_("id", chunk).execute().data or []:
            catalog[row["id"]] = row

    existing = {r["wine_id"] for r in sb.table("device_favorites").select("wine_id")
                .eq("device_id", device).execute().data or []}

    new_rows = []
    for wine_id in ids:
        if wine_id in existing:
            continue                          # keeps its reference price
        # Reference = today's price when the catalogue knows the wine, else what the app
        # shows. Not the app's price alone: favorites saved months ago carry a stale
        # snapshot, and a wine on promo today would then push to everyone the day after
        # they update (owner: no burst on release day).
        ref = (catalog.get(wine_id) or {}).get("effective_price")
        if ref is None:
            ref = wanted[wine_id]
        new_rows.append({"device_id": device, "wine_id": wine_id,
                         "reference_price": round(ref, 2) if ref is not None else None,
                         "added_at": _iso(now)})
    for chunk in _chunks(new_rows, SNAPSHOT_BATCH):
        # ignore_duplicates: two overlapping syncs must not reset a reference price
        sb.table("device_favorites").upsert(chunk, on_conflict="device_id,wine_id",
                                            ignore_duplicates=True).execute()

    removed = sorted(existing - set(ids))
    if not ids:
        if existing:
            sb.table("device_favorites").delete().eq("device_id", device).execute()
    else:
        for chunk in _chunks(removed, 100):
            sb.table("device_favorites").delete().eq("device_id", device).in_("wine_id", chunk).execute()

    settings = {k: v for k, v in (("language", req.lang), ("price_alerts", req.price_alerts))
                if v is not None}
    if settings:
        try:
            # Updates the row only if the device has registered a push token.
            sb.table("device_tokens").update(settings).eq("device_id", device).execute()
        except Exception as e:
            # The favorites themselves are saved; the app re-sends this on every launch.
            logger.error(f"favorites/sync: device settings not saved for {device[:8]}: {e}")

    logger.info(f"favorites/sync {device[:8]}: {len(ids)} wines "
                f"(+{len(new_rows)} -{len(removed)})")
    return {"wines": [_price_entry(i, catalog.get(i), now) for i in ids]}


@router.post("/favorites/sync")
async def favorites_sync(req: FavoritesSyncRequest, request: Request):
    _check_rate(request, "favorites", limit=30)
    try:
        return await asyncio.to_thread(sync_favorites, req)
    except Exception as e:
        logger.warning(f"favorites/sync failed ({type(e).__name__}: {e}), retrying with a new client")
        reset_supabase()
    try:
        return await asyncio.to_thread(sync_favorites, req)
    except Exception as e:
        logger.error(f"favorites/sync failed twice: {type(e).__name__}: {e}")
        raise HTTPException(status_code=502, detail="Could not sync favorites, try again later")


# --- GET /deals -----------------------------------------------------------------------

DEALS_STORE_SHARE = 0.30     # at most ~30% of one page from a single store


def parse_stores(param: Optional[str], default: tuple = STORES_2_4) -> set[str]:
    """`stores` query param -> set of store ids. Absent or empty -> `default`.
    Ids outside 2.4 (e.g. dia) are dropped."""
    if param is None or not param.strip():
        return set(default)
    return {s.strip().lower() for s in param.split(",") if s.strip()} & set(STORES_2_4)


def _discount_ratio(w: Any) -> float:
    return (w.price - w.discount_price) / w.price


def _deal_key(w: Any) -> tuple:
    # best discount first, then cheaper first, then id for a stable order
    return (-round(_discount_ratio(w), 4), w.discount_price, w.id)


def promo_deals(wines: list) -> list:
    """Wines on promotion now (discount_price < price), skipping implausible cuts."""
    out, implausible = [], 0
    for w in wines:
        if not (w.discount_price and w.price and 0 < w.discount_price < w.price):
            continue
        if _discount_ratio(w) > IMPLAUSIBLE_DISCOUNT:
            implausible += 1
            continue
        out.append(w)
    if implausible:
        logger.warning(f"/deals: skipped {implausible} wines with a discount over "
                       f"{IMPLAUSIBLE_DISCOUNT:.0%} (probably a parser error)")
    return out


async def history_drops(wines: list) -> list:
    """HOOK, not enabled yet (contract section 4, "Later"): wines without a promo flag
    whose effective price dropped >= 5% vs 7 days ago, from `price_history`, returned
    as copies with price = the earlier price and discount_price = the current one, so
    they rank alongside promos. Needs ~1 week of history after the 2.4 deploy."""
    return []


def cap_per_store(items: list, limit: int, offset: int, share: float = DEALS_STORE_SHARE) -> list:
    """The page [offset, offset+limit) of `items` (already sorted best first), laid out
    so that no store fills more than `share` of a page while other stores still have
    wines left. Pages are cut with the same `limit`, so paging stays consistent."""
    cap = max(1, math.ceil(limit * share))
    remaining = list(items)
    out: list = []
    while remaining and len(out) < offset + limit:
        page, rest, per_store = [], [], Counter()
        for w in remaining:
            if len(page) < limit and per_store[w.store] < cap:
                page.append(w)
                per_store[w.store] += 1
            else:
                rest.append(w)
        if len(page) < limit:
            # Only capped stores are left (or one store was asked for): fill up anyway.
            fill = rest[:limit - len(page)]
            page.extend(fill)
            rest = rest[len(fill):]
        page.sort(key=_deal_key)
        out.extend(page)
        remaining = rest
    return out[offset:offset + limit]


@router.get("/deals")
async def deals(
    request: Request,
    lang: str = Query("ru", description="ru, uk, be, en, es (wine fields are not localized)"),
    stores: Optional[str] = Query(None, description="comma-separated store ids; absent = all 2.4 stores"),
    wine_type: Optional[str] = Query(None, description="tinto, blanco, rosado, cava, espumoso"),
    limit: int = Query(40, description="page size, at most 100"),
    offset: int = Query(0, description="paging offset"),
):
    """«Скидки недели»: wines on promotion now, best discount first, no store taking
    more than ~30% of a page."""
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    wines, last_update = await current_catalogue()

    wanted = parse_stores(stores)
    pool = [w for w in wines if w.store in wanted and (not wine_type or w.wine_type == wine_type)]
    items = promo_deals(pool)
    promo_ids = {w.id for w in items}
    items += [w for w in await history_drops(pool) if w.id not in promo_ids]
    items.sort(key=_deal_key)

    page = [
        w if w.discount_percent is not None
        else w.model_copy(update={"discount_percent": round(_discount_ratio(w) * 100)})
        for w in cap_per_store(items, limit, offset)
    ]
    usage.note(request, result_count=len(page), params={"total": len(items)})
    return {
        "wines": page,
        "total": len(items),
        "updated_at": _iso(datetime.fromtimestamp(last_update, timezone.utc)) if last_update else None,
    }
