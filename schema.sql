-- ============================================================================
-- Multi-Agent Trading Engine — Canonical Supabase PostgreSQL Schema
-- Paste and execute this entire file inside the Supabase SQL Editor for fresh installs.
-- Safe & idempotent: keeps parity with migrations/upgrade_schema.sql.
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
    pnl_native DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    pnl_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    is_exit BOOLEAN NOT NULL DEFAULT FALSE,
    risk_level TEXT NOT NULL DEFAULT 'LOW' CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
    agent_reasoning TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'PAPER' CHECK (mode IN ('PAPER', 'LIVE')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_trade_logs_created_at ON trade_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_trade_logs_symbol_created ON trade_logs (symbol, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_trade_logs_entry_window ON trade_logs (is_exit, action, created_at DESC);

-- 3. Singleton Bot State & Circuit Breaker Table (Separated INR & USDT Wallets)
CREATE TABLE IF NOT EXISTS bot_state (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    cash_balance DOUBLE PRECISION NOT NULL DEFAULT 10000.0,
    cash_balance_inr DOUBLE PRECISION NOT NULL DEFAULT 100000.0,
    cash_balance_usdt DOUBLE PRECISION NOT NULL DEFAULT 10000.0,
    daily_pnl DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    is_paused BOOLEAN NOT NULL DEFAULT FALSE,
    pause_reason TEXT NOT NULL DEFAULT '',
    last_stock_run TIMESTAMPTZ,
    last_crypto_run TIMESTAMPTZ,
    last_pnl_reset_date DATE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO bot_state (
    id, cash_balance, cash_balance_inr, cash_balance_usdt,
    daily_pnl, consecutive_errors, is_paused, pause_reason
)
VALUES (1, 10000.0, 100000.0, 10000.0, 0.0, 0, FALSE, '')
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

-- 5. Signal Outcomes Table (Guardrail ROI & Near-Miss Watchlist Radar)
CREATE TABLE IF NOT EXISTS signal_outcomes (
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

CREATE INDEX IF NOT EXISTS idx_signal_outcomes_created_at ON signal_outcomes (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_unchecked ON signal_outcomes (checked_24h, created_at);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_type ON signal_outcomes (outcome_type, created_at DESC);

-- 6. Daily Portfolio Equity & Benchmark Snapshots
CREATE TABLE IF NOT EXISTS daily_snapshots (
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

CREATE INDEX IF NOT EXISTS idx_daily_snapshots_date ON daily_snapshots (snapshot_date ASC);

-- 7. Atomic ACID Execution RPCs (Prevents Partial Writes & Concurrent Wallet Races)
CREATE OR REPLACE FUNCTION public.execute_trade_atomic(
    p_symbol TEXT,
    p_market TEXT,
    p_action TEXT,
    p_price DOUBLE PRECISION,
    p_quantity DOUBLE PRECISION,
    p_stop_loss DOUBLE PRECISION,
    p_take_profit DOUBLE PRECISION,
    p_momentum_score DOUBLE PRECISION,
    p_fee_native DOUBLE PRECISION,
    p_pnl_native DOUBLE PRECISION,
    p_pnl_usd DOUBLE PRECISION,
    p_daily_pnl_delta_usd DOUBLE PRECISION,
    p_risk_level TEXT,
    p_agent_reasoning TEXT,
    p_mode TEXT,
    p_idempotency_key TEXT,
    p_max_open_positions INTEGER DEFAULT 5,
    p_switch_out_id UUID DEFAULT NULL,
    p_switch_credit_market TEXT DEFAULT NULL,
    p_switch_credit_native DOUBLE PRECISION DEFAULT 0.0
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_state RECORD;
    v_open_count INTEGER;
    v_cash_inr DOUBLE PRECISION;
    v_cash_usdt DOUBLE PRECISION;
    v_notional DOUBLE PRECISION;
    v_new_pos RECORD;
    v_new_trade RECORD;
BEGIN
    SELECT * INTO v_state FROM public.bot_state WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'bot_state singleton row id=1 missing';
    END IF;
    IF v_state.is_paused THEN
        RAISE EXCEPTION 'Trading is PAUSED prior to atomic execution';
    END IF;
    IF EXISTS (SELECT 1 FROM public.trade_logs WHERE idempotency_key = p_idempotency_key) THEN
        RAISE EXCEPTION 'Duplicate idempotency_key %', p_idempotency_key;
    END IF;

    v_cash_inr := COALESCE(v_state.cash_balance_inr, 100000.0);
    v_cash_usdt := COALESCE(v_state.cash_balance_usdt, v_state.cash_balance, 10000.0);

    IF p_switch_out_id IS NOT NULL THEN
        UPDATE public.positions
        SET status = 'CLOSED', closed_at = NOW()
        WHERE id = p_switch_out_id AND status = 'OPEN';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Momentum switch target position % is no longer OPEN', p_switch_out_id;
        END IF;
        IF UPPER(COALESCE(p_switch_credit_market, p_market)) = 'NSE' THEN
            v_cash_inr := v_cash_inr + COALESCE(p_switch_credit_native, 0.0);
        ELSE
            v_cash_usdt := v_cash_usdt + COALESCE(p_switch_credit_native, 0.0);
        END IF;
    END IF;

    SELECT COUNT(*) INTO v_open_count FROM public.positions WHERE status = 'OPEN';
    IF v_open_count >= p_max_open_positions THEN
        RAISE EXCEPTION 'MAX_OPEN_POSITIONS (% / %) reached', v_open_count, p_max_open_positions;
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.positions
        WHERE UPPER(symbol) = UPPER(p_symbol) AND UPPER(side) = UPPER(p_action) AND status = 'OPEN'
    ) THEN
        RAISE EXCEPTION 'Duplicate OPEN position exists for % (%)', p_symbol, p_action;
    END IF;

    v_notional := p_price * p_quantity;
    IF UPPER(p_market) = 'NSE' THEN
        IF v_cash_inr < (v_notional + p_fee_native) THEN
            RAISE EXCEPTION 'Insufficient INR cash (% < %)', v_cash_inr, (v_notional + p_fee_native);
        END IF;
        v_cash_inr := v_cash_inr - v_notional - p_fee_native;
    ELSE
        IF v_cash_usdt < (v_notional + p_fee_native) THEN
            RAISE EXCEPTION 'Insufficient USDT cash (% < %)', v_cash_usdt, (v_notional + p_fee_native);
        END IF;
        v_cash_usdt := v_cash_usdt - v_notional - p_fee_native;
    END IF;

    INSERT INTO public.positions (
        symbol, market, side, entry_price, quantity, stop_loss, take_profit,
        momentum_score, status, mode
    ) VALUES (
        p_symbol, UPPER(p_market), UPPER(p_action), p_price, p_quantity,
        p_stop_loss, p_take_profit, p_momentum_score, 'OPEN', UPPER(p_mode)
    ) RETURNING * INTO v_new_pos;

    INSERT INTO public.trade_logs (
        idempotency_key, symbol, market, action, price, quantity, fee,
        pnl, pnl_native, pnl_usd, is_exit, risk_level, agent_reasoning, mode
    ) VALUES (
        p_idempotency_key, p_symbol, UPPER(p_market), UPPER(p_action), p_price, p_quantity,
        p_fee_native, ROUND(p_pnl_usd::numeric, 4)::double precision,
        ROUND(p_pnl_native::numeric, 4)::double precision,
        ROUND(p_pnl_usd::numeric, 4)::double precision,
        FALSE, UPPER(p_risk_level), p_agent_reasoning, UPPER(p_mode)
    ) RETURNING * INTO v_new_trade;

    UPDATE public.bot_state
    SET cash_balance = ROUND(v_cash_usdt::numeric, 4)::double precision,
        cash_balance_inr = ROUND(v_cash_inr::numeric, 2)::double precision,
        cash_balance_usdt = ROUND(v_cash_usdt::numeric, 4)::double precision,
        daily_pnl = ROUND((COALESCE(daily_pnl, 0.0) + p_daily_pnl_delta_usd)::numeric, 4)::double precision,
        consecutive_errors = 0,
        updated_at = NOW()
    WHERE id = 1;

    RETURN jsonb_build_object(
        'position', to_jsonb(v_new_pos),
        'trade_record', to_jsonb(v_new_trade),
        'cash_balance_inr', ROUND(v_cash_inr::numeric, 2)::double precision,
        'cash_balance_usdt', ROUND(v_cash_usdt::numeric, 4)::double precision
    );
END;
$$;

CREATE OR REPLACE FUNCTION public.close_position_atomic(
    p_position_id UUID,
    p_exit_action TEXT,
    p_exit_price DOUBLE PRECISION,
    p_exit_qty DOUBLE PRECISION,
    p_exit_fee_native DOUBLE PRECISION,
    p_net_proceeds_native DOUBLE PRECISION,
    p_pnl_native DOUBLE PRECISION,
    p_pnl_usd DOUBLE PRECISION,
    p_agent_reasoning TEXT,
    p_mode TEXT,
    p_idempotency_key TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_state RECORD;
    v_pos RECORD;
    v_cash_inr DOUBLE PRECISION;
    v_cash_usdt DOUBLE PRECISION;
    v_new_trade RECORD;
BEGIN
    SELECT * INTO v_state FROM public.bot_state WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'bot_state singleton row id=1 missing';
    END IF;
    IF EXISTS (SELECT 1 FROM public.trade_logs WHERE idempotency_key = p_idempotency_key) THEN
        RETURN jsonb_build_object('already_closed', TRUE);
    END IF;

    UPDATE public.positions
    SET status = 'CLOSED', closed_at = NOW()
    WHERE id = p_position_id AND status = 'OPEN'
    RETURNING * INTO v_pos;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('already_closed', TRUE);
    END IF;

    v_cash_inr := COALESCE(v_state.cash_balance_inr, 100000.0);
    v_cash_usdt := COALESCE(v_state.cash_balance_usdt, v_state.cash_balance, 10000.0);
    IF UPPER(v_pos.market) = 'NSE' THEN
        v_cash_inr := GREATEST(0.0, v_cash_inr + p_net_proceeds_native);
    ELSE
        v_cash_usdt := GREATEST(0.0, v_cash_usdt + p_net_proceeds_native);
    END IF;

    INSERT INTO public.trade_logs (
        idempotency_key, symbol, market, action, price, quantity, fee,
        pnl, pnl_native, pnl_usd, is_exit, risk_level, agent_reasoning, mode
    ) VALUES (
        p_idempotency_key, v_pos.symbol, UPPER(v_pos.market), UPPER(p_exit_action),
        p_exit_price, p_exit_qty, p_exit_fee_native,
        ROUND(p_pnl_usd::numeric, 4)::double precision,
        ROUND(p_pnl_native::numeric, 4)::double precision,
        ROUND(p_pnl_usd::numeric, 4)::double precision,
        TRUE, 'LOW', p_agent_reasoning, UPPER(p_mode)
    ) RETURNING * INTO v_new_trade;

    UPDATE public.bot_state
    SET cash_balance = ROUND(v_cash_usdt::numeric, 4)::double precision,
        cash_balance_inr = ROUND(v_cash_inr::numeric, 2)::double precision,
        cash_balance_usdt = ROUND(v_cash_usdt::numeric, 4)::double precision,
        daily_pnl = ROUND((COALESCE(daily_pnl, 0.0) + p_pnl_usd)::numeric, 4)::double precision,
        updated_at = NOW()
    WHERE id = 1;

    RETURN jsonb_build_object(
        'already_closed', FALSE,
        'position', to_jsonb(v_pos),
        'trade_record', to_jsonb(v_new_trade),
        'cash_balance_inr', ROUND(v_cash_inr::numeric, 2)::double precision,
        'cash_balance_usdt', ROUND(v_cash_usdt::numeric, 4)::double precision
    );
END;
$$;

-- 8. Explicit service_role Privileges (Prevent 42501 permission denied errors)
GRANT USAGE ON SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO service_role;
GRANT EXECUTE ON FUNCTION public.execute_trade_atomic TO service_role;
GRANT EXECUTE ON FUNCTION public.close_position_atomic TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO service_role;
