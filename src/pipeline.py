"""
Multi-Agent Trading Bot — Async DAG Execution Pipeline
======================================================
Production-grade pipeline using concurrent execution.

Architecture (Directed Acyclic Graph):
                    ┌─ Agent 1 (Technical)  ─┐
                    ├─ Agent 2 (Sentiment)   ─┤
  Fetch Data ──────>├─ Agent 5 (Fundamental) ─├──> Agent 3 ─> Agent 6 ─> Consensus ─> Agent 4
                    ├─ Agent 7 (ML Brain)    ─┤
                    └─ Agent 8 (Optimizer)   ─┘
                         PARALLEL LAYER              SEQUENTIAL LAYER

Speed: ~3x faster than sequential execution.
"""

import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from src import config
from src.connectors import indian_market, crypto_market
from src.agents import (
    technical_agent,
    sentiment_agent,
    strategy_agent,
    risk_executor_agent,
    fundamental_agent,
    debate_agent,
    ml_agent,
    strategy_optimizer,
)
from src.agents.agent_charter import compute_consensus
from src.agents.ml_monitor import log_prediction, get_model_health


def run_pipeline(
    symbol: str, market_type: str, df=None, current_price: float | None = None
) -> dict:
    """
    Execute the full 8-agent trading pipeline using DAG-based parallel execution.
    """
    pipeline_start = time.time()

    # ══════════════════════════════════════════════════════════════
    # PHASE 0: DATA INGESTION (Reuse pre-fetched data if provided)
    # ══════════════════════════════════════════════════════════════
    if df is None:
        if market_type == "indian":
            df = indian_market.fetch_ohlcv(symbol, period_days=120)
            if current_price is None:
                current_price = (
                    float(df["close"].iloc[-1])
                    if not df.empty
                    else indian_market.get_current_price(symbol)
                )
        else:
            df = crypto_market.fetch_ohlcv(symbol, timeframe="4h", limit=120)
            if current_price is None:
                current_price = (
                    float(df["close"].iloc[-1])
                    if not df.empty
                    else crypto_market.get_current_price(symbol)
                )
    elif current_price is None and not df.empty:
        current_price = float(df["close"].iloc[-1])

    if df is None or df.empty or current_price is None or current_price <= 0:
        raise ValueError(
            f"Insufficient valid market data for {symbol} ({market_type})."
        )

    # ══════════════════════════════════════════════════════════════
    # PHASE 1: PARALLEL AGENT EXECUTION (Non-blocking DAG Layer)
    # ══════════════════════════════════════════════════════════════
    parallel_results = {}

    def _run_technical():
        return ("agent_1_technical", technical_agent.analyze(df.copy(), symbol))

    def _run_sentiment():
        return (
            "agent_2_sentiment",
            sentiment_agent.analyze(symbol=symbol, market_type=market_type),
        )

    def _run_fundamental():
        return (
            "agent_5_fundamental",
            fundamental_agent.analyze(symbol=symbol, market_type=market_type),
        )

    def _run_ml():
        return ("agent_7_ml", ml_agent.analyze(df.copy(), symbol))

    def _run_optimizer():
        return (
            "agent_8_optimizer",
            strategy_optimizer.prune_strategies(df.copy(), market_type=market_type),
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

    with ThreadPoolExecutor(max_workers=5, thread_name_prefix="agent") as executor:
        futures = {executor.submit(task): task.__name__ for task in parallel_tasks}

        for future in as_completed(futures):
            task_name = futures[future]
            try:
                key, result = future.result()
                parallel_results[key] = result
            except Exception as e:
                print(f"   ❌ Parallel agent '{task_name}' failed: {e}")
                result_key = task_result_keys[task_name]
                parallel_results[result_key] = _get_fallback(task_name)

    tech_result = parallel_results.get("agent_1_technical", {})
    sent_result = parallel_results.get("agent_2_sentiment", {})
    fund_result = parallel_results.get("agent_5_fundamental", {})
    ml_result = parallel_results.get("agent_7_ml", {})
    opt_result = parallel_results.get("agent_8_optimizer", {})

    # ══════════════════════════════════════════════════════════════
    # PHASE 2: SEQUENTIAL — Agent 3 (Strategy Selection)
    # ══════════════════════════════════════════════════════════════
    df_enriched = technical_agent.compute_indicators(df.copy())
    strat_result = strategy_agent.analyze(
        tech_result, sent_result, current_price, df=df_enriched
    )

    # ══════════════════════════════════════════════════════════════
    # PHASE 3: SEQUENTIAL — Agent 6 (Bull vs Bear Debate)
    # Depends on: Agents 1, 2, 3, 5 outputs
    # ══════════════════════════════════════════════════════════════
    debate_result = debate_agent.debate(
        symbol, tech_result, sent_result, strat_result, fund_result
    )

    # ══════════════════════════════════════════════════════════════
    # PHASE 4: WEIGHTED CONSENSUS ENGINE
    # All agents have voted. Compute the mathematical consensus.
    # ══════════════════════════════════════════════════════════════
    raw_results = {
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

    # ══════════════════════════════════════════════════════════════
    # PHASE 5: AGENT 4 — RISK GUARDIAN (Final Gatekeeper)
    # Has absolute VETO power over any trade.
    # ══════════════════════════════════════════════════════════════
    # Fallback stop-loss generator
    # If ML/Sentiment force a BUY/SELL consensus, but Strategy agent was HOLD,
    # Strategy agent won't provide a stop-loss. We must generate one so Risk Guardian doesn't veto.
    stop_loss = strat_result.get("stop_loss")
    take_profit = strat_result.get("take_profit")

    if not stop_loss and consensus["consensus_action"] in ["BUY", "SELL"]:
        atr = tech_result.get("indicators", {}).get("atr_14")
        if atr and atr > 0:
            if consensus["consensus_action"] == "BUY":
                stop_loss = config.round_price(max(1e-10, current_price - (atr * 2)))
                take_profit = config.round_price(current_price + (atr * 4))
            else:
                stop_loss = config.round_price(current_price + (atr * 2))
                take_profit = config.round_price(max(1e-10, current_price - (atr * 4)))
        else:
            if consensus["consensus_action"] == "BUY":
                stop_loss = config.round_price(current_price * 0.98)
                take_profit = config.round_price(current_price * 1.04)
            else:
                stop_loss = config.round_price(current_price * 1.02)
                take_profit = config.round_price(current_price * 0.96)

    rr_ratio = strat_result.get("risk_reward_ratio")
    if rr_ratio is None and stop_loss and take_profit and current_price:
        risk_dist = abs(current_price - stop_loss)
        reward_dist = abs(take_profit - current_price)
        if risk_dist > 0:
            rr_ratio = round(reward_dist / risk_dist, 2)

    consensus_proposal = {
        "action": consensus["consensus_action"],
        "confidence": consensus["confidence"],
        "entry_price": config.round_price(current_price),
        "reasoning": (
            f"Weighted Consensus: {consensus['strength']} "
            f"{consensus['consensus_action']} (Score: {consensus['consensus_score']:.2f})"
        ),
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "risk_reward_ratio": rr_ratio,
        "consensus_score": consensus["consensus_score"],
        "consensus_action": f"{consensus['strength']} {consensus['consensus_action']}",
        "debate": {
            "bull": debate_result.get("bull_case", "N/A"),
            "bear": debate_result.get("bear_case", "N/A"),
            "judge": debate_result.get("judge_decision", "N/A"),
            "model_used": debate_result.get("model_used"),
        },
    }

    risk_result = risk_executor_agent.analyze(consensus_proposal, symbol, market_type)

    # ══════════════════════════════════════════════════════════════
    # PHASE 6: MLOPS — Log prediction for drift monitoring
    # ══════════════════════════════════════════════════════════════
    ml_action = ml_result.get("action", "HOLD")
    if ml_action != "HOLD":
        log_prediction(symbol, ml_action, current_price)

    ml_health = get_model_health()

    pipeline_time = time.time() - pipeline_start

    raw_results["consensus"] = consensus
    raw_results["agent_4_risk_execution"] = risk_result
    raw_results["ml_health"] = ml_health
    raw_results["pipeline_time_seconds"] = round(pipeline_time, 2)

    print(f"   ⚡ Pipeline completed in {pipeline_time:.2f}s (Parallel DAG)")

    return raw_results


def _get_fallback(task_name: str) -> dict:
    """Safe fallback values if a parallel agent crashes."""
    fallbacks = {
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
