-- Pomogaika v2: Database Schema
-- Run this in Supabase SQL Editor (SQL Editor → New query → Run)

-- 1. Admin users table (links to Supabase Auth)
CREATE TABLE admin_users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    auth_user_id UUID UNIQUE NOT NULL,  -- links to auth.users.id
    email TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'editor')),
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- 2. Experts (wine experts who write articles)
CREATE TABLE experts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    bio TEXT,
    avatar_url TEXT,
    -- Localized name/bio, same shape as articles/events:
    -- {"en": {"name": "Nikolay", "bio": "..."}, "es": {...}}
    -- Source language is always ru (no per-row `language` column here).
    -- Names are curated by hand (transliterated en/es, Cyrillic kept for uk/be);
    -- only bios are machine-translated via POST /admin/experts/{id}/translate.
    translations JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- 3. Articles (expert blog posts)
CREATE TABLE articles (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    expert_id UUID NOT NULL REFERENCES experts(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    image_url TEXT,
    language TEXT NOT NULL DEFAULT 'ru',  -- source language
    translations JSONB DEFAULT '{}'::jsonb,  -- {"en": {"title": "...", "body": "..."}, "es": {...}}
    is_published BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- 4. Events (wine tasting events, degustations)
CREATE TABLE events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL,
    description TEXT,
    event_date TIMESTAMPTZ NOT NULL,
    telegram_url TEXT,  -- Telegram channel/group link
    image_url TEXT,
    language TEXT NOT NULL DEFAULT 'ru',  -- source language
    translations JSONB DEFAULT '{}'::jsonb,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- 5. Event clicks (user registrations / click-throughs)
CREATE TABLE event_clicks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_name TEXT NOT NULL,
    user_surname TEXT NOT NULL,
    device_id TEXT,  -- unique device identifier for tracking
    platform TEXT,   -- 'ios' or 'android'
    clicked_at TIMESTAMPTZ DEFAULT NOW()
);

-- 6. Content reactions (like/dislike on articles & events — added 2026-03)
-- Schema reconstructed from live Supabase via PostgREST OpenAPI spec on
-- 2026-05-09. UNIQUE (content_type, content_id, device_id) is INFERRED
-- from memory note in v2-features.md ("UNIQUE upsert"); the backend's
-- toggle logic relies on it. content_id is polymorphic (articles or
-- events), so no FK is declared.
CREATE TABLE content_reactions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    content_type TEXT NOT NULL,   -- 'article' or 'event'
    content_id UUID NOT NULL,
    device_id TEXT NOT NULL,
    reaction TEXT NOT NULL,        -- 'like' or 'dislike'
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (content_type, content_id, device_id)
);

-- 7. Article views (view tracking — added 2026-03)
-- Schema reconstructed from live Supabase OpenAPI spec on 2026-05-09.
-- FK to articles(id) confirmed via OpenAPI fk metadata; ON DELETE
-- behaviour is INFERRED (CASCADE, matching event_clicks pattern).
CREATE TABLE article_views (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    article_id UUID NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    device_id TEXT,
    platform TEXT,  -- 'ios' or 'android'
    viewed_at TIMESTAMPTZ DEFAULT NOW()
);

-- 8. Event views (view tracking — added 2026-03)
CREATE TABLE event_views (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    device_id TEXT,
    platform TEXT,
    viewed_at TIMESTAMPTZ DEFAULT NOW()
);

