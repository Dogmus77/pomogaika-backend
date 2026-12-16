-- Migration: price tracking for 2.4.0 (favorites sync, price-drop push, deals)
--
-- Paste into the Supabase SQL Editor and run. Safe to run more than once.
-- Run it BEFORE deploying the 2.4 backend: /favorites/sync, the daily price-drop job
-- and the catalogue snapshot all need these tables.
--
-- Contract: docs/api-contract-2.4.0.md, sections 2-4. Code: prices.py, price_alerts.py.
--
-- GRANTs: since Oct 30 2026 new tables in `public` get no default grants, so every
-- new table and the price_history id sequence are granted to service_role explicitly
-- (see critical-rules.md). anon/authenticated get nothing: the apps never talk to
-- Supabase directly, only through the FastAPI backend.

-- 1. The latest known price of every wine the backend has seen in a store catalogue.
--    Upserted after every catalogue refresh (every ~30 min). first_seen_at is never
--    sent by the backend, so it keeps the value of the first insert.
CREATE TABLE IF NOT EXISTS public.catalog_prices (
    id               TEXT PRIMARY KEY,             -- wine id, e.g. consum_12739
    store            TEXT NOT NULL,
    name             TEXT NOT NULL,
    brand            TEXT,
    image_url        TEXT,
    url              TEXT,
    wine_type        TEXT,
    region           TEXT,
    price            NUMERIC(10, 2) NOT NULL,      -- regular price
    discount_price   NUMERIC(10, 2),               -- promo price, when there is one
    discount_percent INTEGER,                      -- as the store reports it
    effective_price  NUMERIC(10, 2) NOT NULL,      -- what the shopper pays: discount_price ?? price
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_catalog_prices_last_seen ON public.catalog_prices (last_seen_at);
CREATE INDEX IF NOT EXISTS idx_catalog_prices_store ON public.catalog_prices (store);

-- 2. One row each time a wine's effective price changes (the first sighting counts
--    as a change). No FK to catalog_prices: the history row of a brand-new wine is
--    written just before its catalog_prices row.
CREATE TABLE IF NOT EXISTS public.price_history (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wine_id         TEXT NOT NULL,
    effective_price NUMERIC(10, 2) NOT NULL,
    regular_price   NUMERIC(10, 2),
    seen_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_price_history_wine_seen ON public.price_history (wine_id, seen_at);

-- 3. Each device's favorites, fully replaced by POST /favorites/sync.
--    reference_price: the price-drop push fires when the current price is <= 95% of it.
--    It starts at today's catalogue price (price_seen only when the wine isn't in the
--    catalogue), moves up when the price rises, and is set to the notified price after
--    a push.
CREATE TABLE IF NOT EXISTS public.device_favorites (
    device_id           TEXT NOT NULL,
    wine_id             TEXT NOT NULL,
    reference_price     NUMERIC(10, 2),
    added_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_notified_at    TIMESTAMPTZ,
    last_notified_price NUMERIC(10, 2),
    PRIMARY KEY (device_id, wine_id)
);
CREATE INDEX IF NOT EXISTS idx_device_favorites_wine ON public.device_favorites (wine_id);

-- 4. Small key/value state for background jobs, e.g. key 'price_drop_job' holds the
--    date of the last completed daily run, so a restart doesn't send the pushes twice.
CREATE TABLE IF NOT EXISTS public.app_state (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. The Settings toggle «Сообщать о снижении цен», sent by /favorites/sync.
--    Existing table: keeps its grants, no GRANT needed.
ALTER TABLE public.device_tokens
    ADD COLUMN IF NOT EXISTS price_alerts BOOLEAN NOT NULL DEFAULT TRUE;

-- 6. Grants (idempotent).
GRANT SELECT, INSERT, UPDATE, DELETE ON public.catalog_prices   TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.price_history    TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.device_favorites TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.app_state        TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.price_history_id_seq     TO service_role;

-- 7. Row Level Security on, no policies: service_role (the backend) bypasses RLS, and
--    anon/authenticated could read nothing even if a grant were added by mistake.
ALTER TABLE public.catalog_prices   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.price_history    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.device_favorites ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.app_state        ENABLE ROW LEVEL SECURITY;
