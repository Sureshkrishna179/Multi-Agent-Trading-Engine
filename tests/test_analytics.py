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
