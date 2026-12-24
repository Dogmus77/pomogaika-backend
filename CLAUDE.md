# CLAUDE.md — Pomogaika Backend

## What is this

Python/FastAPI backend for Pomogaika wine recommendation app. Parses real-time wine data from 6 Spanish supermarket chains (Mercadona, Consum, Masymas, Condis, Froiz, Hiperber) and provides AI sommelier recommendations. DIA was removed in 2.4 (dia.es blocks automated access).

**Production URL:** https://pomogaika-api.onrender.com
**Privacy policy:** https://pomogaika.info/privacy-policy.html
**Contact:** info@pomogaika.es

## Quick Start

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

## File Structure

| File | Purpose |
|---|---|
| `main.py` | FastAPI server — endpoints, caching, wine fetching, localized expert notes |
| `sommelier.py` | Sommelier engine — pairing matrix (dish + cooking + cuisine → wine style/grapes/regions) |
| `usage.py` | Usage analytics: middleware logging /recommend, /search, /ask, /scan, /deals, /pairings to `usage_events`, batch writer, 90-day text retention, `/admin/analytics` (contract: `docs/analytics-contract.md`) |
| `article_writer.py` | Николай's articles: topic calendar + everyday situations, prompt rules, bottles from the live catalogue as `{{W07}}` tags, reply checks with retries |
| `article_autopilot.py` | Weekly article that comes out by itself (off by default): draft → e-mail → publish + push; state in `app_state`; `/admin/autopilot` |
| `proofread.py` | Words in letters of the wrong alphabet ("patrebны"): `fix_texts()` for every new translation and article, hourly `check_all()` for articles, events and expert bios; corrections in `app_state` (`proofread`) |
| `mailer.py` | Plain-text e-mail over SMTP |
| `wine_parser.py` | Store parsers: ConsumParser, MercadonaParser, MasymasParser (+ HiperberParser, same Aktios platform), CondisParser, FroizParser, AlcampoParser (not registered), WineAggregator |
| `render.yaml` | Render.com blueprint (Frankfurt, Python 3.11). Its `plan: free` is stale: the live service is on a paid plan set in the dashboard |
| `requirements.txt` | fastapi, uvicorn, requests, pydantic, httpx |
| `Procfile` | `uvicorn main:app` for Render |

## API Endpoints

| Endpoint | Purpose | Key Params |
|---|---|---|
| `GET /recommend` | AI sommelier recommendations | `dish`, `cooking_method`, `meal_time`, `cuisine`, `min_price`, `max_price`, `lang`, `limit` (default 80), `stores` |
| `GET /search` | Wine catalog search | `query`, `wine_type`, `min_price`, `max_price`, `store`, `stores`, `limit` (default 80) |
| `GET /stores` | List supported stores | — |
| `GET /health` | Health check + cache stats | — |
| `GET /debug/store/{name}` | Debug individual store parser (admin JWT) | — |
| `GET/PUT /admin/autopilot`, `POST /admin/autopilot/{skip,approve,rewrite}`, `PUT /admin/autopilot/push` | Weekly article settings and this week's draft (admin JWT) | — |
| `POST /admin/articles/generate` | Draft an article now (admin JWT) | body `{"topic": "..."}`, optional |
| `GET /admin/analytics`, `/admin/analytics/texts` | Usage dashboard (admin JWT) | `days`; texts: `kind=ask\|search`, `limit`, `offset` |

Articles: the code picks the topic (`article_writer.pick_topic`), the model only writes.
New occasions and situations go into `OCCASIONS` / `EVERYDAY`; an occasion's window is
the days when *publishing* is still useful. The model may not write prices or brands
itself, `find_problems` rejects them. In the autopilot every state change is a
compare-and-set on `rev` and the push is at-most-once: keep both when changing it.
In review mode an article nobody could have seen (no mail, under 3 h left) is held.
`ARTICLE_AUTOPILOT=off` disables the scheduler, `TEXT_CHECK=off` the hourly text check (local runs).

Usage analytics (`usage.py`, `docs/analytics-contract.md`): every request to
/recommend, /search, /ask, /scan, /deals and /pairings leaves one row in
`usage_events` (migration 003). No IP is stored (daily salted visitor hash), browser requests are
never logged, free texts are erased after 90 days. Endpoints add what only they know
with `usage.note(request, ...)`; logging must never raise into or delay a request.

