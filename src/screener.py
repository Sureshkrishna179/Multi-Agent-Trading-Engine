"""
Universe Screener — 3-Step Funnel + Macro News Gate
===================================================
Efficiently screens 50+ Indian stocks and 50+ crypto pairs without
melting CPU or wasting Gemini API calls.

Architecture:
    Step 0: Macro News Pulse (fast RSS + Crypto Fear & Greed, 0 Gemini cost)
    Step 1: Bulk data fetch (1d for Indian NSE swings, 4h for 24/7 Crypto)
    Step 2: Fast bidirectional math screen (LONG & SHORT 1-2 day setups, ~50ms)
    Step 3: Returns Top 5 high-potential picks for selective 8-Agent + Gemini analysis

Memory Usage: ~25 MB for 50 tickers.
CPU Time: < 2 seconds for the entire 50-ticker screen.
"""

import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

try:
    import httpx
except ImportError:
    httpx = None

try:
    import feedparser
except ImportError:
    feedparser = None

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

from src import config
from src.connectors import crypto_market, indian_market

POSITIVE_NEWS = {
    "surge",
    "jump",
    "rally",
    "buy",
    "growth",
    "profit",
    "bull",
    "high",
    "upgrade",
    "outperform",
    "breakout",
    "gain",
    "record",
    "boom",
    "soar",
}
NEGATIVE_NEWS = {
    "crash",
    "plunge",
    "sell",
    "loss",
    "bear",
    "low",
    "downgrade",
    "underperform",
    "scam",
    "hack",
    "slump",
    "drop",
    "fear",
    "panic",
    "liquidation",
}


def get_macro_news_pulse(market_type: str = "indian") -> dict:
    """
    Fast macro headline & market sentiment check BEFORE running stock/coin deep scans.
    Uses free RSS feeds and Crypto Fear & Greed (0 Gemini API cost, capped at ~3s).
    """
    if market_type == "indian":
        feeds = [
            config.NEWS_RSS_FEEDS.get("moneycontrol"),
            config.NEWS_RSS_FEEDS.get("economic_times_markets"),
            config.NEWS_RSS_FEEDS.get("livemint_markets"),
        ]
    else:
        feeds = [
            config.NEWS_RSS_FEEDS.get("cryptopanic"),
        ]

    feeds = [f for f in feeds if f]
    headlines = []
    pos_hits = 0
    neg_hits = 0

    def _fetch_text(url: str, timeout: float = 3.0) -> str | None:
        if httpx is not None:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.get(url, headers={"User-Agent": "TradingBot/2.0"})
                return resp.text if resp.status_code == 200 else None
        req = Request(url, headers={"User-Agent": "TradingBot/2.0"})
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")

    def _fetch_feed(url: str):
        items = []
        try:
            body = _fetch_text(url, timeout=3.0)
            if not body:
                return items
            if feedparser is not None:
                parsed = feedparser.parse(body)
                for entry in parsed.entries[:8]:
                    raw_title = getattr(entry, "title", "")
                    title = (
                        BeautifulSoup(raw_title, "html.parser").get_text().strip()
                        if BeautifulSoup is not None
                        else raw_title.strip()
                    )
                    if title:
                        items.append(title)
            else:
                root = ET.fromstring(body)
                for title_el in root.findall(".//item/title")[:8]:
                    if title_el.text:
                        items.append(title_el.text.strip())
        except Exception:
            pass
        return items

    with ThreadPoolExecutor(max_workers=4) as pool:
        for items in pool.map(_fetch_feed, feeds):
            headlines.extend(items)

    for hl in headlines:
        words = set(hl.lower().replace(",", "").replace(".", "").split())
        if words.intersection(POSITIVE_NEWS):
            pos_hits += 1
        if words.intersection(NEGATIVE_NEWS):
            neg_hits += 1

    # Optional fast Fear & Greed index for Crypto
    fear_greed_val = None
    if market_type == "crypto":
        try:
            import json as _json

            body = _fetch_text("https://api.alternative.me/fng/?limit=1", timeout=2.5)
            if body:
                data = _json.loads(body).get("data", [])
                if data:
                    fear_greed_val = int(data[0]["value"])
        except Exception:
            pass

    total_hits = pos_hits + neg_hits
    if total_hits > 0:
        rss_score = (pos_hits / total_hits) * 100.0
    else:
        rss_score = 50.0

    if fear_greed_val is not None:
        macro_score = round((rss_score * 0.5) + (fear_greed_val * 0.5), 1)
    else:
        macro_score = round(rss_score, 1)

    if macro_score >= 60:
        regime = "RISK-ON (BULLISH)"
    elif macro_score <= 40:
        regime = "RISK-OFF / SELLOFF (BEARISH)"
    else:
        regime = "MIXED / NEUTRAL"

    return {
        "market": market_type,
        "score": macro_score,
        "regime": regime,
        "fear_greed": fear_greed_val,
        "headlines_scanned": len(headlines),
        "top_headlines": headlines[:3],
    }


