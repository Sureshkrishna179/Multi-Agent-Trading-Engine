"""
Morning Market Regime Brief (09:00 IST, Mon–Fri)
==================================================
Classifies Nifty 50 (^NSEI) and BTC/USDT market regimes (TRENDING / CHOPPY / HIGH_VOLATILITY)
using recent ATR% and trend slope, scans top watchlist volume spikes, and delivers a concise
5-line Telegram brief showing engine stance (ACTIVE vs DEFENSIVE).
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from src import config
from src.connectors import crypto_market, indian_market
from src.security_audit import redact_secrets

logger = logging.getLogger(__name__)


def classify_regime(df: pd.DataFrame | None) -> str:
    """Classify price series regime using normalized ATR and 20-bar trend slope."""
    if df is None or len(df) < 20:
        return "CHOPPY"

    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)

    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_14 = float(tr.tail(14).mean())
    last_close = float(close.iloc[-1])
    atr_pct = (atr_14 / last_close) if last_close > 0 else 0.0

    sma_20 = float(close.tail(20).mean())
    slope_pct = abs(last_close - sma_20) / sma_20 if sma_20 > 0 else 0.0

    if atr_pct >= 0.035:
        return "HIGH_VOLATILITY"
    if slope_pct >= 0.015:
        return "TRENDING"
    return "CHOPPY"


def _scan_volume_spikes(limit_symbols: int = 8, top_k: int = 3) -> list[str]:
    """Identify top volume spikes vs 20-bar average across sample watchlists."""
    spikes: list[tuple[float, str]] = []
    for sym in config.CRYPTO_WATCHLIST[:limit_symbols]:
        try:
            df = crypto_market.fetch_ohlcv(sym, timeframe="4h", limit=25)
            if len(df) >= 10:
                avg_vol = float(df["volume"].iloc[:-1].mean())
                cur_vol = float(df["volume"].iloc[-1])
                if avg_vol > 0:
                    spikes.append((cur_vol / avg_vol, sym))
        except Exception:
            continue

    for sym in config.INDIAN_WATCHLIST[:limit_symbols]:
        try:
            df = indian_market.fetch_ohlcv(sym, period_days=35)
            if len(df) >= 10:
                avg_vol = float(df["volume"].iloc[:-1].mean())
                cur_vol = float(df["volume"].iloc[-1])
                if avg_vol > 0:
                    spikes.append((cur_vol / avg_vol, sym))
        except Exception:
            continue

    spikes.sort(reverse=True)
    return [f"{sym} ({ratio:.1f}x)" for ratio, sym in spikes[:top_k]]


def generate_and_send_regime_brief(
    notifier: Any = None,
    nifty_df: pd.DataFrame | None = None,
    btc_df: pd.DataFrame | None = None,
    volume_spikes: list[str] | None = None,
) -> dict[str, Any]:
    """Build and send the 5-line morning market regime brief via Telegram."""
    try:
        active_nifty = nifty_df if nifty_df is not None else indian_market.fetch_ohlcv("^NSEI", period_days=45)
    except Exception as exc:
        logger.warning("Regime brief Nifty fetch skipped: %s", redact_secrets(str(exc)))
        active_nifty = None

    try:
        active_btc = btc_df if btc_df is not None else crypto_market.fetch_ohlcv("BTC/USDT", timeframe="4h", limit=45)
    except Exception as exc:
        logger.warning("Regime brief BTC fetch skipped: %s", redact_secrets(str(exc)))
        active_btc = None

    nifty_regime = classify_regime(active_nifty)
    btc_regime = classify_regime(active_btc)
    stance = (
        "DEFENSIVE"
        if "HIGH_VOLATILITY" in (nifty_regime, btc_regime) or (nifty_regime == "CHOPPY" and btc_regime == "CHOPPY")
        else "ACTIVE"
    )
    spikes = volume_spikes if volume_spikes is not None else _scan_volume_spikes()
    spike_line = ", ".join(spikes) if spikes else "No major spikes detected"

    brief = (
        "[MORNING REGIME BRIEF - 09:00 IST]\n"
        f"Nifty 50 (^NSEI): {nifty_regime}\n"
        f"Crypto (BTC/USDT): {btc_regime}\n"
        f"Top Volume Spikes: {spike_line}\n"
        f"Engine Stance: {stance}"
    )
    sent = bool(notifier.send_raw(brief)) if notifier is not None else False
    return {
        "nifty_regime": nifty_regime,
        "btc_regime": btc_regime,
        "stance": stance,
        "spikes": spikes,
        "message": brief,
        "sent": sent,
    }
