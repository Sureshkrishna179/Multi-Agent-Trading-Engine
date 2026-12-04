"""
Regression Tests for Priority 1-3 Audit Fixes & NSE Intraday Mode
===================================================================
Covers:
  - Exit trades excluded from entry rate-limits
  - Cross-wallet momentum switch rejection & same-wallet cash verification
  - Atomic trade rollback on partial insert/update failures
  - Mixed INR/USD P&L normalization in Quant Scorecard & midnight daily_pnl reset
  - NSE Intraday fee model, 15:00 IST entry cutoff, and 15:08 IST square-off
  - API PIN auth enforcement on POST /api/scan and open-position deduplication
  - CoinGecko null handling, NewsRSS registration, Debate abstention, ML scale invariance
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src import api_server, config, execution_engine, market_data
from src.agents import debate_agent, sentiment_agent
from src.agents.agent_charter import compute_consensus
from src.agents.ml_agent import FEATURE_COLS, extract_features
from src.agents.sentiment_sources.coingecko_source import CoinGeckoSource
from src.agents.strategies import StrategyRegistry
from src.analytics.weekly_report import compute_quant_scorecard
from src.connectors import crypto_market
from src.database import DatabaseClient
from src.scheduler import _run_market_cycle
from src.trade_guard import IST, estimate_fee, evaluate_trade_guard
from tests.test_safety import FakeSupabaseClient, _DummyNotifier, _valid_proposal, _fresh_snapshot


def test_exit_logs_do_not_consume_entry_rate_limits() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    recent_iso = datetime.now(timezone.utc).isoformat()
    fake_supa.store["trade_logs"].extend(
        [
            {
                "id": "exit-1",
                "idempotency_key": "EXIT-pos1-TP_HIT",
                "symbol": "SOL/USDT",
                "market": "CRYPTO",
                "action": "SELL",
                "is_exit": True,
                "agent_reasoning": "[TP_HIT] Closed",
                "created_at": recent_iso,
            },
            {
                "id": "exit-2",
                "idempotency_key": "EXIT-pos2-SL_HIT",
                "symbol": "ETH/USDT",
                "market": "CRYPTO",
                "action": "SELL",
                "agent_reasoning": "[SL_HIT] Closed",
                "created_at": recent_iso,
            },
        ]
    )
    db = DatabaseClient(client=fake_supa)

    assert db.count_trades_since(datetime.now(timezone.utc) - timedelta(hours=1), entry_only=True) == 0
    decision = evaluate_trade_guard(
        _valid_proposal(symbol="ADA/USDT"),
        _fresh_snapshot(symbol="ADA/USDT"),
        db,
        idempotency_key="ENTRY-AFTER-EXITS",
    )
    assert decision.approved is True


def test_cross_wallet_momentum_switch_is_blocked_between_nse_and_crypto() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=100_000.0)
    # Fill all 5 slots exclusively with weak NSE positions
    for i in range(config.MAX_OPEN_POSITIONS):
        fake_supa.store["positions"].append(
            {
                "id": f"nse-pos-{i}",
                "symbol": f"STOCK{i}.NS",
                "market": "NSE",
                "side": "BUY",
                "entry_price": 100.0,
                "quantity": 10.0,
                "stop_loss": 95.0,
                "take_profit": 115.0,
                "momentum_score": 0.30,
                "status": "OPEN",
                "mode": "PAPER",
            }
        )
    db = DatabaseClient(client=fake_supa)

    # Strong CRYPTO signal must NOT close an NSE position when zero CRYPTO slots exist
    decision = evaluate_trade_guard(
        _valid_proposal(symbol="BTC/USDT", momentum_score=0.95),
        _fresh_snapshot(symbol="BTC/USDT"),
        db,
        idempotency_key="CROSS-MKT-BLOCK",
    )
    assert decision.approved is False
    assert decision.is_momentum_switch is False
    assert all(p["status"] == "OPEN" for p in fake_supa.store["positions"])


def test_atomic_trade_rollback_restores_switch_when_trade_log_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=100_000.0)
    fake_supa.store["positions"].append(
        {
            "id": "weak-crypto-1",
            "symbol": "DOT/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 10.0,
            "quantity": 50.0,
            "stop_loss": 9.0,
            "take_profit": 12.0,
            "momentum_score": 0.25,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)

    def _boom(_rec: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("Simulated DB failure on insert_trade_log")

    monkeypatch.setattr(db, "insert_trade_log", _boom)

    with pytest.raises(RuntimeError, match="Simulated DB failure"):
        db.execute_trade_atomic(
            symbol="SOL/USDT",
            market="CRYPTO",
            action="BUY",
            price=100.0,
            quantity=10.0,
            stop_loss=95.0,
            take_profit=110.0,
            momentum_score=0.80,
            fee_native=1.0,
            pnl_native=-1.0,
            pnl_usd=-1.0,
            daily_pnl_delta_usd=-1.0,
            risk_level="HIGH",
            agent_reasoning="Switch test",
            mode="PAPER",
            idempotency_key="ROLLBACK-TEST-1",
            switch_out_id="weak-crypto-1",
            switch_credit_market="CRYPTO",
            switch_credit_native=500.0,
        )

    weak_pos = next(p for p in fake_supa.store["positions"] if p["id"] == "weak-crypto-1")
    assert weak_pos["status"] == "OPEN"
    assert fake_supa.store["bot_state"][0]["cash_balance_usdt"] == 10_000.0


def test_daily_pnl_reset_and_scorecard_currency_normalization() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=100_000.0)
    fake_supa.store["bot_state"][0]["daily_pnl"] = -250.0
    fake_supa.store["trade_logs"].extend(
        [
            {
                "id": "t-nse",
                "idempotency_key": "EXIT-nse1-TP_HIT",
                "symbol": "TCS.NS",
                "market": "NSE",
                "action": "SELL",
                "price": 3500.0,
                "quantity": 5.0,
                "fee": 50.0,
                "pnl": 850.0,  # Legacy native INR (+10 USD at 85 rate)
                "agent_reasoning": "[TP_HIT] Target met",
            },
            {
                "id": "t-crypto",
                "idempotency_key": "EXIT-cry1-TP_HIT",
                "symbol": "SOL/USDT",
                "market": "CRYPTO",
                "action": "SELL",
                "price": 120.0,
                "quantity": 10.0,
                "fee": 1.2,
                "pnl": 20.0,
                "pnl_usd": 20.0,
                "agent_reasoning": "[TP_HIT] Target met",
            },
        ]
    )
    db = DatabaseClient(client=fake_supa)

    scorecard = compute_quant_scorecard(db)
    assert scorecard["win_rate_pct"] == 100.0
    assert scorecard["profit_factor"] == pytest.approx(30.0, abs=0.05)

    res = db.reset_daily_pnl("2026-12-03")
    assert res["daily_pnl"] == 0.0
    assert fake_supa.store["bot_state"][0]["last_pnl_reset_date"] == "2026-12-03"


def test_nse_intraday_fees_cutoff_and_1508_squareoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "NSE_TRADING_STYLE", "SWING")
    swing_sell = estimate_fee("NSE", 10_000.0, "SELL")

    monkeypatch.setattr(config, "NSE_TRADING_STYLE", "INTRADAY")
    # Intraday ₹10k: 0.03% brokerage (₹3) + txn/SEBI + 18% GST + 0.003% buy stamp / 0.025% sell STT + ₹0 DP
    buy_fee = estimate_fee("NSE", 10_000.0, "BUY")
    sell_fee = estimate_fee("NSE", 10_000.0, "SELL")
    assert buy_fee == pytest.approx(4.2353, abs=0.05)
    assert sell_fee == pytest.approx(6.4353, abs=0.05)
    assert sell_fee > buy_fee
    assert sell_fee < swing_sell - 18.0

    fake_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=90_000.0)
    fake_supa.store["positions"].append(
        {
            "id": "nse-intra-1",
            "symbol": "INFY.NS",
            "market": "NSE",
            "side": "BUY",
            "entry_price": 1500.0,
            "quantity": 10.0,
            "stop_loss": 1480.0,
            "take_profit": 1550.0,
            "momentum_score": 0.70,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)

    # New intraday entry scan at 15:02 IST must skip before 15:08 IST square-off
    cutoff_utc = IST.localize(datetime(2026, 12, 1, 15, 2)).astimezone(timezone.utc)
    scan_res = _run_market_cycle("NSE", db=db, notifier=_DummyNotifier(), now_utc=cutoff_utc)
    assert scan_res["skipped"] is True
    assert "CUTOFF" in scan_res["reason"]

    # Square-off at 15:08 IST closes all open NSE positions atomically
    sq_res = execution_engine.square_off_intraday_nse_positions(
        db,
        notifier=_DummyNotifier(),
        price_fetcher=lambda _s, _m: 1510.0,
    )
    assert sq_res["closed"] == 1
    assert fake_supa.store["positions"][0]["status"] == "CLOSED"
    assert fake_supa.store["trade_logs"][-1]["idempotency_key"] == "EXIT-nse-intra-1-INTRADAY_SQUAREOFF"
    assert fake_supa.store["trade_logs"][-1]["is_exit"] is True


def test_api_scan_requires_pin_and_deduplicates_active_trades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "DASHBOARD_PIN", "9876")
    monkeypatch.setattr(config, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_KEY", "test-key")

    client = TestClient(api_server.app)
    resp_unauth = client.post("/api/scan", json={"symbol": "TCS.NS", "market_type": "indian"})
    assert resp_unauth.status_code == 401

    resp_bad = client.post(
        "/api/scan",
        headers={"X-Dashboard-Pin": "0000"},
        json={"symbol": "TCS.NS", "market_type": "indian"},
    )
    assert resp_bad.status_code == 401

    fake_supa = FakeSupabaseClient(initial_cash=8_500.0, initial_cash_inr=100_000.0)
    fake_supa.store["positions"].append(
        {
            "id": "pos-dedup-1",
            "symbol": "ETH/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 2500.0,
            "quantity": 0.4,
            "stop_loss": 2400.0,
            "take_profit": 2700.0,
            "momentum_score": 0.60,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    fake_supa.store["trade_logs"].append(
        {
            "id": "trd-dedup-1",
            "idempotency_key": "k-dedup-1",
            "symbol": "ETH/USDT",
            "market": "CRYPTO",
            "action": "BUY",
            "price": 2500.0,
            "quantity": 0.4,
            "fee": 1.0,
            "pnl": -1.0,
            "is_exit": False,
            "risk_level": "LOW",
            "agent_reasoning": "Weighted Consensus BUY | Real Judge Notes",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)
    monkeypatch.setattr(api_server, "get_db", lambda: db)
    monkeypatch.setattr(
        api_server,
        "fetch_live_ticker",
        lambda sym, *_a, **_kw: {"symbol": sym, "live_price": 2550.0, "prev_close": 2500.0},
    )

    trades_out = api_server.get_trades(market="crypto")["trades"]
    eth_rows = [t for t in trades_out if t["symbol"] == "ETH/USDT"]
    assert len(eth_rows) == 1
    assert eth_rows[0]["status"] == "ACTIVE"
    assert "Real Judge Notes" in eth_rows[0]["debate"]["judge"]


def test_api_trades_filters_market_sql_and_recovers_closed_sl_tp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_KEY", "test-key")

    fake_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=100_000.0)
    # 1 older NSE closed position + log + >80 newer CRYPTO logs
    fake_supa.store["positions"].append(
        {
            "id": "nse-closed-1",
            "symbol": "POWERGRID.NS",
            "market": "NSE",
            "side": "BUY",
            "entry_price": 270.0,
            "quantity": 5.0,
            "stop_loss": 260.0,
            "take_profit": 290.0,
            "momentum_score": 0.55,
            "status": "CLOSED",
            "mode": "PAPER",
        }
    )
    fake_supa.store["trade_logs"].append(
        {
            "id": "trd-nse-exit-1",
            "idempotency_key": "EXIT-nse-closed-1-TP_HIT",
            "symbol": "POWERGRID.NS",
            "market": "NSE",
            "action": "SELL",
            "price": 290.0,
            "quantity": 5.0,
            "fee": 5.0,
            "pnl": 95.0,
            "is_exit": True,
            "risk_level": "LOW",
            "agent_reasoning": "[TP_HIT] Auto-closed BUY position @ 290.0",
            "mode": "PAPER",
            "created_at": "2026-12-01T10:00:00+00:00",
        }
    )
    for i in range(90):
        fake_supa.store["trade_logs"].append(
            {
                "id": f"trd-cry-{i}",
                "idempotency_key": f"k-cry-{i}",
                "symbol": "BTC/USDT",
                "market": "CRYPTO",
                "action": "BUY",
                "price": 90_000.0,
                "quantity": 0.01,
                "fee": 0.9,
                "pnl": -0.9,
                "risk_level": "LOW",
                "agent_reasoning": "Crypto trade",
                "mode": "PAPER",
                "created_at": f"2026-12-04T12:{i // 60:02d}:{i % 60:02d}+00:00",
            }
        )

    db = DatabaseClient(client=fake_supa)
    monkeypatch.setattr(api_server, "get_db", lambda: db)
    nse_rows = api_server.get_trades(market="indian")["trades"]
    assert len(nse_rows) == 1
    assert nse_rows[0]["symbol"] == "POWERGRID.NS"
    assert nse_rows[0]["side"] == "LONG"
    assert nse_rows[0]["entry"] == 270.0
    assert nse_rows[0]["exit"] == 290.0
    assert nse_rows[0]["sl"] == 260.0
    assert nse_rows[0]["tp"] == 290.0
    assert nse_rows[0]["rr"] == "1:2.0"


def test_sentiment_rss_registered_and_coingecko_null_safe() -> None:
    names = {s.name for s in sentiment_agent.SentimentSourceRegistry.get_all()}
    assert "News RSS" in names
    assert "CoinGecko Community" in names

    cg = CoinGeckoSource()

    class _FakeCG:
        def get_coin_by_id(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "sentiment_votes_up_percentage": None,
                "community_score": None,
                "liquidity_score": None,
            }

    cg.cg = _FakeCG()
    res = cg.evaluate("BTC/USDT", "crypto")
    assert res["score"] is None
    assert res["status"] == "NO_DATA"


def test_debate_error_abstains_and_charter_zeroes_empty_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "GEMINI_API_KEY", "AIzaSyTestDebateAbstain12345")
    monkeypatch.setattr(debate_agent, "_call_gemini", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("429 Quota")))

    deb = debate_agent.debate(
        "RELIANCE.NS",
        tech_data={},
        sent_data={},
        strat_data={"action": "BUY", "confidence": 0.85, "confluence_buy": 4, "confluence_sell": 0},
        fund_data={},
    )
    assert deb["final_action"] == "ABSTAIN"
    assert deb["final_confidence"] == 0.0
    assert deb["model_used"] == "Fallback"

    consensus = compute_consensus(
        {
            "agent_1_technical": {"technical_score": 0.8, "trend": "UPTREND"},
            "agent_2_sentiment": {"sentiment_score": 70.0, "sentiment_label": "BULLISH"},
            "agent_3_strategy": {"action": "BUY", "confidence": 0.85},
            "agent_5_fundamental": {"recommendation": "ABSTAIN", "label": "NEUTRAL", "reasoning": "Crypto fundamentals"},
            "agent_6_debate": deb,
            "agent_7_ml": {"action": "BUY", "confidence": 0.8, "prob_bull": 0.8, "prob_bear": 0.2},
            "agent_8_optimizer": {"total_tested": 0, "pruned": 0},
        }
    )
    assert consensus["agent_votes"]["agent_6_debate"]["weight"] == 0.0
    assert consensus["agent_votes"]["agent_8_optimizer"]["weight"] == 0.0


def test_strategy_registry_per_market_blacklist_and_ict_registration() -> None:
    import src.agents.strategy_agent  # noqa: F401

    assert "Fair Value Gap (ICT)" in StrategyRegistry.list_names()
    StrategyRegistry.set_blacklist(["RSI Overbought/Oversold"], market_type="crypto")
    StrategyRegistry.set_blacklist([], market_type="indian")

    crypto_names = {s.name for s in StrategyRegistry.get_all(market_type="crypto")}
    indian_names = {s.name for s in StrategyRegistry.get_all(market_type="indian")}
    assert "RSI Overbought/Oversold" not in crypto_names
    assert "RSI Overbought/Oversold" in indian_names
    StrategyRegistry.set_blacklist([], market_type="crypto")


def test_ml_scale_invariant_features_match_across_price_scales() -> None:
    from scripts import train_models

    assert train_models.FEATURE_COLS == FEATURE_COLS
    dates = pd.date_range("2026-01-01", periods=90, freq="D")
    base = np.linspace(100.0, 145.0, 90) + np.sin(np.arange(90) * 0.4) * 3.0
    df_low = pd.DataFrame(
        {"open": base * 0.995, "high": base * 1.01, "low": base * 0.99, "close": base, "volume": np.full(90, 1000.0)},
        index=dates,
    )
    df_high = df_low * 100.0  # 100x higher asset price & volume scale

    feat_low = extract_features(df_low, for_training=False)[FEATURE_COLS]
    feat_high = extract_features(df_high, for_training=False)[FEATURE_COLS]
    pd.testing.assert_frame_equal(feat_low.tail(10), feat_high.tail(10), rtol=1e-5, atol=1e-5)

    train_feat = train_models.engineer_features(df_low)
    assert train_feat is not None and len(train_feat) == len(extract_features(df_low, for_training=True))


def test_market_data_preserves_exchange_quote_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    stale_ms = int((datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp() * 1000)

    class _FakeExchange:
        symbols = ["BTC/USDT"]

        def fetch_ticker(self, _sym: str) -> dict[str, Any]:
            return {"last": 90_000.0, "timestamp": stale_ms}

    monkeypatch.setattr(crypto_market, "_get_exchange", lambda *_a, **_kw: _FakeExchange())
    quote = market_data.fetch_live_ticker("BTC/USDT", "crypto")
    assert quote["live_price"] == 90_000.0
    assert (datetime.now(timezone.utc) - quote["live_timestamp_utc"]).total_seconds() >= 590
