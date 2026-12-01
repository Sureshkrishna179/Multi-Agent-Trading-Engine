"""
Decoupled Market Data Access Layer
==================================
Strictly separates:
  1. Historical OHLCV candles (technical indicators + multi-agent LLM analysis)
  2. Fresh single-symbol live spot ticker quotes fetched RIGHT BEFORE trade_guard
     evaluation after the multi-agent debate finishes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pandas as pd

from src.connectors import crypto_market, indian_market


def fetch_candles_for_analysis(
    symbol: str,
    market_type: str,
    period_days: int = 120,
    crypto_timeframe: str = "4h",
    limit: int = 120,
) -> pd.DataFrame:
    """Fetch historical OHLCV candles strictly for multi-agent technical & LLM analysis."""
    is_indian = market_type.lower() in ("indian", "nse")
    if is_indian:
        return indian_market.fetch_ohlcv(symbol, period_days=period_days)
    return crypto_market.fetch_ohlcv(symbol, timeframe=crypto_timeframe, limit=limit)


def fetch_live_ticker(
    symbol: str,
    market_type: str,
    fallback_prev_close: float | None = None,
) -> dict[str, Any]:
    """
    Fetch a fresh live spot quote for a single symbol immediately prior to
    trade_guard evaluation. Never reuses candle open/batch fetch timestamps.
    """
    is_indian = market_type.lower() in ("indian", "nse")
    if is_indian:
        live_price = float(indian_market.get_current_price(symbol))
        prev_close = float(fallback_prev_close or live_price)
        source = "yfinance_live"
    else:
        live_price = float(crypto_market.get_current_price(symbol))
        prev_close = float(fallback_prev_close or live_price)
        source = "ccxt_live"

    if live_price <= 0:
        raise ValueError(f"Invalid non-positive live price {live_price} for {symbol}.")

    return {
        "symbol": symbol,
        "market": "NSE" if is_indian else "CRYPTO",
        "live_price": live_price,
        "prev_close": prev_close if prev_close > 0 else live_price,
        "live_timestamp_utc": datetime.now(timezone.utc),
        "source": source,
    }
