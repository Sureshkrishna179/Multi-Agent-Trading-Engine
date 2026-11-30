"""
Isolated Execution Engine (Paper & Double-Locked Live)
======================================================
ONLY module permitted to hold live broker execution hooks.
Enforces the Double-Lock Live Guard:
  Live orders are strictly unreachable unless BOTH:
    TRADING_MODE == "LIVE" AND CONFIRM_LIVE_TRADING == "YES"
"""

from __future__ import annotations

import logging
from typing import Any

import ccxt

from src import config
from src.database import DatabaseClient
from src.security_audit import redact_secrets, sanitize_exception
from src.trade_guard import GuardDecision, estimate_fee

logger = logging.getLogger(__name__)


class LiveTradingLockedError(PermissionError):
    """Raised if live execution is invoked without Double-Lock authorization."""


def _place_live_binance_order(
    symbol: str,
    side: str,
    quantity: float,
    live_client: Any = None,
) -> dict[str, Any]:
    """
    Execute a live spot order on Binance ONLY when Double-Lock is armed.
    Raises LiveTradingLockedError otherwise.
    """
    if not config.is_live_trading_enabled():
        raise LiveTradingLockedError(
            "Double-Lock blocked live order: require TRADING_MODE=LIVE and CONFIRM_LIVE_TRADING=YES."
        )

    if live_client is None:
        if not config.BINANCE_API_KEY or not config.BINANCE_SECRET:
            raise RuntimeError("Missing BINANCE_API_KEY or BINANCE_SECRET for live execution.")
        live_client = ccxt.binance(
            {
                "apiKey": config.BINANCE_API_KEY,
                "secret": config.BINANCE_SECRET,
                "enableRateLimit": True,
                "timeout": 5000,
            }
        )

    order = live_client.create_order(
        symbol=symbol,
        type="market",
        side=side.lower(),
        amount=quantity,
    )
    return dict(order)


def execute_decision(
    decision: GuardDecision,
    db: DatabaseClient,
    notifier: Any = None,
    live_client: Any = None,
) -> dict[str, Any]:
    """
    Execute a validated GuardDecision through Paper or Double-Locked Live engine
    and write immutable trade_logs / positions / bot_state updates.
    """
    if not decision.approved or decision.proposal is None:
        return {
            "executed": False,
            "mode": config.get_trading_mode(),
            "action": decision.action,
            "reason": decision.reason,
        }

    proposal = decision.proposal

    # Final pre-execution fail-closed pause check
    bot_state = db.get_bot_state()
    if not bot_state.get("db_healthy", True) or bot_state.get("is_paused", False):
        return {
            "executed": False,
            "mode": config.get_trading_mode(),
            "action": "HOLD",
            "reason": bot_state.get("pause_reason") or "Bot paused prior to execution.",
        }

    live_armed = config.is_live_trading_enabled()
    mode_label = "LIVE" if live_armed else "PAPER"

    try:
        cash_balance = float(bot_state.get("cash_balance", config.DEFAULT_PAPER_CASH))
        daily_pnl = float(bot_state.get("daily_pnl", 0.0))

        # Handle approved mid-cycle momentum switch first (close weakest position)
        switch_pnl = 0.0
        switch_fee = 0.0
        if decision.is_momentum_switch and decision.switch_out_position_id:
            open_positions = db.get_open_positions()
            weakest = next(
                (p for p in open_positions if str(p.get("id")) == decision.switch_out_position_id),
                None,
            )
            if weakest is not None:
                weak_notional = float(weakest.get("entry_price", 0.0)) * float(weakest.get("quantity", 0.0))
                switch_fee = estimate_fee(str(weakest.get("market", proposal.market)), weak_notional, "SELL")
                cash_balance += weak_notional - switch_fee
                daily_pnl -= switch_fee
                db.close_position(decision.switch_out_position_id)

        fill_price = proposal.entry_price
        fill_qty = decision.quantity
        notional = fill_price * fill_qty
        fee = estimate_fee(proposal.market, notional, proposal.action)

        if live_armed:
            if proposal.market != "CRYPTO":
                raise RuntimeError("LIVE mode currently supports Binance Spot CRYPTO orders only.")
            order_resp = _place_live_binance_order(
                symbol=proposal.symbol,
                side=proposal.action,
                quantity=fill_qty,
                live_client=live_client,
            )
            fill_price = float(order_resp.get("average") or order_resp.get("price") or fill_price)
            fill_qty = float(order_resp.get("filled") or fill_qty)
            fee_info = order_resp.get("fee") or {}
            if isinstance(fee_info, dict) and fee_info.get("cost") is not None:
                fee = float(fee_info["cost"])

        db.insert_position(
            {
                "symbol": proposal.symbol,
                "market": proposal.market,
                "side": proposal.action,
                "entry_price": fill_price,
                "quantity": fill_qty,
                "stop_loss": proposal.stop_loss,
                "take_profit": proposal.take_profit,
                "momentum_score": proposal.momentum_score,
                "status": "OPEN",
                "mode": mode_label,
            }
        )

        trade_record = db.insert_trade_log(
            {
                "idempotency_key": decision.idempotency_key,
                "symbol": proposal.symbol,
                "market": proposal.market,
                "action": proposal.action,
                "price": fill_price,
                "quantity": fill_qty,
                "fee": fee + switch_fee,
                "pnl": switch_pnl - fee - switch_fee,
                "risk_level": decision.risk_level,
                "agent_reasoning": proposal.reasoning,
                "mode": mode_label,
            }
        )

        new_cash = max(0.0, cash_balance - (fill_price * fill_qty) - fee)
        db.update_bot_state(
            {
                "cash_balance": round(new_cash, 4),
                "daily_pnl": round(daily_pnl - fee, 4),
                "consecutive_errors": 0,
            }
        )

        if notifier is not None:
            notifier.notify_trade_executed(
                mode=mode_label,
                symbol=proposal.symbol,
                action=proposal.action,
                price=fill_price,
                quantity=fill_qty,
                fee=fee,
                stop_loss=proposal.stop_loss,
                reasoning=proposal.reasoning,
                risk_level=decision.risk_level,
            )

        return {
            "executed": True,
            "mode": mode_label,
            "action": proposal.action,
            "symbol": proposal.symbol,
            "price": fill_price,
            "quantity": fill_qty,
            "fee": fee,
            "risk_level": decision.risk_level,
            "trade_record": trade_record,
        }

    except Exception as exc:
        err_text = sanitize_exception(exc)
        logger.error("Execution error on %s: %s", proposal.symbol, redact_secrets(str(exc)))
        err_count = db.increment_consecutive_errors(str(exc))
        db.insert_audit_log(
            event_type="API_ERROR",
            severity="CRITICAL",
            symbol=proposal.symbol,
            details={"error": redact_secrets(str(exc)), "consecutive_errors": err_count, "traceback": err_text[:1000]},
        )
        if notifier is not None:
            notifier.notify_critical_alert(
                f"Execution Failure (#{err_count})",
                proposal.symbol,
                redact_secrets(str(exc)),
            )
        return {
            "executed": False,
            "mode": mode_label,
            "action": "HOLD",
            "reason": redact_secrets(str(exc)),
        }
