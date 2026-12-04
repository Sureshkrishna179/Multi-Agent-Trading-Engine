-- ============================================================================
-- Multi-Agent Trading Engine — Production Upgrade SQL Migration (Idempotent)
-- Paste and execute inside the Supabase SQL Editor.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. Separate INR & USDT Paper Wallets + Daily PnL Reset Tracking on bot_state
ALTER TABLE IF EXISTS public.bot_state
    ADD COLUMN IF NOT EXISTS cash_balance_inr DOUBLE PRECISION NOT NULL DEFAULT 100000.0;

ALTER TABLE IF EXISTS public.bot_state
    ADD COLUMN IF NOT EXISTS cash_balance_usdt DOUBLE PRECISION NOT NULL DEFAULT 10000.0;

ALTER TABLE IF EXISTS public.bot_state
    ADD COLUMN IF NOT EXISTS last_pnl_reset_date DATE;

UPDATE public.bot_state
SET
    cash_balance_inr = COALESCE(cash_balance_inr, 100000.0),
    cash_balance_usdt = COALESCE(cash_balance_usdt, COALESCE(cash_balance, 10000.0))
WHERE id = 1;

-- 2. Currency-Explicit PnL & Exit Flag Columns on trade_logs
ALTER TABLE IF EXISTS public.trade_logs
    ADD COLUMN IF NOT EXISTS pnl_native DOUBLE PRECISION NOT NULL DEFAULT 0.0;

ALTER TABLE IF EXISTS public.trade_logs
    ADD COLUMN IF NOT EXISTS pnl_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0;

ALTER TABLE IF EXISTS public.trade_logs
    ADD COLUMN IF NOT EXISTS is_exit BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE public.trade_logs
SET
    is_exit = COALESCE(is_exit, FALSE) OR (idempotency_key LIKE 'EXIT-%')
WHERE is_exit IS DISTINCT FROM (COALESCE(is_exit, FALSE) OR (idempotency_key LIKE 'EXIT-%'));

CREATE INDEX IF NOT EXISTS idx_trade_logs_entry_window
    ON public.trade_logs (is_exit, action, created_at DESC);

-- 3. Signal Outcomes Table (Guardrail ROI & Near-Miss Watchlist Radar)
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

-- 4. Daily Portfolio Equity & Benchmark Snapshots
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

-- 5. Atomic ACID Trade Entry & Momentum Switch RPC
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

-- 6. Atomic ACID SL/TP Position Closeout RPC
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

-- 7. Explicit service_role Grants (Prevent 42501 permission denied errors)
GRANT USAGE ON SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO service_role;
GRANT EXECUTE ON FUNCTION public.execute_trade_atomic TO service_role;
GRANT EXECUTE ON FUNCTION public.close_position_atomic TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO service_role;
