"""
Agent 8: The Alpha Optimizer (Dynamic Backtester & Caching)
=================================================
Runs a fast historical backtest of all registered strategies.
Temporarily blacklists any strategy with a win rate below 50% in the current market regime.
Caches results to disk so your local PC stays fast and cool!
"""

import json
import os
import threading
import time

import pandas as pd

from src.agents import technical_agent
from src.agents.strategies import StrategyRegistry

CACHE_DIR = ".cache"
CACHE_TTL = 24 * 3600  # 24 hours — backtests run once a day, not every scan
_OPT_LOCK = threading.Lock()


def _cache_file(market_type: str) -> str:
    clean_market = (
        "indian"
        if market_type == "indian"
        else ("crypto" if market_type == "crypto" else "default")
    )
    return os.path.join(CACHE_DIR, f"optimizer_cache_{clean_market}.json")


def _load_cache(market_type: str = "default") -> dict | None:
    filepath = _cache_file(market_type)
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if time.time() - data.get("timestamp", 0) < CACHE_TTL:
                return data
        except Exception:
            pass
    return None


def _save_cache(data: dict, market_type: str = "default"):
    os.makedirs(CACHE_DIR, exist_ok=True)
    data["timestamp"] = time.time()
    try:
        with open(_cache_file(market_type), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"   ⚠️ Could not save optimizer cache: {e}")


def prune_strategies(
    df: pd.DataFrame,
    market_type: str = "default",
    force_retest: bool = False,
) -> dict:
    """
    Evaluates all registered strategies on the recent historical window.
    Prunes (blacklists) strategies that lose >50% over >=3 triggered signals.
    Uses per-market disk caching to keep repeat scan overhead near zero.
    """
    print(f"\n⚙️ Agent 8: Running The Alpha Optimizer ({market_type})...")

    with _OPT_LOCK:
        total_registered = StrategyRegistry.count()

        if not force_retest:
            cached = _load_cache(market_type)
            if cached:
                print("   ⚡ Using Cached Optimizer Results (0% CPU).")
                StrategyRegistry.set_blacklist(cached.get("blacklist", []), market_type=market_type)
                return dict(cached["result"])

        if df is None or len(df) < 40:
            print("   ⚠️ Not enough data to run historical optimizer.")
            return {
                "total_tested": total_registered,
                "pruned": 0,
                "active_alpha_strategies": total_registered,
                "blacklist": [],
            }

        # Ensure all strategy modules are registered and compute indicators on a clean copy
        from src.agents import strategy_agent  # noqa: F401

        enriched_df = technical_agent.compute_indicators(df.copy())

        # Instantiate ALL registered strategies directly so previously pruned strategies can recover
        strategies = [cls() for cls in StrategyRegistry._strategies.values()]
        total_strategies = len(strategies)
        print(f"   - Testing {total_strategies} strategies on historical window...")

        win_counts = {s.name: 0 for s in strategies}
        signal_counts = {s.name: 0 for s in strategies}

        lookback = min(20, max(5, len(enriched_df) - 21))
        test_start = len(enriched_df) - lookback - 1

        for i in range(test_start, len(enriched_df) - 1):
            window_df = enriched_df.iloc[: i + 1]
            current_price = window_df.iloc[-1]["close"]
            next_price = enriched_df.iloc[i + 1]["close"]
            actual_move = 1 if next_price > current_price else -1

            for strategy in strategies:
                try:
                    sig = strategy.evaluate(window_df)
                    if sig.triggered and sig.signal in ("BUY", "SELL"):
                        vote = 1 if sig.signal == "BUY" else -1
                        signal_counts[strategy.name] += 1
                        if vote == actual_move:
                            win_counts[strategy.name] += 1
                except Exception:
                    pass

        blacklist = []
        for s in strategies:
            total = signal_counts[s.name]
            if total >= 3:
                win_rate = win_counts[s.name] / total
                if win_rate < 0.50:
                    blacklist.append(s.name)

        StrategyRegistry.set_blacklist(blacklist, market_type=market_type)

        result = {
            "total_tested": total_strategies,
            "pruned": len(blacklist),
            "active_alpha_strategies": total_strategies - len(blacklist),
            "blacklist": blacklist,
        }

        _save_cache({"blacklist": blacklist, "result": result}, market_type=market_type)

        print(
            f"   ✅ Optimizer Complete: Pruned {len(blacklist)} unprofitable strategies."
        )
        return result
