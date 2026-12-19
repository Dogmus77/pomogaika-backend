-- Migration: usage analytics, phase 1 (server-side events)
--
-- The owner runs this by hand: paste into the Supabase SQL Editor and run.
-- Safe to run more than once.
-- Run it BEFORE deploying the backend that writes usage_events (usage.py). If the
-- backend goes out first nothing breaks: the API keeps answering, events wait in
-- memory (up to 5000) and a warning is logged at most every 10 minutes.
--
-- Contract: docs/analytics-contract.md. Code: usage.py.
--
-- Privacy: no IP address is stored. `visitor` is a daily anonymous hash (the salt
-- lives in app_state 'usage_salt' and is replaced every Madrid day). `text` (the
-- sommelier question / search query) is set to NULL after 90 days by the backend's
-- daily job; the rows themselves are kept. Browser requests (pomogaika.info live
-- demo) are never logged.
--
-- GRANTs: since Oct 30 2026 new tables in `public` get no default grants, so the
-- table and its identity sequence are granted to service_role explicitly (see
-- critical-rules.md). anon/authenticated get nothing: only the FastAPI backend reads
-- or writes this table.

CREATE TABLE IF NOT EXISTS public.usage_events (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind         TEXT NOT NULL,              -- recommend | search | ask | scan | deals | pairings
    platform     TEXT NOT NULL,              -- ios | android | other (from the User-Agent)
    app_build    TEXT,                       -- iOS build from the User-Agent; phase 2: X-App-Version
    lang         TEXT,                       -- request lang
    visitor      TEXT,                       -- daily anonymous hash, 16 hex
    device_id    TEXT,                       -- only from an X-Device-Id header (phase 2)
    params       JSONB NOT NULL DEFAULT '{}'::jsonb,   -- kind-specific, see the contract
    text         TEXT,                       -- free text, max 500 chars; NULL after 90 days
    result_count INTEGER,                    -- wines / dishes / catalogue matches returned
    status       SMALLINT NOT NULL,          -- HTTP status we answered
    latency_ms   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_usage_events_ts      ON public.usage_events (ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_kind_ts ON public.usage_events (kind, ts);
-- The daily "erase texts older than 90 days" update only touches rows that still
-- have a text.
CREATE INDEX IF NOT EXISTS idx_usage_events_text_ts ON public.usage_events (ts) WHERE text IS NOT NULL;

-- Grants (idempotent).
GRANT SELECT, INSERT, UPDATE, DELETE ON public.usage_events     TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.usage_events_id_seq      TO service_role;

-- Row Level Security on, no policies: service_role (the backend) bypasses RLS, and
-- anon/authenticated could read nothing even if a grant were added by mistake.
ALTER TABLE public.usage_events ENABLE ROW LEVEL SECURITY;
