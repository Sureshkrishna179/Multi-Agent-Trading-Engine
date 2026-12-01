"""
Guardrail ROI & Near-Miss Watchlist Radar
=========================================
Logs TradeGuard rejections (REJECTED) and borderline signals (NEAR_MISS) to Supabase
signal_outcomes, runs a 24h delayed mark-to-market check to quantify avoided losses
and saved fees, and feeds both the 15:45 IST summary and Gradio Research Radar.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from src import config
from src.connectors import crypto_market, indian_market
from src.database import DatabaseClient
from src.security_audit import redact_secrets
from src.trade_guard import amount_to_usd, estimate_round_trip_cost

logger = logging.getLogger(__name__)


def compute_avoided_pnl_with_fees(outcome_row: dict[str, Any], price_24h: float) -> float:
    """
    Compute losses & round-trip fees avoided (positive = guard saved capital).
    Uses synthetic standard position size based on configured wallet & MAX_POSITION_SIZE_PCT.
    """
    entry_price = float(outcome_row.get("entry_price", 0.0) or 0.0)
    if entry_price <= 0 or price_24h <= 0:
        return 0.0

    market = str(outcome_row.get("market", "CRYPTO")).upper()
    side = str(outcome_row.get("proposed_side", "BUY")).upper()

    base_wallet = config.DEFAULT_PAPER_CASH_INR if market == "NSE" else config.DEFAULT_PAPER_CASH_USDT
    target_notional = base_wallet * config.MAX_POSITION_SIZE_PCT
    qty = target_notional / entry_price
    round_trip_cost = estimate_round_trip_cost(market, target_notional)

    if side == "SELL":
        gross_pnl = (entry_price - float(price_24h)) * qty
    else:
        gross_pnl = (float(price_24h) - entry_price) * qty

    net_hypothetical_pnl = gross_pnl - round_trip_cost
    # Avoided loss is the negative of net hypothetical PnL (saving money when trade lost after fees)
    return round(-net_hypothetical_pnl, 4)


def record_signal_outcome(
    db: DatabaseClient,
    proposal: dict[str, Any],
    outcome_type: str,
    block_reason: str,
    agent_votes: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Safely record a REJECTED or NEAR_MISS outcome in signal_outcomes."""
    try:
        score = proposal.get("weighted_score")
        if score is None:
            score = proposal.get("momentum_score", 0.0)
        record = {
            "symbol": str(proposal.get("symbol", "UNKNOWN")),
            "market": str(proposal.get("market", "CRYPTO")).upper(),
            "proposed_side": str(proposal.get("action", "HOLD")).upper(),
            "entry_price": float(proposal.get("entry_price", 0.0) or 0.0),
            "stop_loss": float(proposal.get("stop_loss", 0.0) or 0.0),
            "take_profit": float(proposal.get("take_profit", 0.0) or 0.0),
            "conviction_score": float(score or 0.0),
            "outcome_type": outcome_type,
            "block_reason": str(block_reason)[:400],
            "agent_votes": agent_votes or {},
            "checked_24h": False,
        }
        return db.insert_signal_outcome(record)
    except Exception as exc:
        logger.warning("Failed to record signal outcome: %s", redact_secrets(str(exc)))
        return None


def _default_price_fetcher(symbol: str, market: str) -> float:
    if market.upper() == "NSE":
        return float(indian_market.get_current_price(symbol))
    return float(crypto_market.get_current_price(symbol))


def evaluate_pending_signal_outcomes(
    db: DatabaseClient,
    price_fetcher: Callable[[str, str], float] | None = None,
    older_than_hours: int = 24,
) -> dict[str, Any]:
    """Evaluate unchecked outcomes older than 24h and store avoided_pnl_with_fees."""
    fetcher = price_fetcher or _default_price_fetcher
    pending = db.get_unchecked_signal_outcomes(older_than_hours=older_than_hours, limit=100)
    updated = 0
    for row in pending:
        row_id = row.get("id")
        symbol = str(row.get("symbol", ""))
        market = str(row.get("market", "CRYPTO"))
        if not row_id or not symbol:
            continue
        try:
            current_price = float(fetcher(symbol, market))
            avoided = compute_avoided_pnl_with_fees(row, current_price)
            db.update_signal_outcome(
                str(row_id),
                {
                    "checked_24h": True,
                    "price_24h": current_price,
                    "avoided_pnl_with_fees": avoided,
                },
            )
            updated += 1
        except Exception as exc:
            logger.warning("24h outcome check failed for %s: %s", symbol, redact_secrets(str(exc)))
    return {"pending": len(pending), "updated": updated}


def get_guardrail_roi_summary(db: DatabaseClient) -> dict[str, Any]:
    """Compute cumulative Guardrail ROI (INR/USDT/USD equivalent) and Top Near-Miss setups."""
    all_rows = db.get_signal_outcomes(limit=200)
    checked = [r for r in all_rows if r.get("checked_24h")]
    near_misses = [r for r in all_rows if r.get("outcome_type") == "NEAR_MISS"]

    avoided_inr = sum(
        float(r.get("avoided_pnl_with_fees") or 0.0)
        for r in checked
        if str(r.get("market", "")).upper() == "NSE"
    )
    avoided_usdt = sum(
        float(r.get("avoided_pnl_with_fees") or 0.0)
        for r in checked
        if str(r.get("market", "")).upper() != "NSE"
    )
    total_usd_equiv = avoided_usdt + amount_to_usd("NSE", avoided_inr)

    near_misses_sorted = sorted(
        near_misses,
        key=lambda r: abs(float(r.get("conviction_score") or 0.0)),
        reverse=True,
    )
    return {
        "total_logged": len(all_rows),
        "checked_count": len(checked),
        "avoided_inr": round(avoided_inr, 2),
        "avoided_usdt": round(avoided_usdt, 4),
        "avoided_usd_equiv": round(total_usd_equiv, 2),
        "top_near_misses": near_misses_sorted[:10],
    }