-- 9. Device tokens (FCM push notification registry — added 2026-03)
-- Schema reconstructed from live Supabase OpenAPI spec on 2026-05-09.
-- UNIQUE (device_id) is INFERRED — the /device-token endpoint upserts
-- one row per device. updated_at auto-trigger below mirrors articles/events.
CREATE TABLE device_tokens (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id TEXT NOT NULL UNIQUE,
    fcm_token TEXT NOT NULL,
    platform TEXT NOT NULL,        -- 'ios' or 'android'
    language TEXT DEFAULT 'ru',    -- last known UI language (for localized pushes)
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- Indexes for performance
CREATE INDEX idx_articles_expert ON articles(expert_id);
CREATE INDEX idx_articles_published ON articles(is_published, created_at DESC);
CREATE INDEX idx_events_active ON events(is_active, event_date);
CREATE INDEX idx_event_clicks_event ON event_clicks(event_id);
CREATE INDEX idx_event_clicks_device ON event_clicks(device_id);

-- Indexes for tables 6-9 (per v2-features.md memory note for views;
-- best-practice defaults for reactions and tokens)
CREATE INDEX idx_content_reactions_lookup ON content_reactions(content_type, content_id);
CREATE INDEX idx_article_views_article ON article_views(article_id);
CREATE INDEX idx_article_views_device ON article_views(device_id, article_id);
CREATE INDEX idx_event_views_event ON event_views(event_id);
CREATE INDEX idx_event_views_device ON event_views(device_id, event_id);
CREATE INDEX idx_device_tokens_platform ON device_tokens(platform);

-- Auto-update updated_at on articles
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER articles_updated_at
    BEFORE UPDATE ON articles
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

CREATE TRIGGER events_updated_at
    BEFORE UPDATE ON events
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- Mirror trigger for device_tokens (INFERRED — matches articles/events
-- pattern, since the table has an updated_at column with default now()).
CREATE TRIGGER device_tokens_updated_at
    BEFORE UPDATE ON device_tokens
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- =====================================================================
-- Data API grants for service_role
-- =====================================================================
-- Required as of Supabase platform change:
--   * New projects (from May 30 2026): no default grants on new tables
--   * Existing projects (from Oct 30 2026): same — new tables only
-- Existing tables on prod Supabase keep their original grants; the
-- statements below are idempotent (safe to re-run) and serve as the
-- canonical template for any future table added to public.
--
-- We grant only service_role: backend FastAPI talks to Supabase via
-- the REST API with the service-role key. iOS/Android clients NEVER
-- access Supabase directly, so anon/authenticated grants are
-- intentionally omitted (attack-surface reduction).
--
-- Any new CREATE TABLE public.<name> added below or in follow-up
-- migrations MUST include a matching GRANT statement here.
-- =====================================================================

GRANT SELECT, INSERT, UPDATE, DELETE ON public.admin_users        TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.experts            TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.articles           TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.events             TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.event_clicks       TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.content_reactions  TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.article_views      TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.event_views        TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.device_tokens      TO service_role;

-- =====================================================================
-- 2.4.0: price tracking (favorites sync, price-drop push, deals)
-- Same DDL as migrations/002_prices_2_4.sql (the file to paste into the
-- SQL Editor). Idempotent; grants included.
-- =====================================================================

-- 10. Latest known price of every wine seen in a store catalogue.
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
    discount_price   NUMERIC(10, 2),
    discount_percent INTEGER,
    effective_price  NUMERIC(10, 2) NOT NULL,      -- discount_price ?? price
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_catalog_prices_last_seen ON public.catalog_prices (last_seen_at);
CREATE INDEX IF NOT EXISTS idx_catalog_prices_store ON public.catalog_prices (store);

-- 11. One row each time a wine's effective price changes.
CREATE TABLE IF NOT EXISTS public.price_history (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wine_id         TEXT NOT NULL,
    effective_price NUMERIC(10, 2) NOT NULL,
    regular_price   NUMERIC(10, 2),
    seen_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_price_history_wine_seen ON public.price_history (wine_id, seen_at);

-- 12. Each device's favorites (full replace via POST /favorites/sync).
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

-- 13. Key/value state for background jobs (last run date of the daily price-drop job).
CREATE TABLE IF NOT EXISTS public.app_state (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- device_tokens: the «Сообщать о снижении цен» toggle (existing table keeps its grants).
ALTER TABLE public.device_tokens
    ADD COLUMN IF NOT EXISTS price_alerts BOOLEAN NOT NULL DEFAULT TRUE;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.catalog_prices     TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.price_history      TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.device_favorites   TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.app_state          TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.price_history_id_seq       TO service_role;

-- Row Level Security on, no policies (service_role bypasses RLS).
ALTER TABLE public.catalog_prices   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.price_history    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.device_favorites ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.app_state        ENABLE ROW LEVEL SECURITY;

-- =====================================================================
-- Usage analytics, phase 1
-- Same DDL as migrations/003_usage_events.sql (the file to paste into the
-- SQL Editor). Idempotent; grants included. Contract: docs/analytics-contract.md.
-- =====================================================================

-- 14. One row per request to /recommend, /search, /ask, /scan, /deals, /pairings
--     from the apps (and scripts); browser requests are never logged. No IP:
--     `visitor` is a daily salted hash. `text` is nulled after 90 days.
CREATE TABLE IF NOT EXISTS public.usage_events (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind         TEXT NOT NULL,
    platform     TEXT NOT NULL,
    app_build    TEXT,
    lang         TEXT,
    visitor      TEXT,
    device_id    TEXT,
    params       JSONB NOT NULL DEFAULT '{}'::jsonb,
    text         TEXT,
    result_count INTEGER,
    status       SMALLINT NOT NULL,
    latency_ms   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_usage_events_ts      ON public.usage_events (ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_kind_ts ON public.usage_events (kind, ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_text_ts ON public.usage_events (ts) WHERE text IS NOT NULL;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.usage_events     TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.usage_events_id_seq      TO service_role;
ALTER TABLE public.usage_events ENABLE ROW LEVEL SECURITY;
