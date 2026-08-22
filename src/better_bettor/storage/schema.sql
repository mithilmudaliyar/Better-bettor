-- Append-only time-series store (Sections 3, 4, 21).
--
-- Design rules this encodes, rather than leaving to application discipline:
--
--   1. TIMESTAMPTZ everywhere. Postgres stores it as UTC; a naive timestamp
--      cannot be inserted without an explicit zone (Section 21).
--   2. odds_quotes and the audit logs are structurally append-only, enforced by
--      trigger. Section 21 wants the audit trail unalterable "whether by a bug
--      or otherwise" — application-level discipline is not that guarantee.
--   3. Sanity bounds live in CHECK constraints as well as in the Python models,
--      because the database is the last line before corruption becomes durable.
--   4. Raw payloads are kept alongside normalized rows so "what did we know at
--      time T" is reconstructable and a parser bug is recoverable rather than
--      permanently lossy.

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- --------------------------------------------------------------------------
-- Append-only guard
-- --------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION refuse_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION
        'table % is append-only: % is not permitted (Section 21 audit trail)',
        TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

-- --------------------------------------------------------------------------
-- Events. Mutable by design: a fixture's kickoff time or status legitimately
-- changes (postponement, abandonment), and that is a correction to a fact
-- about the world, not a rewrite of something we observed.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
    event_key         TEXT PRIMARY KEY,
    sport_key         TEXT NOT NULL,
    league_key        TEXT NOT NULL,
    home_team         TEXT NOT NULL,
    away_team         TEXT NOT NULL,
    commence_time     TIMESTAMPTZ NOT NULL,
    -- Section 21: void/abandoned/cancelled is a distinct settlement state, not
    -- a win or a loss. Enumerated here so it cannot be forgotten downstream.
    status            TEXT NOT NULL DEFAULT 'scheduled'
                      CHECK (status IN ('scheduled','live','finished',
                                        'postponed','abandoned','cancelled')),
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS events_league_commence_idx
    ON events (league_key, commence_time DESC);

-- Provider-specific ids for one event, so the same match from several
-- providers reconciles to one event_key instead of silently becoming two.
CREATE TABLE IF NOT EXISTS event_provider_ids (
    event_key         TEXT NOT NULL REFERENCES events(event_key) ON DELETE CASCADE,
    provider          TEXT NOT NULL,
    provider_event_id TEXT NOT NULL,
    PRIMARY KEY (event_key, provider)
);

-- --------------------------------------------------------------------------
-- Odds ticks. The core append-only series.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS odds_quotes (
    observed_at       TIMESTAMPTZ NOT NULL,
    event_key         TEXT NOT NULL,
    market_key        TEXT NOT NULL,
    outcome_name      TEXT NOT NULL,
    bookmaker_key     TEXT NOT NULL,
    provider          TEXT NOT NULL,
    decimal_odds      DOUBLE PRECISION NOT NULL CHECK (decimal_odds > 1.0),
    point             DOUBLE PRECISION,
    source_updated_at TIMESTAMPTZ,
    is_scraped        BOOLEAN NOT NULL DEFAULT FALSE,
    confirmation      TEXT NOT NULL DEFAULT 'official'
                      CHECK (confirmation IN ('unconfirmed','corroborated','official')),
    -- Section 21 idempotency: a retried request or overlapping scheduler run
    -- cannot double-write, because the same observation collides here.
    idempotency_key   TEXT NOT NULL,
    UNIQUE (idempotency_key, observed_at)
);

SELECT create_hypertable('odds_quotes', 'observed_at', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS odds_quotes_event_market_idx
    ON odds_quotes (event_key, market_key, observed_at DESC);
-- Drift/CLV must compare like-for-like within one provider: a price from
-- provider A against one from provider B would fabricate market movement.
CREATE INDEX IF NOT EXISTS odds_quotes_provider_idx
    ON odds_quotes (provider, event_key, observed_at DESC);

CREATE OR REPLACE TRIGGER odds_quotes_append_only
    BEFORE UPDATE OR DELETE ON odds_quotes
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

-- --------------------------------------------------------------------------
-- Raw payloads, kept so a parser bug is recoverable and point-in-time state is
-- reconstructable (Section 3: store raw + normalized).
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS raw_payloads (
    id            BIGSERIAL,
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider      TEXT NOT NULL,
    endpoint      TEXT NOT NULL,
    league_key    TEXT,
    http_status   INTEGER,
    payload       JSONB,
    PRIMARY KEY (id, fetched_at)
);

SELECT create_hypertable('raw_payloads', 'fetched_at', if_not_exists => TRUE);

CREATE OR REPLACE TRIGGER raw_payloads_append_only
    BEFORE UPDATE OR DELETE ON raw_payloads
    FOR EACH ROW EXECUTE FUNCTION refuse_mutation();

-- --------------------------------------------------------------------------
-- Ingestion runs. Section 3 requires logging what was fetched and why on every
-- run rather than doing it silently; Section 21 needs a "last successful tick"
-- for the health indicator.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingestion_runs (
    id                BIGSERIAL,
    started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at       TIMESTAMPTZ,
    provider          TEXT NOT NULL,
    league_key        TEXT,
    trigger_reason    TEXT NOT NULL,          -- 'scheduled' | 'event_driven' | 'manual'
    -- Explicitly tri-state: a failure is never recorded as a successful run
    -- that happened to find nothing (Section 4).
    outcome           TEXT NOT NULL CHECK (outcome IN ('success','failed','skipped')),
    quotes_written    INTEGER NOT NULL DEFAULT 0,
    quota_remaining   INTEGER,
    detail            TEXT,
    PRIMARY KEY (id, started_at)
);

SELECT create_hypertable('ingestion_runs', 'started_at', if_not_exists => TRUE);

-- --------------------------------------------------------------------------
-- Section 4 data-validation-suspect log: every rejected scrape, failed
-- corroboration and outlier-flagged update, reviewable on demand.
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS data_validation_log (
    id             BIGSERIAL,
    logged_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider       TEXT NOT NULL,
    league_key     TEXT,
    event_key      TEXT,
    reason         TEXT NOT NULL,   -- 'structural_check_failed' | 'no_corroboration'
                                    -- | 'outlier_shift' | 'scrape_failure' | 'sanity_bound'
    observed       JSONB,           -- what was actually seen
    detail         TEXT,
    reviewed_at    TIMESTAMPTZ,     -- set when a human has looked at it
    PRIMARY KEY (id, logged_at)
);

SELECT create_hypertable('data_validation_log', 'logged_at', if_not_exists => TRUE);

-- Deliberately NOT append-only-triggered: `reviewed_at` is meant to be set
-- later. The observation columns are what must not change, and that is
-- enforced by only ever updating reviewed_at from application code.
CREATE INDEX IF NOT EXISTS data_validation_pending_idx
    ON data_validation_log (logged_at DESC) WHERE reviewed_at IS NULL;
