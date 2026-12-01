-- ============================================================================
-- Multi-Agent Trading Engine — Production Upgrade SQL Migration (Idempotent)
-- Paste and execute inside the Supabase SQL Editor.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. Separate INR & USDT Paper Wallets on bot_state
ALTER TABLE IF EXISTS public.bot_state
    ADD COLUMN IF NOT EXISTS cash_balance_inr DOUBLE PRECISION NOT NULL DEFAULT 100000.0;

ALTER TABLE IF EXISTS public.bot_state
    ADD COLUMN IF NOT EXISTS cash_balance_usdt DOUBLE PRECISION NOT NULL DEFAULT 10000.0;

UPDATE public.bot_state
SET
    cash_balance_inr = COALESCE(cash_balance_inr, 100000.0),
    cash_balance_usdt = COALESCE(cash_balance_usdt, COALESCE(cash_balance, 10000.0))
WHERE id = 1;

-- 2. Signal Outcomes Table (Guardrail ROI & Near-Miss Watchlist Radar)
CREATE TABLE IF NOT EXISTS public.signal_outcomes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    symbol TEXT NOT NULL,
    market TEXT NOT NULL CHECK (market IN ('NSE', 'CRYPTO')),
    proposed_side TEXT NOT NULL CHECK (proposed_side IN ('BUY', 'SELL', 'HOLD')),
    entry_price DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    stop_loss DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    take_profit DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    conviction_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    outcome_type TEXT NOT NULL CHECK (outcome_type IN ('REJECTED', 'NEAR_MISS')),
    block_reason TEXT NOT NULL DEFAULT '',
    agent_votes JSONB NOT NULL DEFAULT '{}'::jsonb,
    checked_24h BOOLEAN NOT NULL DEFAULT FALSE,
    price_24h DOUBLE PRECISION,
    avoided_pnl_with_fees DOUBLE PRECISION,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_signal_outcomes_created_at
    ON public.signal_outcomes (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_unchecked
    ON public.signal_outcomes (checked_24h, created_at);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_type
    ON public.signal_outcomes (outcome_type, created_at DESC);

-- 3. Daily Portfolio Equity & Benchmark Snapshots
CREATE TABLE IF NOT EXISTS public.daily_snapshots (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    snapshot_date DATE NOT NULL UNIQUE,
    equity_inr DOUBLE PRECISION NOT NULL DEFAULT 100000.0,
    equity_usdt DOUBLE PRECISION NOT NULL DEFAULT 10000.0,
    nifty_close DOUBLE PRECISION,
    btc_close DOUBLE PRECISION,
    realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    total_fees DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_daily_snapshots_date
    ON public.daily_snapshots (snapshot_date ASC);

-- 4. Explicit service_role Grants (Prevent 42501 permission denied errors)
GRANT USAGE ON SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO service_role;