def _bulk_fetch_indian(
    symbols: list[str],
    period_days: int = 120,
    interval: str = "1d",
) -> dict[str, pd.DataFrame]:
    """
    Fetch OHLCV data for all Indian tickers using yfinance batch download.
    yfinance.download() with multiple tickers makes a SINGLE combined HTTP request.
    """
    import yfinance as yf

    print(
        f"   📡 Bulk fetching {len(symbols)} Indian stocks ({interval} bars, single API call)..."
    )
    start = time.time()

    try:
        raw = yf.download(
            tickers=symbols,
            period=f"{period_days}d",
            interval=interval,
            group_by="ticker",
            threads=True,
            progress=False,
        )
    except Exception as e:
        print(f"   ⚠️ Bulk fetch failed ({e}), falling back to individual fetches...")
        return _fallback_individual_fetch_indian(symbols, period_days, interval=interval)

    if raw is None or raw.empty:
        return _fallback_individual_fetch_indian(symbols, period_days, interval=interval)

    result = {}
    is_multi = isinstance(raw.columns, pd.MultiIndex)
    for sym in symbols:
        try:
            if len(symbols) == 1 and not is_multi:
                df = raw.copy()
            elif is_multi:
                if sym not in raw.columns.get_level_values(0):
                    continue
                df = raw[sym].copy()
            else:
                df = raw.copy()
            df.columns = [col.lower() for col in df.columns]
            essential = [
                c for c in ["open", "high", "low", "close", "volume"] if c in df.columns
            ]
            df = pd.DataFrame(df[essential]).dropna()
            if len(df) >= 20:
                result[sym] = df
        except Exception:
            pass

    if not result:
        return _fallback_individual_fetch_indian(symbols, period_days, interval=interval)

    elapsed = time.time() - start
    print(f"   ✅ Fetched {len(result)}/{len(symbols)} stocks in {elapsed:.1f}s")
    return result


def _fallback_individual_fetch_indian(
    symbols: list[str],
    period_days: int,
    interval: str = "1d",
) -> dict[str, pd.DataFrame]:
    """Fallback: fetch each ticker individually if batch fails."""
    result = {}
    for sym in symbols:
        try:
            df = indian_market.fetch_ohlcv(sym, period_days=period_days, interval=interval)
            if len(df) >= 20:
                result[sym] = df
        except Exception:
            pass
    return result


def _bulk_fetch_crypto(
    symbols: list[str],
    timeframe: str = "4h",
    limit: int = 120,
) -> dict[str, pd.DataFrame]:
    """
    Fetch 4-hour (4h) OHLCV data for all crypto tickers using CCXT.
    4h bars (~20 days) react quickly to 24/7 global news while supporting 1-2 day swings.
    """
    print(
        f"   📡 Fetching {len(symbols)} crypto pairs ({timeframe} bars, parallel threads)..."
    )
    start = time.time()

    result = {}

    def _fetch_one(sym):
        try:
            df = crypto_market.fetch_ohlcv(sym, timeframe=timeframe, limit=limit)
            if len(df) >= 20:
                return sym, df
        except Exception:
            pass
        return sym, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_fetch_one, s): s for s in symbols}
        for f in as_completed(futures):
            sym, df = f.result()
            if df is not None:
                result[sym] = df

    elapsed = time.time() - start
    print(f"   ✅ Fetched {len(result)}/{len(symbols)} crypto pairs in {elapsed:.1f}s")
    return result


