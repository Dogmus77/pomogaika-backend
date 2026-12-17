# Usage analytics, phase 1 — contract (as implemented)

Goal (owner, 2026-12-17): stop guessing. The admin panel gets a dashboard that shows
(1) roughly how many people use the app and (2) what they actually use and ask for.

Phase 1 = backend + admin only, NO app update. Phase 2 (apps 2.5, later) adds
`X-Device-Id` / `X-App-Version` headers and a `POST /events` batch for client-only
actions; phase 1 already reads both headers when present, so phase 2 just fills
more columns.

Owner decisions:
- Own analytics in our Supabase + admin. No Firebase Analytics, no third-party SDK.
- Free texts (sommelier /ask text, /search query) ARE stored, but erased after 90 days.
  Counters stay.
- No IP address is ever stored.
- **Browser requests are not logged at all** (platform `web`: the pomogaika.info live
  demo; the site's privacy policy promises no analytics there).

Code: `usage.py` (middleware, writer, retention, admin endpoints), hooks in
`main.py` (/recommend, /search), `ai_routes.py` (/ask, /pairings, /scan) and
`prices.py` (/deals). Tests: `tests/test_usage.py`. `USAGE_ANALYTICS=off` disables
logging (e.g. local runs).

## 1. Table `public.usage_events` (`migrations/003_usage_events.sql`)

The owner runs it by hand in the Supabase SQL Editor (idempotent). Explicit
`GRANT SELECT, INSERT, UPDATE, DELETE` on the table and `GRANT USAGE, SELECT` on
`usage_events_id_seq` to service_role; RLS enabled with no policies.

| column | type | notes |
|---|---|---|
| id | bigint identity PK | |
| ts | timestamptz not null default now() | when the request arrived |
| kind | text not null | `recommend`, `search`, `ask`, `scan`, `deals`, `pairings` (phase 2 adds client kinds) |
| platform | text not null | `ios` / `android` / `other`, from User-Agent (§2). `web` is never stored |
| app_build | text null | `X-App-Version` header if sent (phase 2), else iOS build from the UA (`Pomogaika/15 CFNetwork/...` → `15`) |
| lang | text null | request `lang` (query param for GET, body for POST) |
| visitor | text null | daily anonymous visitor hash (§2) |
| device_id | text null | always null in phase 1 (the `X-Device-Id` header is ignored until phase 2 and its policy update). /scan's body `device_id` is NOT copied |
| params | jsonb not null default '{}' | kind-specific, §3 |
| text | text null | free text (ask text, search query), max 500 chars; nulled after 90 days |
| result_count | int null | wines returned in the response (recommend/search/deals), dishes (pairings), catalogue matches (scan) |
| status | smallint not null | HTTP status we answered (200, 400, 413, 422, 429, 502, 500 for an unhandled error) |
| latency_ms | int null | until the response was fully sent |

Indexes: `(ts)`, `(kind, ts)`, and `(ts) WHERE text IS NOT NULL` for the retention job.

## 2. Platform, build, visitor

- UA contains `CFNetwork` or `Darwin` → `ios`. The build is the token after the first
  `/` when the first product isn't `CFNetwork`/`Darwin` itself and it looks like a
  version (`[0-9][0-9A-Za-z.-]{0,19}`); the product name may be URL-encoded.
- UA starts with `okhttp` (any case) → `android` (no app version in the UA).
- UA contains `Mozilla` → `web` → **the request is not logged**.
- else `other` (curl, scripts, monitors). Logged, but counted only as `other`
  daily visitors on the dashboard.
- `visitor` = first 16 hex of sha256(daily_salt ‖ client_ip ‖ 0x00 ‖ user_agent). Client
  IP = first entry of `X-Forwarded-For` (Render), like `ai_routes._client_ip`.
  `daily_salt` = 32 random bytes per Madrid calendar day in `app_state`
  (key `usage_salt`, value `{"date": "YYYY-MM-DD", "salt": "<hex>"}`), so a Render
  restart keeps the same salt for the day. When the date changes, a new salt REPLACES
  the old one (compare-and-set on the stored date, so two processes during a deploy
  agree on one salt); yesterday's salt is gone, so hashes can't be linked across days or
  reversed. If Supabase is unreachable, the process uses a local salt for the day
  and stores it once Supabase is back.
- The hash is taken in the request when the day's salt is in memory; otherwise (the
  first seconds after a restart or after midnight) the writer takes it before the
  insert. The IP is never written anywhere.
