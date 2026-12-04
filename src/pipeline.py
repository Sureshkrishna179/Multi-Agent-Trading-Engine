"""
Multi-Agent Trading Bot — Fail-Closed Guarded DAG Pipeline
==========================================================
Strict privilege separation & execution flow:
  AI Agent Proposal -> Schema & Data Validator ->
  Deterministic Risk & Circuit-Breaker Guard -> Idempotency Check ->
  Execution Engine (Paper/Live) -> Immutable Audit Log.

On ANY ambiguity, stale quote, malformed proposal, or exception, execution
aborts fail-closed (HOLD / REJECTED), logs to audit_logs, and alerts Telegram.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any

from src import config
from src.agents import (
    debate_agent,
    fundamental_agent,
    ml_agent,
    sentiment_agent,
    strategy_agent,
    strategy_optimizer,
    technical_agent,
)
from src.agents.agent_charter import compute_consensus
from src.agents.ml_monitor import get_model_health, log_prediction
from src.analytics.guardrail_roi import record_signal_outcome
from src.database import DatabaseClient, get_db
from src.execution_engine import execute_decision
from src.market_data import fetch_candles_for_analysis, fetch_live_ticker
from src.notifier import TelegramNotifier, get_notifier, truncate_on_word_boundary
from src.security_audit import redact_secrets, sanitize_exception
from src.trade_guard import (
    MarketSnapshot,
    amount_to_usd,
    evaluate_trade_guard,
    record_feed_failure,
)


def _normalize_market(market_type: str) -> str:
    return "NSE" if market_type.lower() in ("indian", "nse") else "CRYPTO"


def propose_trade(
    symbol: str,
    market_type: str,
    df: Any = None,
    current_price: float | None = None,
    snapshot: MarketSnapshot | None = None,
) -> tuple[dict[str, Any], MarketSnapshot, dict[str, Any]]:
    """
    Run the 8-agent analytical DAG and return ONLY a structured trade proposal,
    verified MarketSnapshot, and raw agent telemetry (no DB writes or execution).
    """
    pipeline_start = time.time()
    is_indian = market_type.lower() in ("indian", "nse")
    market_label = _normalize_market(market_type)

    if df is None:
        df = fetch_candles_for_analysis(symbol, market_type)
        if current_price is None and not df.empty:
            current_price = float(df["close"].iloc[-1])
    elif current_price is None and not df.empty:
        current_price = float(df["close"].iloc[-1])

    if df is None or df.empty or current_price is None or current_price <= 0:
        raise ValueError(f"Insufficient valid market data for {symbol} ({market_type}).")

    fetched_at = df.attrs.get("fetched_at_utc") if hasattr(df, "attrs") else None
    if not isinstance(fetched_at, datetime):
        fetched_at = datetime.now(timezone.utc)
    prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else float(current_price)

    verified_snapshot = snapshot or MarketSnapshot(
        symbol=symbol,
        price=float(current_price),
        prev_close=prev_close,
        timestamp_utc=fetched_at,
    )

    # Parallel DAG Layer (Agents 1, 2, 5, 7, 8)
    parallel_results: dict[str, Any] = {}

    def _run_technical() -> tuple[str, dict[str, Any]]:
        return ("agent_1_technical", technical_agent.analyze(df.copy(), symbol))

    def _run_sentiment() -> tuple[str, dict[str, Any]]:
        return (
            "agent_2_sentiment",
            sentiment_agent.analyze(symbol=symbol, market_type="indian" if is_indian else "crypto"),
        )

    def _run_fundamental() -> tuple[str, dict[str, Any]]:
        return (
            "agent_5_fundamental",
            fundamental_agent.analyze(symbol=symbol, market_type="indian" if is_indian else "crypto"),
        )

    def _run_ml() -> tuple[str, dict[str, Any]]:
        return ("agent_7_ml", ml_agent.analyze(df.copy(), symbol))

    def _run_optimizer() -> tuple[str, dict[str, Any]]:
        return (
            "agent_8_optimizer",
            strategy_optimizer.prune_strategies(df.copy(), market_type="indian" if is_indian else "crypto"),
        )

    task_result_keys = {
        "_run_technical": "agent_1_technical",
        "_run_sentiment": "agent_2_sentiment",
        "_run_fundamental": "agent_5_fundamental",
        "_run_ml": "agent_7_ml",
        "_run_optimizer": "agent_8_optimizer",
    }
    parallel_tasks = [
        _run_technical,
        _run_sentiment,
        _run_fundamental,
        _run_ml,
        _run_optimizer,
    ]

    executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="agent")
    try:
        futures = {executor.submit(task): task.__name__ for task in parallel_tasks}
        done, pending = wait(futures.keys(), timeout=25.0)
        for future in done:
            task_name = futures[future]
            try:
                key, result = future.result()
                parallel_results[key] = result
            except Exception as exc:
                print(f"   ❌ Parallel agent '{task_name}' failed: {redact_secrets(str(exc))}")
                result_key = task_result_keys[task_name]
                parallel_results[result_key] = _get_fallback(task_name)
        for future in pending:
            future.cancel()
            task_name = futures[future]
            print(f"   ❌ Parallel agent '{task_name}' timed out after 25s")
            result_key = task_result_keys[task_name]
            parallel_results[result_key] = _get_fallback(task_name)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    tech_result = parallel_results.get("agent_1_technical", {})
    sent_result = parallel_results.get("agent_2_sentiment", {})
    fund_result = parallel_results.get("agent_5_fundamental", {})
    ml_result = parallel_results.get("agent_7_ml", {})
    opt_result = parallel_results.get("agent_8_optimizer", {})

    # Sequential Layer: Agent 3 -> Agent 6 -> Mathematical Consensus
    df_enriched = technical_agent.compute_indicators(df.copy())
    strat_result = strategy_agent.analyze(
        tech_result,
        sent_result,
        current_price,
        df=df_enriched,
        market_type=("indian" if is_indian else "crypto"),
    )
    debate_result = debate_agent.debate(
        symbol,
        tech_result,
        sent_result,
        strat_result,
        fund_result,
        ml_data=ml_result,
        opt_data=opt_result,
    )

    raw_results: dict[str, Any] = {
        "symbol": symbol,
        "market_type": market_type,
        "agent_1_technical": tech_result,
        "agent_2_sentiment": sent_result,
        "agent_5_fundamental": fund_result,
        "agent_7_ml": ml_result,
        "agent_8_optimizer": opt_result,
        "agent_3_strategy": strat_result,
        "agent_6_debate": debate_result,
    }
    consensus = compute_consensus(raw_results)

    action = str(consensus.get("consensus_action", "HOLD")).upper()
    stop_loss = strat_result.get("stop_loss")
    take_profit = strat_result.get("take_profit")

    if not stop_loss and action in ("BUY", "SELL"):
        atr = tech_result.get("indicators", {}).get("atr_14")
        if atr and atr > 0:
            if action == "BUY":
                stop_loss = config.round_price(max(1e-10, current_price - (atr * 2)))
                take_profit = config.round_price(current_price + (atr * 4))
            else:
                stop_loss = config.round_price(current_price + (atr * 2))
                take_profit = config.round_price(max(1e-10, current_price - (atr * 4)))
        elif action == "BUY":
            stop_loss = config.round_price(current_price * 0.98)
            take_profit = config.round_price(current_price * 1.04)
        else:
            stop_loss = config.round_price(current_price * 1.02)
            take_profit = config.round_price(current_price * 0.96)
    elif action == "HOLD":
        stop_loss = stop_loss or config.round_price(current_price * 0.98)
        take_profit = take_profit or config.round_price(current_price * 1.04)

    confidence = float(consensus.get("confidence", 0.0))
    raw_weighted_score = float(consensus.get("consensus_score", 0.0))
    momentum_score = abs(raw_weighted_score)
    judge_summary = truncate_on_word_boundary(str(debate_result.get("judge_decision", "N/A")), max_len=160)
    reasoning = (
        f"Weighted Consensus: {consensus.get('strength', 'WEAK')} {action} "
        f"(Score: {raw_weighted_score:.2f}) | Judge: {judge_summary}"
    )

    sent_score = float(sent_result.get("sentiment_score", 50.0) or 50.0)
    sent_action = "BUY" if sent_score >= 60 else ("SELL" if sent_score <= 40 else "HOLD")
    tech_score_val = float(tech_result.get("technical_score", 0.0) or 0.0)
    tech_sig = str(
        tech_result.get("signal")
        or ("BUY" if tech_score_val > 0.15 else ("SELL" if tech_score_val < -0.15 else "HOLD"))
    ).upper()
    agent_votes = {
        "technical": tech_sig,
        "sentiment": sent_action,
        "fundamental": str(fund_result.get("recommendation", "HOLD")).upper(),
        "ml": str(ml_result.get("action", "HOLD")).upper(),
        "strategy": str(strat_result.get("action", "HOLD")).upper(),
    }

    proposal_dict: dict[str, Any] = {
        "symbol": symbol,
        "market": market_label,
        "action": action,
        "entry_price": config.round_price(current_price),
        "analysis_price": config.round_price(current_price),
        "stop_loss": config.round_price(stop_loss),
        "take_profit": config.round_price(take_profit),
        "confidence": max(0.0, min(1.0, confidence)),
        "momentum_score": round(momentum_score, 4),
        "weighted_score": round(raw_weighted_score, 4),
        "reasoning": reasoning,
        "risk_level": "MEDIUM" if confidence < 0.3 else "LOW",
    }

    ml_action = ml_result.get("action", "HOLD")
    if ml_action != "HOLD":
        log_prediction(symbol, ml_action, current_price)

    raw_results["consensus"] = consensus
    raw_results["agent_votes"] = agent_votes
    raw_results["ml_health"] = get_model_health()
    raw_results["pipeline_time_seconds"] = round(time.time() - pipeline_start, 2)
    return proposal_dict, verified_snapshot, raw_results


def _compute_portfolio_unrealized_usd(db: DatabaseClient) -> float:
    """Compute live floating unrealized PnL in USD across OPEN positions (best-effort)."""
    try:
        positions = db.get_open_positions()
    except Exception:
        return 0.0
    total_usd = 0.0
    for pos in positions:
        sym = str(pos.get("symbol", ""))
        mkt = str(pos.get("market", "CRYPTO")).upper()
        entry = float(pos.get("entry_price", 0.0) or 0.0)
        qty = float(pos.get("quantity", 0.0) or 0.0)
        side = str(pos.get("side", "BUY")).upper()
        if not sym or entry <= 0 or qty <= 0:
            continue
        try:
            q = fetch_live_ticker(sym, "indian" if mkt == "NSE" else "crypto", fallback_prev_close=entry)
            live_px = float(q["live_price"])
        except Exception:
            continue
        gross = (entry - live_px) * qty if side == "SELL" else (live_px - entry) * qty
        total_usd += amount_to_usd(mkt, gross)
    return round(total_usd, 4)


def run_guarded_pipeline(
    symbol: str,
    market_type: str,
    df: Any = None,
    current_price: float | None = None,
    snapshot: MarketSnapshot | None = None,
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
    idempotency_key: str | None = None,
    live_client: Any = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Execute the complete fail-closed deterministic trading pipeline:
      AI Proposal -> Fresh Live Spot Quote -> Price-Drift & TradeGuard ->
      Idempotency Check -> Execution Engine -> Immutable Audit & Signal Outcomes.
    """
    active_db = db or get_db()
    active_notifier = notifier or get_notifier()

    try:
        proposal_dict, verified_snapshot, raw_results = propose_trade(
            symbol=symbol,
            market_type=market_type,
            df=df,
            current_price=current_price,
            snapshot=snapshot,
        )

        decision = None
        if snapshot is None and proposal_dict.get("action") in ("BUY", "SELL"):
            try:
                live_quote = fetch_live_ticker(
                    symbol=symbol,
                    market_type=market_type,
                    fallback_prev_close=verified_snapshot.prev_close,
                )
                verified_snapshot = MarketSnapshot(
                    symbol=symbol,
                    price=float(live_quote["live_price"]),
                    prev_close=float(live_quote["prev_close"]),
                    timestamp_utc=live_quote["live_timestamp_utc"],
                )
                proposal_dict["entry_price"] = config.round_price(live_quote["live_price"])
            except Exception as feed_exc:
                decision = record_feed_failure(
                    f"Live spot quote unreachable for {symbol}: {redact_secrets(str(feed_exc))}",
                    symbol,
                    active_db,
                    notifier=active_notifier,
                )

        if decision is None:
            unrealized_usd = _compute_portfolio_unrealized_usd(active_db) if snapshot is None else 0.0
            decision = evaluate_trade_guard(
                raw_proposal=proposal_dict,
                snapshot=verified_snapshot,
                db=active_db,
                notifier=active_notifier,
                idempotency_key=idempotency_key,
                now_utc=now_utc,
                unrealized_pnl=unrealized_usd,
            )

        abs_score = abs(float(proposal_dict.get("weighted_score", 0.0) or 0.0))
        near_floor = max(0.0, config.MIN_CONVICTION_SCORE - config.NEAR_MISS_CONVICTION_BAND)
        agent_votes = raw_results.get("agent_votes") or {}

        if not decision.approved and proposal_dict.get("action") in ("BUY", "SELL"):
            outcome_type = (
                "NEAR_MISS"
                if (decision.action == "SWITCH_SKIPPED" or near_floor <= abs_score < config.MIN_CONVICTION_SCORE)
                else "REJECTED"
            )
            record_signal_outcome(
                active_db,
                proposal_dict,
                outcome_type,
                decision.reason,
                agent_votes=agent_votes,
            )
        elif proposal_dict.get("action") == "HOLD" and near_floor <= abs_score < config.MIN_CONVICTION_SCORE:
            record_signal_outcome(
                active_db,
                proposal_dict,
                "NEAR_MISS",
                f"Borderline conviction ({abs_score:.2f} in near-miss band)",
                agent_votes=agent_votes,
            )

        execution = execute_decision(
            decision=decision,
            db=active_db,
            notifier=active_notifier,
            live_client=live_client,
            now_utc=now_utc,
        )

        raw_results["proposal"] = proposal_dict
        raw_results["guard_decision"] = decision.model_dump()
        raw_results["execution"] = execution
        raw_results["agent_4_risk_execution"] = {
            "risk_validation": {
                "approved": decision.approved,
                "action": decision.action,
                "veto_reasons": [] if decision.approved else [decision.reason],
                "position_size": decision.quantity,
                "entry_price": proposal_dict["entry_price"],
                "stop_loss": proposal_dict["stop_loss"],
                "take_profit": proposal_dict["take_profit"],
            },
            "execution": execution,
        }
        return raw_results

    except Exception as exc:
        clean_err = redact_secrets(str(exc))
        err_trace = sanitize_exception(exc)
        err_count = active_db.increment_consecutive_errors(clean_err)
        active_db.insert_audit_log(
            event_type="API_ERROR",
            severity="CRITICAL",
            symbol=symbol,
            details={"error": clean_err, "consecutive_errors": err_count, "traceback": err_trace[:1000]},
        )
        active_notifier.notify_critical_alert(
            f"Pipeline Fail-Closed Abort (#{err_count})",
            symbol,
            clean_err,
        )
        return {
            "symbol": symbol,
            "market_type": market_type,
            "consensus": {"consensus_action": "HOLD", "consensus_score": 0.0, "confidence": 0.0, "strength": "WEAK"},
            "execution": {"executed": False, "action": "HOLD", "reason": clean_err},
            "agent_4_risk_execution": {
                "risk_validation": {
                    "approved": False,
                    "action": "HOLD",
                    "veto_reasons": [clean_err],
                    "position_size": 0,
                },
                "execution": {"executed": False, "reason": clean_err},
            },
        }


def run_pipeline(
    symbol: str,
    market_type: str,
    df: Any = None,
    current_price: float | None = None,
) -> dict[str, Any]:
    """Backward-compatible entrypoint routing strictly through the fail-closed guarded pipeline."""
    return run_guarded_pipeline(
        symbol=symbol,
        market_type=market_type,
        df=df,
        current_price=current_price,
    )


def _get_fallback(task_name: str) -> dict[str, Any]:
    """Safe fallback values if a parallel agent crashes."""
    fallbacks: dict[str, dict[str, Any]] = {
        "_run_technical": {"trend": "N/A", "technical_score": 0.0},
        "_run_sentiment": {"sentiment_score": 50, "sentiment_label": "NEUTRAL"},
        "_run_fundamental": {"recommendation": "HOLD"},
        "_run_ml": {"action": "HOLD", "confidence": 0.0},
        "_run_optimizer": {
            "pruned": 0,
            "total_tested": 0,
            "active_alpha_strategies": 0,
        },
    }
    return fallbacks.get(task_name, {})
