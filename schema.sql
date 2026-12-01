-- ============================================================================
-- Multi-Agent Trading Engine — Supabase PostgreSQL Schema
-- Paste and execute this entire file inside the Supabase SQL Editor.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. Open & Closed Trading Positions
CREATE TABLE IF NOT EXISTS positions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    symbol TEXT NOT NULL,
    market TEXT NOT NULL CHECK (market IN ('NSE', 'CRYPTO')),
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    entry_price DOUBLE PRECISION NOT NULL CHECK (entry_price > 0),
    quantity DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
    stop_loss DOUBLE PRECISION NOT NULL CHECK (stop_loss > 0),
    take_profit DOUBLE PRECISION NOT NULL CHECK (take_profit > 0),
    momentum_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
    mode TEXT NOT NULL DEFAULT 'PAPER' CHECK (mode IN ('PAPER', 'LIVE')),
    opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_positions_status ON positions (status);
CREATE INDEX IF NOT EXISTS idx_positions_symbol_status ON positions (symbol, status);

-- 2. Immutable Trade Execution & Decision Ledger (Idempotency Protected)
CREATE TABLE IF NOT EXISTS trade_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    idempotency_key TEXT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL CHECK (market IN ('NSE', 'CRYPTO')),
    action TEXT NOT NULL CHECK (action IN ('BUY', 'SELL', 'HOLD', 'SWITCH_SKIPPED')),
    price DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    quantity DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    fee DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    pnl DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    risk_level TEXT NOT NULL DEFAULT 'LOW' CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
    agent_reasoning TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'PAPER' CHECK (mode IN ('PAPER', 'LIVE')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_trade_logs_created_at ON trade_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_trade_logs_symbol_created ON trade_logs (symbol, created_at DESC);

-- 3. Singleton Bot State & Circuit Breaker Table
CREATE TABLE IF NOT EXISTS bot_state (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    cash_balance DOUBLE PRECISION NOT NULL DEFAULT 10000.0,
    daily_pnl DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    is_paused BOOLEAN NOT NULL DEFAULT FALSE,
    pause_reason TEXT NOT NULL DEFAULT '',
    last_stock_run TIMESTAMPTZ,
    last_crypto_run TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO bot_state (id, cash_balance, daily_pnl, consecutive_errors, is_paused, pause_reason)
VALUES (1, 10000.0, 0.0, 0, FALSE, '')
ON CONFLICT (id) DO NOTHING;

-- 4. Immutable Security, Guard & Circuit-Breaker Audit Trail
CREATE TABLE IF NOT EXISTS audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'STARTUP_AUDIT',
            'GUARD_REJECTED',
            'CIRCUIT_BREAKER',
            'API_ERROR',
            'CONFIG_CHANGE',
            'MANUAL_OVERRIDE'
        )
    ),
    severity TEXT NOT NULL DEFAULT 'INFO' CHECK (severity IN ('INFO', 'WARNING', 'CRITICAL')),
    symbol TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_event_type ON audit_logs (event_type, created_at DESC);

-- 5. Service-Role Table Privileges (Required for Supabase API access)
GRANT USAGE ON SCHEMA public TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    public.positions,
    public.trade_logs,
    public.bot_state,
    public.audit_logs
TO service_role;
