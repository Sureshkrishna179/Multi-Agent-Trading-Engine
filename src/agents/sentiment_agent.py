"""
Agent 2: Multi-Source Sentiment Aggregator
==========================================
Pulls sentiment from News, Reddit, Twitter, and Crypto sources.
Combines scores using weighted averages defined in config.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import time
from typing import Any

# Import active sources to trigger registration
import src.agents.sentiment_sources.coingecko_source  # noqa: F401
import src.agents.sentiment_sources.news_rss  # noqa: F401
from src import config
from src.agents.sentiment_sources import SentimentSourceRegistry


def analyze(symbol: str, market_type: str = "indian") -> dict[str, Any]:
    """
    Main entry point for Agent 2.
    Queries all registered sources concurrently and computes a weighted final score.
    """
    print("   → Agent 2: Gathering sentiment from multi-source network...")

    active_sources = [
        source
        for source in SentimentSourceRegistry.get_all()
        if not (source.category == "community" and market_type != "crypto")
    ]
    results = []

    category_scores = {}
    category_counts = {}

    if active_sources:
        pool = ThreadPoolExecutor(max_workers=min(4, len(active_sources)))
        try:
            futures = {
                pool.submit(source.evaluate, symbol, market_type): source
                for source in active_sources
            }
            done, pending = wait(futures.keys(), timeout=6.5)
            for future in done:
                source = futures[future]
                try:
                    res = future.result()
                except Exception as e:
                    res = {
                        "score": None,
                        "source": source.name,
                        "category": source.category,
                        "data_points": 0,
                        "status": f"ERROR: {e}",
                    }
                results.append(res)
                if res.get("score") is not None:
                    cat = res["category"]
                    category_scores[cat] = category_scores.get(cat, 0.0) + res["score"]
                    category_counts[cat] = category_counts.get(cat, 0) + 1
            for future in pending:
                future.cancel()
                source = futures[future]
                results.append(
                    {
                        "score": None,
                        "source": source.name,
                        "category": source.category,
                        "data_points": 0,
                        "status": "TIMEOUT",
                    }
                )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    # Average scores within each category
    final_category_scores = {}
    for cat, total_cat_score in category_scores.items():
        if category_counts[cat] > 0:
            final_category_scores[cat] = total_cat_score / category_counts[cat]

    # Apply global weights
    total_weight = 0.0
    final_score = 0.0

    for cat, score in final_category_scores.items():
        weight = config.SENTIMENT_WEIGHTS.get(cat, 0.1)  # Default 10% if unknown
        final_score += score * weight
        total_weight += weight

    if total_weight > 0:
        final_score = final_score / total_weight
    else:
        final_score = 50.0  # Neutral fallback

    # Check for extreme shock
    sentiment_label = "NEUTRAL"
    if final_score < 20:
        sentiment_label = "EXTREME_PANIC"
    elif final_score < 40:
        sentiment_label = "BEARISH"
    elif final_score > 80:
        sentiment_label = "EXTREME_GREED"
    elif final_score > 60:
        sentiment_label = "BULLISH"

    live_sources = [r for r in results if r.get("score") is not None]
    dead_sources = [r["source"] for r in results if r.get("score") is None]

    return {
        "sentiment_score": round(final_score, 2),
        "sentiment_label": sentiment_label,
        "category_breakdown": final_category_scores,
        "sources_polled": len(results),
        "live_sources": len(live_sources),
        "blocked_sources": dead_sources,  # Transparent: show which scrapers had no data
        "headlines_analyzed": sum(r.get("data_points", 0) for r in results),
        "narrative_summary": (
            f"Live data from {len(live_sources)}/{len(results)} sources. "
            f"Score: {final_score:.1f}/100. Label: {sentiment_label}. "
            + (
                f"Blocked/Empty: {', '.join(dead_sources)}."
                if dead_sources
                else "All sources live."
            )
        ),
    }
