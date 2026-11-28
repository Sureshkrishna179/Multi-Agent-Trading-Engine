"""
Crypto Market Connector
========================
Fetches OHLCV data and current prices for cryptocurrency trading pairs
using the CCXT library, which provides a unified API across 100+ exchanges
(Binance, Delta Exchange India, Bybit, KuCoin, etc.).
"""

import threading
from typing import Any
import ccxt
import pandas as pd
from src import config

_EXCHANGE_CACHE: dict[str, ccxt.Exchange] = {}
_EXCHANGE_FAILURES: dict[str, float] = {}
_EXCHANGE_LOCK = threading.Lock()
FALLBACK_EXCHANGES = ["kucoin", "okx", "gateio", "bybit", "kraken"]


def _get_exchange(exchange_name: str = "kucoin") -> ccxt.Exchange:
    """
    Initialize (and cache) a CCXT exchange instance with markets pre-loaded.
    """
    key = exchange_name.lower()
    with _EXCHANGE_LOCK:
        if key in _EXCHANGE_CACHE:
            return _EXCHANGE_CACHE[key]

        # Map logical exchange names to ccxt module attributes (ccxt 4.x uses 'gate' for gateio)
        ccxt_attr_map = {
            "binance": "binance",
            "bybit": "bybit",
            "kucoin": "kucoin",
            "okx": "okx",
            "gateio": "gate",
            "gate": "gate",
            "kraken": "kraken",
        }

        attr_name = ccxt_attr_map.get(key, "kucoin")
        exchange_class = getattr(ccxt, attr_name, None) or ccxt.kucoin

        api_key = ""
        api_secret = ""
        if key == "binance":
            api_key = config.BINANCE_API_KEY
            api_secret = config.BINANCE_API_SECRET

        exchange_config: dict[str, Any] = {"enableRateLimit": True, "timeout": 5000}
        if api_key and api_secret:
            exchange_config["apiKey"] = api_key
            exchange_config["secret"] = api_secret

        instance = exchange_class(exchange_config)  # type: ignore[arg-type]
        instance.load_markets()
        _EXCHANGE_CACHE[key] = instance
        return instance


def _candidate_exchanges(primary: str) -> list[str]:
    import time
    now = time.time()
    ordered = [primary.lower()] + [ex for ex in FALLBACK_EXCHANGES if ex != primary.lower()]
    # Skip exchanges that had connection-level failures in the last 5 minutes
    active = [ex for ex in ordered if now - _EXCHANGE_FAILURES.get(ex, 0) > 300]
    return active or ordered


def _mark_exchange_failure(ex_name: str, err: Exception):
    import time
    if isinstance(err, (ccxt.NetworkError, ccxt.ExchangeNotAvailable, ccxt.RequestTimeout)):
        _EXCHANGE_FAILURES[ex_name] = time.time()


def fetch_ohlcv(
    symbol: str,
    exchange_name: str = "kucoin",
    timeframe: str = "1d",
    limit: int = 60,
) -> pd.DataFrame:
    """
    Fetch historical OHLCV data for a crypto trading pair.
    Falls back across public exchanges if the primary exchange fails or blocks a region.
    """
    last_err = None
    for ex_name in _candidate_exchanges(exchange_name):
        try:
            exchange = _get_exchange(ex_name)
            if getattr(exchange, "symbols", None) and symbol not in exchange.symbols:
                continue
            raw = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            if raw:
                df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
                df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
                df.set_index("timestamp", inplace=True)
                return df
        except Exception as e:
            _mark_exchange_failure(ex_name, e)
            last_err = e
            continue

    raise ValueError(f"No OHLCV data returned for {symbol}: {last_err}")


def get_current_price(
    symbol: str,
    exchange_name: str = "kucoin",
) -> float:
    """
    Get the latest ticker price for a crypto trading pair.
    """
    last_err = None
    for ex_name in _candidate_exchanges(exchange_name):
        try:
            exchange = _get_exchange(ex_name)
            if getattr(exchange, "symbols", None) and symbol not in exchange.symbols:
                continue
            ticker = exchange.fetch_ticker(symbol)
            price = ticker.get("last") or ticker.get("close")
            if price is not None:
                return float(price)
        except Exception as e:
            _mark_exchange_failure(ex_name, e)
            last_err = e
            continue

    raise ValueError(f"Could not fetch price for {symbol}: {last_err}")


def get_market_status() -> str:
    """
    Crypto markets are 24/7 — always open.

    Returns:
        Always returns "OPEN".
    """
    return "OPEN"