`stores` = comma-separated store ids the app has enabled (apps ≥ 2.4 always send it).
Absent: the 2.3 set (mercadona, consum, masymas, condis, froiz), never hiperber,
so 2.3.x apps don't get wines they can't show. Unknown ids are ignored; none known → 422.
See `docs/api-contract-2.4.0.md` §1 and `parse_stores()` in `main.py`.

## Architecture

### Data Pipeline
1. `fetch_wines_sync()` loads wines from 7 stores in parallel:
   - Standard search: `limit_per_store=80` per wine type (tinto, blanco, rosado, cava)
   - Premium search: `search_premium(limit_per_query=40)` — 10 queries (reserva, gran reserva, crianza rioja, ribera del duero, priorat, etc.)
2. Non-wine exclusion filter removes: jamon, bocadillo, ron, whisky, cerveza, queso, chorizo, aceite, vinagre, paté, conserva, atún, etc.
3. Results cached for 30 minutes
4. Cache pre-warms on startup (postal_code="46001")
5. A deploy or restart starts with an empty cache: the first requests wait for the warmup (up to 90 s)

### Sommelier Engine (sommelier.py)
- Pairing matrix: dish + cooking_method + cuisine → recommended wine style, grapes, regions
- `translate_summary()` and `get_expert_note()` return localized text
- Region-specific tasting notes (Rioja, Ribera del Duero, Priorat, Rías Baixas, etc.)

### Server-side Localization
- `lang` parameter: `ru`, `uk`, `be`, `en`, `es`
- Expert summaries, tasting notes, region descriptions — all localized on server
- Translation dicts: `SUMMARY_TRANSLATIONS`, `REGION_NOTES`, `WINE_TYPE_NOTES`, `DEFAULT_NOTE`

## Stores

| Store | ID | Coverage | Source |
|---|---|---|---|
| Mercadona | `mercadona` | All Spain | Algolia search |
| Consum | `consum` | Valencia, Cataluña, Murcia | Aktios-style REST |
| Masymas | `masymas` | Valencia, Alicante, Murcia | Aktios REST (`tienda.masymas.com`) |
| Condis | `condis` | Cataluña | Empathy.co search |
| Froiz | `froiz` | Galicia, Castilla y León | `servicios.froiz.com` REST |
| Hiperber | `hiperber` | Alicante, Murcia, Valencia | Aktios REST (`tienda.hiperber.com`), new in 2.4 |
| (Alcampo) | — | — | parser kept but NOT registered: AWS WAF blocks non-browser clients; we don't disguise the server |

Alcampo: ≤ 15 requests per refresh (14 used), one at a time, no cookies/tokens/browser
disguise. A 403/405/429, WAF challenge or non-JSON answer stops it for 2 h and is logged.
`discount_price` only from `promoPrice` (a real shelf-price cut); multi-buy promos
("2x1", "2ª unidad") and leaflet tags are not discounts.

Before pushing a parser change, run the real refresh locally with fresh deps (see the
memory rule): one invalid wine once emptied the live catalogue.

## Deployment (Render)

- Region: Frankfurt, paid plan (no spin-down)
- Auto-deploy from git push
- Health check: `/health`
- Timeout: 120s configured in mobile clients
- Cache refresh: every 30 minutes

## Wine Types

| Type | API value | Description |
|---|---|---|
| Red | `tinto` | — |
| White | `blanco` | — |
| Rosé | `rosado` | — |
| Cava | `cava` | Cava + Corpinnat |
| Sparkling | `espumoso` | Other sparkling |

## Common Mistakes to Avoid

1. **Non-wine products in results** — always maintain the exclusion filter in `fetch_wines_sync()`
2. **Missing `lang` parameter** — all localized endpoints MUST accept and use `lang`
3. **Duplicate wines** — deduplicate by ID when merging standard + premium searches
4. **Cache race conditions** — `is_loading` flag prevents multiple simultaneous fetches
5. **Hardcoded postal code** — default is "46001" (Valencia), but should be parameterizable
