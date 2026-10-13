-- Rext TradingBot schema
-- decisions is the audit log: every model decision is recorded here,
-- including ones the risk layer vetoed or resized. Nothing is discarded.

CREATE TABLE IF NOT EXISTS decisions (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    env             TEXT NOT NULL CHECK (env IN ('test', 'my')),
    model           TEXT NOT NULL,
    ticker          TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('BUY', 'SELL', 'HOLD')),
    proposed_size   NUMERIC NOT NULL,
    confidence      NUMERIC NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reasoning       TEXT NOT NULL,
    risk_flags      JSONB NOT NULL DEFAULT '[]',
    raw_response    JSONB NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('approved', 'vetoed', 'resized', 'executed', 'failed')),
    risk_veto_reason TEXT,
    approved_size   NUMERIC,
    trade_id        BIGINT
);

CREATE INDEX IF NOT EXISTS idx_decisions_ticker_created_at ON decisions (ticker, created_at);
CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions (status);

CREATE TABLE IF NOT EXISTS trades (
    id                  BIGSERIAL PRIMARY KEY,
    decision_id         BIGINT NOT NULL REFERENCES decisions (id),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    filled_at           TIMESTAMPTZ,
    env                 TEXT NOT NULL CHECK (env IN ('test', 'my')),
    ticker              TEXT NOT NULL,
    side                TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity            NUMERIC NOT NULL,
    price               NUMERIC,
    order_id            TEXT,
    status              TEXT NOT NULL CHECK (status IN ('submitted', 'partial', 'filled', 'cancelled', 'rejected')),
    raw_order_response  JSONB,
    -- P&L realized by this specific fill, using average-cost accounting
    -- (accounting.apply_fill). NULL/0 for a BUY; set for a SELL. Lets the
    -- autopilot compute "today's realized P&L" for the daily-loss halt
    -- directly from filled_at, without re-deriving it from position history.
    realized_pnl        NUMERIC
);

