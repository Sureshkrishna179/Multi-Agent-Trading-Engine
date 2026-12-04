"""
Indian Market Connector
========================
Fetches OHLCV (Open, High, Low, Close, Volume) data for NSE/BSE
equities using yfinance as the default free data provider.

For live execution, broker-specific connectors (Angel One SmartAPI,
Dhan HQ) can be plugged in by extending this module.
"""

from datetime import datetime, timedelta, timezone
import threading

import pandas as pd
import yfinance as yf

_LAST_QUOTE_TS: dict[str, datetime] = {}
_LAST_QUOTE_TS_LOCK = threading.Lock()


def consume_quote_timestamp(symbol: str) -> datetime:
    """Return and clear the latest NSE quote UTC timestamp captured for symbol."""
    with _LAST_QUOTE_TS_LOCK:
        return _LAST_QUOTE_TS.pop(symbol, None) or datetime.now(timezone.utc)


def fetch_ohlcv(
    symbol: str,
    period_days: int = 120,
    interval: str = "1d",
) -> pd.DataFrame:
    """
    Fetch historical OHLCV data for an Indian equity ticker.

    Args:
        symbol: Yahoo Finance ticker (e.g. "RELIANCE.NS", "TCS.NS").
        period_days: Number of calendar days of history to fetch.
        interval: Candle interval — "1d" (daily), "1h" (hourly), "15m", "5m".

    Returns:
        DataFrame with columns: Open, High, Low, Close, Volume, indexed by Date.
    """
    ticker = yf.Ticker(symbol)
    df = ticker.history(
        period=f"{period_days}d",
        interval=interval,
    )

    if df.empty:
        raise ValueError(f"No OHLCV data returned for {symbol}. Check ticker symbol.")

    # Standardize column names to lowercase for consistency
    df.columns = [col.lower() for col in df.columns]

    # Keep only the essential OHLCV columns
    essential_cols = ["open", "high", "low", "close", "volume"]
    available = [c for c in essential_cols if c in df.columns]
    result = pd.DataFrame(df[available].copy())

    # Drop rows with missing data
    result.dropna(inplace=True)
    result.attrs["fetched_at_utc"] = datetime.now(timezone.utc)

    return result


def get_current_price(symbol: str) -> float:
    """
    Get the latest available price for an Indian equity ticker and record true bar timestamp.
    """
    ticker = yf.Ticker(symbol)
    now_utc = datetime.now(timezone.utc)

    # Prefer 1m bars for accurate intraday tick timestamping during NSE hours
    try:
        hist_1m = ticker.history(period="1d", interval="1m")
        if hist_1m is not None and not hist_1m.empty:
            idx_ts = hist_1m.index[-1]
            if hasattr(idx_ts, "to_pydatetime"):
                bar_dt = idx_ts.to_pydatetime()
                if bar_dt.tzinfo is None:
                    bar_dt = bar_dt.replace(tzinfo=timezone.utc)
                else:
                    bar_dt = bar_dt.astimezone(timezone.utc)
                quote_ts = min(now_utc, bar_dt + timedelta(minutes=1))
            else:
                quote_ts = now_utc
            with _LAST_QUOTE_TS_LOCK:
                _LAST_QUOTE_TS[symbol] = quote_ts
            return float(hist_1m["Close"].iloc[-1])
    except Exception:
        pass

    hist = ticker.history(period="1d")
    if hist.empty:
        raise ValueError(f"Could not fetch current price for {symbol}.")
    with _LAST_QUOTE_TS_LOCK:
        _LAST_QUOTE_TS[symbol] = now_utc
    return float(hist["Close"].iloc[-1])


def get_market_status() -> str:
    """
    Check if Indian equity markets are currently open (IST Mon-Fri minus NSE holidays).
    """
    from src.trade_guard import is_nse_market_open

    return "OPEN" if is_nse_market_open() else "CLOSED"
