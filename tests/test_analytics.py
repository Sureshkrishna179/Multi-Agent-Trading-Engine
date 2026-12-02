"""
Analytics, Guardrail ROI, Weekly PNG Rendering & Telegram Isolation Tests
==========================================================================
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src import config
from src.analytics.guardrail_roi import (
    compute_avoided_pnl_with_fees,
    evaluate_pending_signal_outcomes,
    get_guardrail_roi_summary,
)
from src.analytics.regime_brief import classify_regime, generate_and_send_regime_brief
from src.analytics.weekly_report import (
    compute_quant_scorecard,
    render_equity_chart_png,
)
from src.database import DatabaseClient
from src.telegram_commands import handle_telegram_update
from tests.test_safety import FakeSupabaseClient, _DummyNotifier

_FORBIDDEN_READONLY_IMPORTS = {
    "execution_engine",
    "src.execution_engine",
    "ccxt",
    "risk_executor_agent",
    "src.agents.risk_executor_agent",
    "binance",
}


def test_readonly_modules_never_import_execution_hooks() -> None:
    root = Path(__file__).resolve().parent.parent / "src"
    targets = [root / "telegram_commands.py", *list((root / "analytics").glob("*.py"))]
    assert len(targets) >= 4

    violations: list[str] = []
    for py_file in targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in _FORBIDDEN_READONLY_IMPORTS or any(
                        alias.name.startswith(f"{m}.") for m in _FORBIDDEN_READONLY_IMPORTS
                    ):
                        violations.append(f"{py_file.name}: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for alias in node.names:
                    full = f"{mod}.{alias.name}" if mod else alias.name
                    if mod in _FORBIDDEN_READONLY_IMPORTS or full in _FORBIDDEN_READONLY_IMPORTS:
                        violations.append(f"{py_file.name}: {full}")

    assert violations == []


def test_telegram_commands_drop_unauthorized_and_serve_authorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "999888777")
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    # Unauthorized sender is silently dropped
    unauth = handle_telegram_update(
        {"message": {"chat": {"id": 111222333}, "text": "/status"}},
        db=db,
        notifier=notifier,
    )
    assert unauth is None
    assert notifier.messages == []

    # Authorized commands work cleanly
    for cmd, expected_hdr in (
        ("/status", "[STATUS]"),
        ("/top", "[TOP SCAN"),
        ("/audit", "[RECENT GUARD AUDIT]"),
        ("/report", "[WEEKLY QUANT SCORECARD]"),
    ):
        res = handle_telegram_update(
            {"message": {"chat": {"id": 999888777}, "text": cmd}},
            db=db,
            notifier=notifier,
        )
        assert res is not None
        assert expected_hdr in res
    assert len(notifier.messages) == 4


def test_guardrail_roi_math_and_24h_evaluation() -> None:
    fake_supa = FakeSupabaseClient()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    fake_supa.store["signal_outcomes"].append(
        {
            "id": "sig-1",
            "symbol": "BTC/USDT",
            "market": "CRYPTO",
            "proposed_side": "BUY",
            "entry_price": 100.0,
            "stop_loss": 95.0,
            "take_profit": 112.0,
            "conviction_score": 0.16,
            "outcome_type": "REJECTED",
            "block_reason": "Low conviction score",
            "agent_votes": {"technical": "SELL", "ml": "BUY"},
            "checked_24h": False,
            "created_at": old_ts,
        }
    )
    db = DatabaseClient(client=fake_supa)

    # Price fell from 100 to 90 on $1,500 notional (15 units): gross -150 - 4.50 fee = -154.50 -> avoided +154.50
    avoided = compute_avoided_pnl_with_fees(fake_supa.store["signal_outcomes"][0], 90.0)
    assert avoided == pytest.approx(154.5, rel=1e-3)

    res = evaluate_pending_signal_outcomes(db, price_fetcher=lambda _s, _m: 90.0)
    assert res["pending"] == 1
    assert res["updated"] == 1
    assert fake_supa.store["signal_outcomes"][0]["checked_24h"] is True

    roi = get_guardrail_roi_summary(db)
    assert roi["avoided_usdt"] == pytest.approx(154.5, rel=1e-3)

    scorecard = compute_quant_scorecard(db)
    assert scorecard["per_agent_hit_rate"]["technical"] == 100.0
    assert scorecard["per_agent_hit_rate"]["ml"] == 0.0


@pytest.mark.parametrize("row_count", [0, 1, 10])
def test_weekly_png_renders_valid_bytes_for_0_1_and_10_rows(row_count: int) -> None:
    snapshots: list[dict[str, Any]] = []
    for i in range(row_count):
        snapshots.append(
            {
                "snapshot_date": f"2026-11-{10 + i:02d}",
                "equity_inr": 100_000.0 + i * 500.0,
                "equity_usdt": 10_000.0 + i * 50.0,
                "nifty_close": 24_000.0 + i * 60.0,
                "btc_close": 90_000.0 + i * 250.0,
            }
        )
    png_bytes = render_equity_chart_png(snapshots)
    assert isinstance(png_bytes, bytes)
    assert len(png_bytes) > 1000
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"


def test_morning_regime_brief_classifies_and_formats() -> None:
    dates = pd.date_range("2026-11-01", periods=30, freq="D")
    trend = np.linspace(100.0, 120.0, 30)
    df_trend = pd.DataFrame(
        {"open": trend, "high": trend * 1.005, "low": trend * 0.995, "close": trend, "volume": np.full(30, 1000.0)},
        index=dates,
    )
    assert classify_regime(df_trend) == "TRENDING"

    notifier = _DummyNotifier()
    res = generate_and_send_regime_brief(
        notifier=notifier,
        nifty_df=df_trend,
        btc_df=df_trend,
        volume_spikes=["RELIANCE.NS (3.1x)", "BTC/USDT (2.4x)"],
    )
    assert res["stance"] == "ACTIVE"
    assert res["sent"] is True
    assert len(notifier.messages) == 1
    assert "Engine Stance: ACTIVE" in notifier.messages[0]


def test_api_portfolio_and_trades_read_live_supabase_and_unrealized_pnl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src import api_server

    monkeypatch.setattr(config, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_KEY", "test-service-role-key")

    fake_supa = FakeSupabaseClient(initial_cash=8_500.0, initial_cash_inr=87_000.0)
    fake_supa.store["positions"].append(
        {
            "id": "pos-crypto-1",
            "symbol": "AXS/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 0.656,
            "quantity": 1000.0,
            "stop_loss": 0.6374,
            "take_profit": 0.70,
            "momentum_score": 0.33,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    fake_supa.store["trade_logs"].append(
        {
            "id": "trd-1",
            "idempotency_key": "k-1",
            "symbol": "AXS/USDT",
            "market": "CRYPTO",
            "action": "BUY",
            "price": 0.656,
            "quantity": 1000.0,
            "fee": 0.656,
            "pnl": -0.656,
            "risk_level": "LOW",
            "agent_reasoning": "Bullish consensus",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)
    monkeypatch.setattr(api_server, "get_db", lambda: db)
    monkeypatch.setattr(
        api_server,
        "fetch_live_ticker",
        lambda sym, *_a, **_kw: {
            "symbol": sym,
            "live_price": 0.706,  # +0.05 per coin * 1000 = +50.00 unrealized profit
            "prev_close": 0.656,
        },
    )

    crypto_port = api_server.get_portfolio(market="crypto")
    assert crypto_port["source"] == "supabase"
    assert crypto_port["available_capital"] == 8_500.0
    assert crypto_port["unrealized_pnl"] == 50.0
    assert crypto_port["daily_pnl"] == pytest.approx(49.34, abs=0.02)
    assert crypto_port["open_positions"] == 1

    nse_port = api_server.get_portfolio(market="indian")
    assert nse_port["source"] == "supabase"
    assert nse_port["available_capital"] == 87_000.0

    trades_resp = api_server.get_trades(market="crypto")
    assert trades_resp["source"] == "supabase"
    active_rows = [t for t in trades_resp["trades"] if t["status"] == "ACTIVE"]
    assert active_rows and active_rows[0]["pnl"] == 50.0
    assert active_rows[0]["debate"]["bull"] != "N/A"
    assert active_rows[0]["debate"]["bear"] != "N/A"


def test_debate_agent_avoids_404_models_and_skips_weak_hold_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.agents import debate_agent

    assert "gemini-3.8-flash" not in debate_agent.GEMINI_MODELS
    assert "gemini-2.5-flash-lite" in debate_agent.GEMINI_MODELS

    monkeypatch.setattr(config, "GEMINI_API_KEY", "AIzaSyTestQuotaCheckKey123456")
    called = {"count": 0}

    def _spy_call(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        called["count"] += 1
        return ("", "")

    monkeypatch.setattr(debate_agent, "_call_gemini", _spy_call)
    res = debate_agent.debate(
        "TEST/USDT",
        tech_data={},
        sent_data={},
        strat_data={
            "action": "HOLD",
            "confidence": 0.0,
            "confluence_buy": 0,
            "confluence_sell": 0,
            "reasoning": "Flat",
        },
        fund_data={},
    )
    assert res["model_used"] == "QuotaGuard-Skip"
    assert called["count"] == 0