def _compute_screen_score(df: pd.DataFrame) -> dict | None:
    """
    Bidirectional 1-2 day swing potential screener (supports BOTH LONG and SHORT).
    Evaluates volume surge, price momentum, ATR range expansion, and RSI room-to-run.
    """
    if len(df) < 20:
        return None

    close = np.asarray(df["close"].to_numpy(), dtype=float)
    high = np.asarray(df["high"].to_numpy(), dtype=float)
    low = np.asarray(df["low"].to_numpy(), dtype=float)
    volume = np.asarray(df["volume"].to_numpy(), dtype=float)

    today_close = close[-1]
    prev_close = close[-2]
    if prev_close <= 0:
        return None

    signed_move_pct = ((today_close - prev_close) / prev_close) * 100
    move_pct = abs(signed_move_pct)

    # 3-bar swing momentum
    ref_3 = close[-4] if len(close) >= 4 else close[0]
    mom_3_pct = ((today_close - ref_3) / ref_3) * 100 if ref_3 > 0 else 0.0

    # Volume ratio (latest bar vs 20-bar average)
    avg_vol_20 = np.mean(volume[-20:])
    vol_ratio = volume[-1] / avg_vol_20 if avg_vol_20 > 0 else 1.0

    # ATR-14 expansion (current range / 14-bar ATR)
    daily_ranges = high[-14:] - low[-14:]
    atr_14 = np.mean(daily_ranges)
    today_range = high[-1] - low[-1]
    atr_ratio = today_range / atr_14 if atr_14 > 0 else 1.0

    # Quick RSI-14
    deltas = np.diff(close[-15:])
    gains = np.where(deltas > 0, deltas, 0)
    losses = np.where(deltas < 0, -deltas, 0)
    avg_gain = np.mean(gains) if len(gains) > 0 else 0
    avg_loss = np.mean(losses) if len(losses) > 0 else 0.0001
    rs = avg_gain / avg_loss
    rsi_14 = 100 - (100 / (1 + rs))

    # Determine bidirectional setup bias (LONG vs SHORT)
    # Catch upside breakouts / oversold bounces OR downside breakdowns / overbought rollovers
    if signed_move_pct >= 0:
        setup_bias = "SHORT" if rsi_14 > 78 else "LONG"
    else:
        setup_bias = "LONG" if rsi_14 < 22 else "SHORT"

    # Sweet-spot room-to-run bonus (avoid chasing late exhausted moves)
    room_bonus = 0.0
    if (setup_bias == "LONG" and 48 <= rsi_14 <= 72) or (
        setup_bias == "SHORT" and 28 <= rsi_14 <= 52
    ):
        room_bonus = 0.45
    elif (setup_bias == "LONG" and rsi_14 > 82) or (
        setup_bias == "SHORT" and rsi_14 < 18
    ):
        room_bonus = -0.35

    # Composite 1-2 day swing potential score (capped components prevent single-tick outliers)
    vol_component = min(vol_ratio, 5.0) * 0.40
    move_component = min(move_pct, 12.0) * 0.35
    atr_component = min(atr_ratio, 3.5) * 0.25
    mom_component = min(abs(mom_3_pct), 15.0) * 0.05

    screen_score = max(
        0.0, vol_component + move_component + atr_component + mom_component + room_bonus
    )

    return {
        "volume_ratio": round(float(vol_ratio), 2),
        "move_pct": round(float(move_pct), 2),
        "signed_move_pct": round(float(signed_move_pct), 2),
        "mom_3_pct": round(float(mom_3_pct), 2),
        "atr_ratio": round(float(atr_ratio), 2),
        "rsi_14": round(float(rsi_14), 1),
        "screen_score": round(float(screen_score), 3),
        "latest_price": config.round_price(today_close),
        "direction": "UP" if signed_move_pct >= 0 else "DOWN",
        "setup_bias": setup_bias,
    }


