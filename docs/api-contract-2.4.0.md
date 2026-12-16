# Pomogaika 2.4.0 — API contract

Base URL: https://pomogaika-api.onrender.com
Everything below is public (no auth), JSON in/out, deployed BEFORE the apps ship,
and backwards compatible: apps 2.3.x keep working unchanged.
`lang` is always one of `ru | uk | be | en | es`. The backend never returns mock data.
Errors: `{"detail": "..."}` with 413 / 422 / 429 / 502, as in 2.3.0.

Wine objects are the existing `WineResponse` (same fields as `/search`):
`id, name, brand, price, price_per_liter, store, url, image_url, ean, region,
wine_type, discount_price, discount_percent` (+ `match_score`, `expert_note` where
they already appear). `price` is the regular price; `discount_price` the current
promo price when there is one; what the user pays = `discount_price ?? price`.

---

## 1. Stores

- **New:** `hiperber`. **Removed:** `dia` (dia.es blocks automated access).
  Alcampo was planned but its search API is behind AWS WAF, which blocks clients that
  don't pose as a browser; it is not in 2.4 (parser kept, unregistered).
- Store ids in 2.4: `mercadona, consum, masymas, condis, froiz, hiperber`.
- `GET /recommend` and `GET /search` get an optional query param
  **`stores`** = comma-separated store ids the user has enabled.
  - Present (apps ≥ 2.4 always send it): only those stores are returned.
  - Absent (apps 2.3.x): the 2.3.0 set minus DIA — i.e. **never** `hiperber`, so old apps don't get wines they would filter out.
  - Ids are case-insensitive, spaces around commas are fine, a blank value counts as
    absent. Unknown ids (e.g. `dia`) are ignored; if no id is known → **422**.
  - `/search` keeps the old single `store` param: on its own it returns that store;
    together with `stores` it narrows the set.
- App migration: drop `dia` from enabled stores; if nothing is left, enable all.
  Favorites from DIA stay, marked unavailable by `/favorites/sync` (below).

## 2. POST /favorites/sync — price tracking for favorites

Request:
```json
{
  "device_id": "3F2A…",
  "lang": "ru",
  "price_alerts": true,
  "wines": [{"id": "consum_12739", "price_seen": 3.99}]
}
```
- **Full replace**: the server's favorites for this device become exactly `wines`
  (max 300; empty list clears). Idempotent.
- `price_seen`: the price the app shows now (`discount_price ?? price`). Used only
  when the wine is new to the server's list (reference price for alerts).
- `price_alerts`: the Settings toggle «Сообщать о снижении цен» (default true).
- `lang`: also updates the push language for this device.

Response 200:
```json
{"wines": [
  {"id": "consum_12739", "available": true, "price": 5.39, "discount_price": 3.99,
   "discount_percent": 26, "checked_at": "2026-12-17T09:00:00Z"},
  {"id": "dia_123", "available": false, "price": null, "discount_price": null,
   "discount_percent": null, "checked_at": null}
]}
```
- `available: false` = not seen in any store catalogue for 7+ days (or never):
  the app keeps its stored snapshot and shows «Сейчас нет в продаже».
- When to call: on launch, after each favorites change (debounce 2 s), and when
  the toggle changes. Fire-and-forget on failure; never blocks the UI.
- The app stores the returned prices into its saved favorites, so Favorites shows
  current prices (regular struck through when on promo).

## 3. Push «Цена упала»

Sent by the server once a day (≈11:00 Europe/Madrid) to devices with
`price_alerts = true`, via FCM, in the device's `lang`.
- Trigger: current price ≤ 95% of the wine's **reference price** for that device.
  The reference starts at today's catalogue price (`price_seen` only if the wine
  isn't in the catalogue), so updating the app never triggers a burst of pushes;
  it moves **up** when the price rises, and is
  set to the notified price after a push. So each new promo notifies once, a
  price that only stays low does not.
- At most one price push per device per day; several wines → one push.
- FCM `data`:
  - one wine: `{"type": "price_drop", "wine_id": "consum_12739"}`
  - several: `{"type": "price_drop"}`
- App on tap: open Favorites (refresh via `/favorites/sync`); with `wine_id`,
  open that wine's detail. Android must not route this type to the Feed.

## 4. GET /deals — «Скидки недели»

`GET /deals?lang=ru&stores=consum,masymas&limit=40&wine_type=tinto&offset=0`
- `stores`: as in §1 (absent → all 2.4 stores). `wine_type` optional.
  `limit` ≤ 100, default 40; `offset` for paging.
- Wines on promotion now (`discount_price < price`), best discount first, then
  cheaper first. No more than ~30% of one page from a single store, so one
  chain's promo week doesn't fill the list.
- Later (once price history accrues, ~1 week): also wines whose price dropped
  ≥ 5% vs 7 days ago without a promo flag, sent in the same shape (`price` = the
  earlier price, `discount_price` = now). No app change needed.

Response 200:
```json
{"wines": [WineResponse…], "total": 187, "updated_at": "2026-12-17T08:30:00Z"}
```

## 5. POST /scan — bottle photo

Request:
```json
{"device_id": "3F2A…", "lang": "ru", "stores": ["consum", "mercadona"],
 "image": "<base64 JPEG, no data: prefix>"}
```
- App prepares the photo: longest side ≤ 1024 px, JPEG quality ≈ 0.7, EXIF
  orientation applied. Base64 must be ≤ 1.5 MB → else **413**.
- Limits: 20 scans per device per day, 10 per minute per IP → **429**.

Response 200, recognized:
```json
{
  "recognized": true,
  "label": {"producer": "Marqués de Cáceres", "name": "Crianza",
            "wine_type": "tinto", "region": "Rioja", "grape": "Tempranillo",
            "vintage": "2020"},
  "summary": "Классическая риоха: …",
  "matches": [WineResponse…],
  "similar": [WineResponse…]
}
```
- `label`: what was read; any field may be null. `wine_type` ∈ tinto, blanco,
  rosado, cava, espumoso.
- `summary`: 1–2 sentences about the wine in `lang` (style, what to serve with).
- `matches`: the same wine in the enabled stores, best first, ≤ 5 (empty if the
  wine isn't sold there).
- `similar`: when `matches` is empty, ≤ 6 wines of the same type and region (or
  grape) from the enabled stores; otherwise empty.

Response 200, not a wine / unreadable:
```json
{"recognized": false}
```
App shows «Не удалось распознать — сфотографируйте этикетку ближе» with Retry.
- 502: the model failed. The photo is never stored; only counts per device/IP
  are kept for the limits.

## 6. Unchanged

`/recommend`, `/search` (apart from the optional `stores`), `/ask`, `/pairings`,
`/device-token`, articles/events/experts — same contracts as 2.3.0.