DO $$ BEGIN
    ALTER TABLE decisions
        ADD CONSTRAINT fk_decisions_trade FOREIGN KEY (trade_id) REFERENCES trades (id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_trades_ticker_created_at ON trades (ticker, created_at);
CREATE INDEX IF NOT EXISTS idx_trades_order_id ON trades (order_id);

CREATE TABLE IF NOT EXISTS positions (
    id              BIGSERIAL PRIMARY KEY,
    env             TEXT NOT NULL CHECK (env IN ('test', 'my')),
    ticker          TEXT NOT NULL,
    quantity        NUMERIC NOT NULL DEFAULT 0,
    avg_cost        NUMERIC NOT NULL DEFAULT 0,
    realized_pnl    NUMERIC NOT NULL DEFAULT 0,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (env, ticker)
);

-- Single-row settings table: the dashboard writes it, the autopilot re-reads
-- it at the top of every scan cycle — so edits take effect live, without a
-- restart or .env change. WEBULL_ENV deliberately does NOT live here: the
-- test->live switch stays an explicit env change + typed startup
-- confirmation (see CLAUDE.md), never a UI toggle.
CREATE TABLE IF NOT EXISTS bot_settings (
    id                      SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    watchlist               TEXT NOT NULL DEFAULT 'AAPL',
    scan_interval_seconds   INT NOT NULL DEFAULT 600 CHECK (scan_interval_seconds >= 60),
    max_position_value      NUMERIC NOT NULL DEFAULT 1000 CHECK (max_position_value > 0),
    max_exposure_pct        NUMERIC NOT NULL DEFAULT 0.5 CHECK (max_exposure_pct > 0 AND max_exposure_pct <= 1),
    max_daily_loss          NUMERIC NOT NULL DEFAULT 300 CHECK (max_daily_loss > 0),
    paused                  BOOLEAN NOT NULL DEFAULT FALSE,
    system_prompt           TEXT,
    -- Cap on the dynamically-selected weekly watchlist (research/apply_watchlist.py).
    -- Tickers with an open position are always kept regardless of this cap —
    -- it only bounds how many NEW picks get added. Raising it doesn't raise
    -- aggregate risk: max_exposure_pct already caps total exposure regardless
    -- of ticker count, so a higher cap is pure diversification, not more risk.
    watchlist_max_size      INT NOT NULL DEFAULT 8 CHECK (watchlist_max_size BETWEEN 1 AND 20),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Autopilot heartbeat so the dashboard can show whether the loop is alive,
-- plus the most recent operational error worth surfacing to the operator
-- (e.g. Gemini API quota exhausted) with when it happened.
CREATE TABLE IF NOT EXISTS autopilot_status (
    id              SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    pid             INT,
    env             TEXT,
    started_at      TIMESTAMPTZ,
    last_scan_at    TIMESTAMPTZ,
    last_error      TEXT,
    last_error_at   TIMESTAMPTZ
);

-- Live-session confirmations for headless deployments (e.g. Render), where
-- there is no terminal to type "yes" into. The autopilot, when WEBULL_ENV=my
-- and stdin is not a TTY, writes a row with the real account id and buying
-- power, then waits until the operator confirms it from the dashboard. One
-- row per autopilot process start (nonce) — a restart always requires a
-- fresh confirmation, same as the typed prompt.
CREATE TABLE IF NOT EXISTS live_confirmations (
    id              BIGSERIAL PRIMARY KEY,
    nonce           TEXT NOT NULL UNIQUE,
    account_id      TEXT NOT NULL,
    buying_power    TEXT,
    requested_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at    TIMESTAMPTZ
);

-- Point-in-time account equity (total_market_value + total_cash_balance from
-- Webull's balance API). Written by the autopilot each scan cycle and by the
-- dashboard on live refreshes (throttled). Powers the account-value chart and
-- the "day P/L %" figure (equity now vs the first snapshot of the UTC day).
CREATE TABLE IF NOT EXISTS equity_snapshots (
    id          BIGSERIAL PRIMARY KEY,
    env         TEXT NOT NULL CHECK (env IN ('test', 'my')),
    equity      NUMERIC NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_equity_snapshots_env_created_at ON equity_snapshots (env, created_at);

-- Research notes for the decision engine to read as additional context —
-- never a source of hard rules. The regime filter and risk layer still
-- bind regardless of what memory says; this is color, not law. ticker=NULL
-- means macro/global (not about one instrument). Populated two ways: the
-- weekly research pull (research/pull_memory.py, category='research') and
-- future ad-hoc notes. One logical "latest" row is kept per (ticker,
-- category) by upsert — older versions aren't discarded, see history table
-- pattern isn't needed here since git history + created_at already track
-- provenance of the source JSON.
CREATE TABLE IF NOT EXISTS market_memory (
    id          BIGSERIAL PRIMARY KEY,
    ticker      TEXT,                        -- NULL = macro/global note
    category    TEXT NOT NULL,                -- 'research' | 'news' | 'fundamentals' | 'macro' | 'catalyst'
    summary     TEXT NOT NULL,                -- one or two sentences, what actually goes in the AI's context
    detail      TEXT,                         -- longer form, shown in the dashboard only
    sentiment   TEXT CHECK (sentiment IN ('bullish', 'bearish', 'neutral', 'mixed')),
    sources     JSONB NOT NULL DEFAULT '[]',  -- [{"title":..., "url":...}, ...]
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_market_memory_ticker_created_at ON market_memory (ticker, created_at);

-- Strategy settings for strategy/regime_vol.py (2026-10-13). target_vol is
-- the risk dial: higher = more invested in the 3x funds = bigger swings
-- both ways (backtest worst drawdown ~-28% at 0.20, ~-34% at 0.25, ~-38%
-- at 0.30). equity_floor is an operational kill switch, not a stop-loss:
-- if account equity ever drops below it the autopilot pauses itself and
-- alerts — a drop that deep means something is broken, not normal noise.
-- watchlist / scan_interval_seconds / system_prompt / watchlist_max_size
-- above are unused since the Gemini decision engine was removed; kept
-- because schema changes here are additive-only.
ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS target_vol NUMERIC NOT NULL DEFAULT 0.25
    CHECK (target_vol > 0 AND target_vol <= 0.6);
ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS equity_floor NUMERIC
    CHECK (equity_floor IS NULL OR equity_floor >= 0);

-- Webull's access token survives in the DB, not just conf/token.txt:
-- Render's disk is wiped on every deploy/restart, and a brand-new token
-- needs 2FA approval in the Webull app (PENDING -> NORMAL), which would
-- leave an unattended restart stuck. Re-using a still-valid token skips
-- that; Webull extends it on use (~15-day sliding expiry). A credential —
-- the RLS block below keeps it off Supabase's public API.
CREATE TABLE IF NOT EXISTS webull_token (
    id          SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    content     TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Supabase exposes the public schema over its REST API to anyone holding
-- the project's publishable key. Every table here is bot-internal (and
-- bot_settings/webull_token are effectively control surfaces), so RLS is
-- on with no policies and the API roles get nothing. The bot connects as
-- the table owner, which bypasses RLS. No-op on plain Postgres.
DO $$ DECLARE t text; BEGIN
    FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            EXECUTE format('REVOKE ALL ON public.%I FROM anon, authenticated', t);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;
    END IF;
END $$;