- Distinct `visitor` per day ≈ daily users (CGNAT undercounts, IP changes overcount;
  the dashboard says "≈"). Distinct visitors over 7/30 days are NOT meaningful (the salt
  rotates): use sums/averages of daily values.

## 3. What each endpoint logs (params jsonb)

Only these six endpoints, never /health, /version, /, /admin/*, /debug/* or anything
else. Logged after the response has been sent, including errors. A pure ASGI
middleware records method/path/status/latency and the GET query params; the handlers
add what only they know (`usage.note(request, ...)`). Logging never changes or delays a
response: events are appended to an in-memory queue; a background task writes them
every 10 s (sooner at 50 waiting) in inserts of up to 500 rows. On a Supabase error or
a missing table, the unwritten events go back to the queue (max 5000, oldest dropped),
writes pause 30 s doubling up to 10 min, and a warning is logged at most once per
10 min. At shutdown (deploys) the queue is flushed (5 s max).

String values are whitespace-collapsed and cut to 100 chars; `stores` is a list of
lower-cased ids as sent (unknown ids included), max 12.

- `recommend` (GET /recommend): `dish` (raw string), `cooking_method`, `meal_time`,
  `cuisine`, `min_price`, `max_price`, `stores` (list; absent for 2.3 apps), any
  `party_*` query param (none are sent today), `total` (matches before the limit).
  result_count = wines returned. Note: /recommend doesn't accept comma-separated
  dishes (400); the aggregation splits on commas anyway.
- `search` (GET /search): `wine_type`, `region`, `min_price`, `max_price`, `store`,
  `stores`, `total`, `flow`; result_count = wines returned.
  - `flow: "search"` (min_price absent or 0 — the Search tab always sends 0): text =
    `query` lower-cased and trimmed (null if empty).
  - `flow: "party"` (min_price > 0): the apps' party mode, which runs 1–5 parallel
    /search requests per pick with the quiz budget (min ≥ 2 €) — by wine type, or for
    semi-sweet with app-made queries (`semidulce`, `moscatel`, `dulce`, `semi`). Those
    queries aren't the user's words: they go to `params.party_query`, `text` stays null.
- `ask` (POST /ask): text = the user's text; lang; after the model answered:
  `understood` (bool), `mode` (`pairing`/`party`, null when not understood) and the
  normalized params returned to the app (`meal_time`, `dishes`, `cooking_method`,
  `cuisine`, `party_wine_preference`, `party_occasion`, `min_price`, `max_price`).
  A 502 (model failed) or 429 has the text but no `understood`.
- `scan` (POST /scan): lang, `stores`, `quota_left` (device scans left today),
  `recognized` (bool), `matched` (count of catalogue matches), `similar` (count).
  result_count = matches. Never the image, never the body's device_id.
- `deals` (GET /deals): `wine_type`, `offset`, `limit`, `stores`, `total`;
  result_count = wines on the page.
- `pairings` (POST /pairings): lang, `wine_id`, `cached` (bool); result_count = dishes.

## 4. Retention

Once per Madrid day per process (the writer loop; also right after each deploy):
`UPDATE usage_events SET text = NULL WHERE ts < now() - interval '90 days' AND text IS
NOT NULL`. Rows are kept. A failure is retried the next day (the update is cumulative).

## 5. Admin API (`Depends(require_admin)`)

### `GET /admin/analytics?days=30`

`days` 1..365, default 30; Madrid calendar days, today included. 503 with a hint to
run migration 003 if `usage_events` can't be read.

```json
{
  "range": {"from": "2026-11-18", "to": "2026-12-17", "days": 30, "tz": "Europe/Madrid"},
  "collecting_since": "2026-12-18",
  "daily": [
    {"date": "2026-12-17",
     "visitors": {"ios": 12, "android": 5, "other": 1},
     "events": {"recommend": 20, "search": 9, "ask": 3, "scan": 2, "deals": 4, "pairings": 6}}
  ],
  "totals": {
    "events": {"recommend": 400, "search": 120, "ask": 50, "scan": 20, "deals": 60, "pairings": 30},
    "avg_daily_visitors": {"ios": 10.2, "android": 4.1, "other": 0.3},
    "avg_days": 29
  },
  "errors": {"by_kind": {"recommend": 0, "search": 0, "ask": 4, "scan": 1, "deals": 0, "pairings": 0},
             "by_status": {"429": 3, "502": 2}},
  "devices": {
    "push_tokens": {"ios": 103, "android": 106},
    "active_push_tokens": {"1d": {"ios": 3, "android": 6}, "7d": {"ios": 9, "android": 20}, "30d": {"ios": 30, "android": 50}},
    "favorites_devices": 14,
    "note": "Android registers its push token on every launch; iOS only with push permission. Favorites sync (apps 2.4+) also refreshes it."
  },
  "recommend": {
    "dish": [["fish", 120], ["meat", 80]],
    "cooking_method": [["grilled", 50]], "meal_time": [["dinner", 70]], "cuisine": [["spanish", 60]],
    "budget": [["2-6", 40], ["6-15", 120], ["15-30", 20], ["30+", 5]],
    "stores": [["mercadona", 300], ["consum", 250]],
    "zero_results": 3
  },
  "lang": [["ru", 500], ["es", 80]],
  "app_builds": {"ios": [["15", 40], ["12", 200]], "android": []},
  "search": {"total": 120, "with_text": 90,
             "top": [["rioja", 12]], "zero_results": [["albariño", 4]], "wine_type": [["tinto", 20]]},
  "ask": {"total": 50, "understood": 44, "modes": [["pairing", 30], ["party", 14]]},
  "scan": {"total": 20, "recognized": 17, "matched": 11},
  "deals": {"views": 60, "pages": 75, "wine_type": [["all", 40], ["tinto", 20]]},
  "pairings": {"total": 30, "cached": 12},
  "party": {"requests": 45, "filters": [["tinto", 20], ["cava", 10], ["semidulce", 3]]}
}
```

Rules:
- Only `platform in (ios, android)` count, except `daily[].visitors.other`
  (scripts/monitors, shown separately). There is no `web` anywhere.
- `daily` has one entry per day of the range, oldest first, zeros included.
  `visitors` = distinct visitor hashes that day (any status).
- Everything else counts **answered requests (status 2xx)**: `daily[].events`,
  `totals.events`, the feature blocks and `lang`. Failed requests (4xx/5xx) are only in
  `errors` (`by_status` keys are strings).
- `collecting_since`: Madrid date of the oldest event in the table (null = no events
  yet → empty state).
- `totals.avg_daily_visitors`: mean of the daily values over whole days from
  `collecting_since` (or the range start, whichever is later) to yesterday; `avg_days`
  is how many days that is. If collection started today, today's value (avg_days 1);
  no events: 0 and avg_days 0. Today is in `daily` (last entry).
- Top lists: `[[value, count], ...]`, count desc then value asc, max 30.
- `recommend.dish` splits a comma-separated `dish`; `cooking_method` / `meal_time` /
  `cuisine` count only values that were sent. `budget` buckets by `max_price`:
  ≤6 `2-6`, ≤15 `6-15`, ≤30 `15-30`, else `30+` (fixed order, zeros included).
  `stores` counts each enabled store per request (2.4 apps only). `zero_results` =
  recommend requests that returned no wine.
- `lang`: answered app requests per `lang` (the apps' /search sends no lang, so
  searches are not in it).
- `app_builds`: per build, **visitor-days** (distinct visitor per day, summed), not
  requests. Android has no build until phase 2.
- `search` (and `events.search`) = Search-tab searches only (`flow` != `party`).
  `top` / `zero_results`: by normalized query text; `with_text` = searches with a
  query; `wine_type` counts searches by type filter.
- `party`: party-mode /search requests (answered), apart from searches. One party pick
  is 1–5 requests (surprise = 5 wine types, sparkling = 2, semi-sweet = 4 queries), so
  this is not a count of picks. `filters` = wine type, or the app-made query. Not in
  `daily[].events` / `totals.events`.
- `ask.understood` = answered asks the model understood; `modes` among those
  (`pairing` / `party`).
- `scan.recognized` = label read; `matched` = scans with ≥1 catalogue match.
- `deals.views` = first-page loads (offset 0); `pages` = all page loads;
  `wine_type` per view, `all` = no filter.
- `pairings.cached` = answered from the server's cache.
- `devices`: from `device_tokens` (platform, updated_at) and `device_favorites`
  (distinct device_id). `active_push_tokens` windows are rolling (`updated_at` within
  the last 24 h / 7 / 30 days). A part that can't be read is null.
- Aggregated in Python from paginated selects (`usage_events` 1000 rows per request),
  in a worker thread.

### `GET /admin/analytics/texts?kind=ask|search&days=30&limit=100&offset=0`

`limit` 1..500 (default 100), `offset` ≥ 0, `days` 1..365. Optional
`platform=ios|android|other`; default ios + android. Newest first; only rows that still
have a text (older than 90 days are erased).

```json
{"items": [{"ts": "2026-12-17T10:00:00.123+00:00", "platform": "ios", "lang": "ru",
            "text": "рыба на гриле до 10 евро", "understood": true}],
 "total": 57}
```

`kind=ask` items carry `understood` (true/false, null when the model failed);
`kind=search` items carry `result_count`. `total` = all matching texts (for paging).

## 6. Admin UI (pomogaika-admin, Vue 3 + Vite, no new dependencies)

New page «Аналитика» (route `/analytics`, adminOnly, first item in the nav, Russian UI
like the rest of the admin). Period switch 7 / 30 / 90 days. Blocks:
1. Cards: ≈ users per day (iOS / Android, average over the period + today), push
   devices active 1/7/30 d, devices with favorites. Each card has a one-line hint on
   what the number means and its limits.
2. Daily chart: visitors by platform (simple inline SVG bars/lines, no chart library).
3. What people use: events per kind over the period + share bars.
4. Quiz: dish, cooking method, meal time, cuisine, budget buckets, stores, languages —
   horizontal bar lists.
5. «Спросить сомелье»: understood %, modes, table of latest texts (paged).
6. Search: top queries and "searched, found nothing" list; latest texts.
7. Bottle photo: total, recognized %, found in catalogue %. Deals: views by type.
8. iOS builds in use.
Empty state when there are no events yet (`collecting_since` is null).

## Changes from the first draft of this contract

- `web` requests are not logged at all (privacy, lead's decision): `daily[].visitors`
  and `totals.avg_daily_visitors` have `ios`, `android`, `other`.
- `ask.modes` values are the real ones, `pairing` / `party` (the draft's example said
  `normal`).
- Feature counters count only answered (2xx) requests; failures go to the new
  `errors` block.
- The apps' party mode calls /search (1–5 requests per pick, app-made queries):
  those requests are tagged `flow: "party"`, keep no `text`, and are counted in a new
  `party` block instead of `search` / `events.search`.
- Added (additive): `collecting_since`, `totals.avg_days`, `errors`, `search.total`,
  `search.with_text`, `search.wine_type`, `deals.pages`, `pairings.cached`, `party`,
  `app_builds.android` (always present), optional `platform` on the texts endpoint.
- `app_builds` counts visitor-days, `deals.views` counts first pages only.