def screen_universe(
    market_type: str = "indian",
    top_n: int | None = None,
    period_days: int = 120,
    include_news: bool = False,
) -> list[dict]:
    """
    Screens the full 50-asset universe for the given market and returns top N picks.
    For Crypto, automatically uses 4h candles (limit=120) to react quickly to 24/7 news.
    """
    if top_n is None:
        top_n = config.SCREENER_TOP_N

    if market_type == "indian" and config.is_nse_intraday_enabled():
        timeframe = config.NSE_INTRADAY_INTERVAL
        effective_days = min(period_days, 30)
    else:
        timeframe = "1d" if market_type == "indian" else "4h"
        effective_days = period_days

    print(f"\n{'=' * 60}")
    print(f"🔍 UNIVERSE SCREENER — {market_type.upper()} MARKET ({timeframe})")
    print(f"{'=' * 60}")

    # Step 1: Bulk Fetch
    if market_type == "indian":
        symbols = config.INDIAN_WATCHLIST
        data_map = _bulk_fetch_indian(symbols, effective_days, interval=timeframe)
    else:
        symbols = config.CRYPTO_WATCHLIST
        data_map = _bulk_fetch_crypto(symbols, timeframe=timeframe, limit=120)

    if not data_map:
        print("   ❌ No data fetched. Returning empty.")
        return []

    # Step 2: Fast Bidirectional Swing Screen
    print(f"   🧮 Running fast 1-2 day swing screener on {len(data_map)} tickers...")
    screen_start = time.time()

    candidates = []
    for sym, df in data_map.items():
        metrics = _compute_screen_score(df)
        if metrics is None:
            continue

        passes_volume = metrics["volume_ratio"] >= config.SCREENER_MIN_VOLUME_RATIO
        passes_move = metrics["move_pct"] >= config.SCREENER_MIN_MOVE_PCT

        candidates.append(
            {
                "symbol": sym,
                "market_type": market_type,
                "timeframe": timeframe,
                "passed_filter": passes_volume or passes_move,
                "df": df,
                **metrics,
            }
        )

    screen_time = time.time() - screen_start

    # Step 3: Sort and pick top N
    candidates.sort(key=lambda x: (x["passed_filter"], x["screen_score"]), reverse=True)

    top_picks = candidates[:top_n]
    passed_count = sum(1 for c in candidates if c["passed_filter"])

    print(f"   ✅ Screener done in {screen_time:.3f}s")
    print(
        f"   📊 {passed_count}/{len(candidates)} passed filters → Top {len(top_picks)} selected"
    )

    for i, pick in enumerate(top_picks, 1):
        bias_emoji = "🟢 LONG " if pick["setup_bias"] == "LONG" else "🔴 SHORT"
        print(
            f"      #{i} {bias_emoji} | {pick['symbol']:15s} | "
            f"Score: {pick['screen_score']:.2f} | "
            f"Move: {pick['signed_move_pct']:+.2f}% | "
            f"Vol: {pick['volume_ratio']:.1f}x | "
            f"RSI: {pick['rsi_14']:.0f}"
        )

    return top_picks


def screen_with_context(
    market_type: str = "indian",
    top_n: int | None = None,
) -> dict:
    """
    Runs Macro News Pulse + 50-Asset Fast Funnel concurrently and returns
    a complete API-ready dictionary (without modifying legacy screen_universe callers).
    """
    start = time.time()
    if top_n is None:
        top_n = config.SCREENER_TOP_N

    with ThreadPoolExecutor(max_workers=2) as pool:
        news_fut = pool.submit(get_macro_news_pulse, market_type)
        screen_fut = pool.submit(screen_universe, market_type, top_n)
        macro_news = news_fut.result()
        picks = screen_fut.result()

    serialized = []
    for rank, p in enumerate(picks, 1):
        c = dict(p)
        c.pop("df", None)
        c["rank"] = rank
        serialized.append(c)

    total_universe = len(
        config.INDIAN_WATCHLIST if market_type == "indian" else config.CRYPTO_WATCHLIST
    )
    timeframe = "1d" if market_type == "indian" else "4h"

    return {
        "market": market_type,
        "timeframe": timeframe,
        "total_universe": total_universe,
        "screen_time_seconds": round(time.time() - start, 2),
        "macro_news": macro_news,
        "top_picks": serialized,
    }


def screen_all_markets(top_n: int | None = None) -> dict:
    """Screens both Indian and Crypto markets. Returns combined results."""
    return {
        "indian": screen_universe("indian", top_n=top_n),
        "crypto": screen_universe("crypto", top_n=top_n),
    }
