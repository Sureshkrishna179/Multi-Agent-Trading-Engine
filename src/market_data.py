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

from src import config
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
        if config.is_nse_intraday_enabled():
            return indian_market.fetch_ohlcv(
                symbol,
                period_days=min(period_days, 30),
                interval=config.NSE_INTRADAY_INTERVAL,
            )
        return indian_market.fetch_ohlcv(symbol, period_days=period_days)
    return crypto_market.fetch_ohlcv(symbol, timeframe=crypto_timeframe, limit=limit)


def fetch_live_ticker(
    symbol: str,
    market_type: str,
    fallback_prev_close: float | None = None,
) -> dict[str, Any]:
    """
    Fetch a fresh live spot quote for a single symbol immediately prior to
    trade_guard evaluation. Preserves the real exchange/bar timestamp when available.
    """
    is_indian = market_type.lower() in ("indian", "nse")
    if is_indian:
        live_price = float(indian_market.get_current_price(symbol))
        prev_close = float(fallback_prev_close or live_price)
        live_ts = indian_market.consume_quote_timestamp(symbol)
        source = "yfinance_live"
    else:
        live_price = float(crypto_market.get_current_price(symbol))
        prev_close = float(fallback_prev_close or live_price)
        live_ts = crypto_market.consume_quote_timestamp(symbol)
        source = "ccxt_live"

    if live_price <= 0:
        raise ValueError(f"Invalid non-positive live price {live_price} for {symbol}.")

    return {
        "symbol": symbol,
        "market": "NSE" if is_indian else "CRYPTO",
        "live_price": live_price,
        "prev_close": prev_close if prev_close > 0 else live_price,
        "live_timestamp_utc": live_ts,
        "source": source,
    }
