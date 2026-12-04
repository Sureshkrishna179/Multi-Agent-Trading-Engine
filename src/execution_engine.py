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
from collections.abc import Callable
from datetime import datetime
from typing import Any

import ccxt

from src import config
from src.database import DatabaseClient
from src.market_data import fetch_live_ticker
from src.security_audit import redact_secrets, sanitize_exception
from src.trade_guard import (
    GuardDecision,
    amount_to_usd,
    estimate_fee,
    estimate_round_trip_cost,
    is_nse_market_open,
)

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

    if hasattr(live_client, "amount_to_precision"):
        try:
            quantity = float(live_client.amount_to_precision(symbol, quantity))
        except Exception:
            pass

    if quantity <= 0:
        raise RuntimeError(f"Rounded live order quantity is <= 0 for {symbol}.")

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
    now_utc: datetime | None = None,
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

    if proposal.market == "NSE" and not is_nse_market_open(now_utc):
        return {
            "executed": False,
            "mode": config.get_trading_mode(),
            "action": "HOLD",
            "reason": "SKIPPED_MARKET_CLOSED",
        }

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
        switched_out_id: str | None = None
        switched_market: str | None = None
        switched_proceeds_native = 0.0
        weak_gross_pnl = 0.0
        switch_fee_native = 0.0
        switch_pnl_usd = 0.0
        switch_fee_usd = 0.0
        live_switch_closed: dict[str, Any] | None = None

        if decision.is_momentum_switch and decision.switch_out_position_id:
            open_positions = db.get_open_positions()
            weakest = next(
                (p for p in open_positions if str(p.get("id")) == decision.switch_out_position_id),
                None,
            )
            if weakest is None:
                raise RuntimeError(
                    f"Momentum switch position {decision.switch_out_position_id} is no longer OPEN."
                )
            weak_market = str(weakest.get("market", "")).upper()
            if weak_market != proposal.market:
                raise RuntimeError(
                    f"Cross-wallet momentum switch blocked ({weak_market} -> {proposal.market})."
                )
            weak_sym = str(weakest.get("symbol", ""))
            weak_entry = float(weakest.get("entry_price", 0.0))
            weak_qty = float(weakest.get("quantity", 0.0))
            weak_side = str(weakest.get("side", "BUY")).upper()
            weak_exit_action = "SELL" if weak_side == "BUY" else "BUY"

            try:
                live_q = fetch_live_ticker(
                    weak_sym,
                    "indian" if weak_market == "NSE" else "crypto",
                    fallback_prev_close=weak_entry,
                )
                weak_exit_price = float(live_q["live_price"])
            except Exception:
                weak_exit_price = weak_entry

            weak_exit_notional = weak_exit_price * weak_qty
            weak_entry_notional = weak_entry * weak_qty
            switch_fee_native = estimate_fee(weak_market, weak_exit_notional, weak_exit_action)

            if live_armed:
                if weak_market != "CRYPTO":
                    raise RuntimeError("LIVE mode currently supports Binance Spot CRYPTO orders only.")
                weak_order = _place_live_binance_order(
                    symbol=weak_sym,
                    side=weak_exit_action,
                    quantity=weak_qty,
                    live_client=live_client,
                )
                weak_exit_price = float(weak_order.get("average") or weak_order.get("price") or weak_exit_price)
                weak_exit_notional = weak_exit_price * weak_qty
                weak_fee_info = weak_order.get("fee") or {}
                if isinstance(weak_fee_info, dict) and weak_fee_info.get("cost") is not None:
                    switch_fee_native = float(weak_fee_info["cost"])

            if weak_side == "SELL":
                weak_gross_pnl = (weak_entry - weak_exit_price) * weak_qty
                switched_proceeds_native = weak_entry_notional + weak_gross_pnl - switch_fee_native
            else:
                weak_gross_pnl = (weak_exit_price - weak_entry) * weak_qty
                switched_proceeds_native = weak_exit_notional - switch_fee_native

            switched_out_id = str(decision.switch_out_position_id)
            switched_market = weak_market
            switch_pnl_usd = amount_to_usd(weak_market, weak_gross_pnl)
            switch_fee_usd = amount_to_usd(weak_market, switch_fee_native)

            if live_armed:
                live_switch_closed = {
                    "position_id": switched_out_id,
                    "market": weak_market,
                    "exit_action": weak_exit_action,
                    "exit_price": weak_exit_price,
                    "exit_qty": weak_qty,
                    "exit_fee_native": round(switch_fee_native, 6),
                    "net_proceeds_native": round(switched_proceeds_native, 6),
                    "pnl_native": round(weak_gross_pnl - switch_fee_native, 4),
                    "pnl_usd": round(switch_pnl_usd - switch_fee_usd, 4),
                    "agent_reasoning": f"[MOMENTUM_SWITCH] Live-liquidated {weak_sym} @ {weak_exit_price}",
                    "mode": mode_label,
                    "idempotency_key": f"EXIT-{switched_out_id}-SWITCH",
                }

        fill_price = proposal.entry_price
        fill_qty = decision.quantity
        notional_native = fill_price * fill_qty
        fee_native = estimate_fee(proposal.market, notional_native, proposal.action)
        round_trip_cost_native = decision.round_trip_cost or estimate_round_trip_cost(
            proposal.market, notional_native
        )

        if live_armed:
            if proposal.market != "CRYPTO":
                raise RuntimeError("LIVE mode currently supports Binance Spot CRYPTO orders only.")
            try:
                order_resp = _place_live_binance_order(
                    symbol=proposal.symbol,
                    side=proposal.action,
                    quantity=fill_qty,
                    live_client=live_client,
                )
            except Exception:
                # Reconcile DB if live switch sell succeeded before replacement order failed
                if live_switch_closed is not None:
                    try:
                        db.close_position_atomic(**live_switch_closed)
                    except Exception:
                        pass
                raise
            fill_price = float(order_resp.get("average") or order_resp.get("price") or fill_price)
            fill_qty = float(order_resp.get("filled") or fill_qty)
            notional_native = fill_price * fill_qty
            fee_info = order_resp.get("fee") or {}
            if isinstance(fee_info, dict) and fee_info.get("cost") is not None:
                fee_native = float(fee_info["cost"])

        fee_usd = amount_to_usd(proposal.market, fee_native)
        net_entry_pnl_native = (
            (weak_gross_pnl - switch_fee_native - fee_native)
            if switched_out_id
            else -fee_native
        )
        net_entry_pnl_usd = switch_pnl_usd - switch_fee_usd - fee_usd

        atomic_res = db.execute_trade_atomic(
            symbol=proposal.symbol,
            market=proposal.market,
            action=proposal.action,
            price=fill_price,
            quantity=fill_qty,
            stop_loss=proposal.stop_loss,
            take_profit=proposal.take_profit,
            momentum_score=proposal.momentum_score,
            fee_native=round(fee_native, 6),
            pnl_native=round(net_entry_pnl_native, 4),
            pnl_usd=round(net_entry_pnl_usd, 4),
            daily_pnl_delta_usd=round(net_entry_pnl_usd, 4),
            risk_level=decision.risk_level,
            agent_reasoning=proposal.reasoning,
            mode=mode_label,
            idempotency_key=decision.idempotency_key,
            max_open_positions=config.MAX_OPEN_POSITIONS,
            switch_out_id=switched_out_id,
            switch_credit_market=switched_market,
            switch_credit_native=round(switched_proceeds_native, 6),
        )
        trade_record = atomic_res.get("trade_record") or {
            "idempotency_key": decision.idempotency_key,
            "symbol": proposal.symbol,
            "market": proposal.market,
            "action": proposal.action,
            "price": fill_price,
            "quantity": fill_qty,
            "fee": fee_native,
            "pnl": round(net_entry_pnl_usd, 4),
            "pnl_native": round(net_entry_pnl_native, 4),
            "pnl_usd": round(net_entry_pnl_usd, 4),
            "is_exit": False,
            "risk_level": decision.risk_level,
            "agent_reasoning": proposal.reasoning,
            "mode": mode_label,
        }

        if notifier is not None:
            notifier.notify_trade_executed(
                mode=mode_label,
                symbol=proposal.symbol,
                action=proposal.action,
                price=fill_price,
                quantity=fill_qty,
                fee=fee_native,
                stop_loss=proposal.stop_loss,
                reasoning=proposal.reasoning,
                risk_level=decision.risk_level,
                take_profit=proposal.take_profit,
                round_trip_cost=round_trip_cost_native,
                expected_rr=decision.expected_rr,
                market=proposal.market,
            )

        return {
            "executed": True,
            "mode": mode_label,
            "action": proposal.action,
            "symbol": proposal.symbol,
            "price": fill_price,
            "quantity": fill_qty,
            "fee": fee_native,
            "fee_usd": round(fee_usd, 4),
            "round_trip_cost": round_trip_cost_native,
            "expected_rr": decision.expected_rr,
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


def _close_single_position(
    pos: dict[str, Any],
    *,
    trigger: str,
    live_price: float,
    db: DatabaseClient,
    notifier: Any,
    live_armed: bool,
    mode_label: str,
    live_client: Any = None,
) -> dict[str, Any] | None:
    """Close one OPEN position atomically with fee/PnL accounting and Telegram notice."""
    pos_id = str(pos.get("id", ""))
    sym = str(pos.get("symbol", ""))
    market = str(pos.get("market", "CRYPTO")).upper()
    entry = float(pos.get("entry_price", 0.0) or 0.0)
    qty = float(pos.get("quantity", 0.0) or 0.0)
    side = str(pos.get("side", "BUY")).upper()

    exit_action = "SELL" if side == "BUY" else "BUY"
    exit_idem_key = f"EXIT-{pos_id}-{trigger}"
    if db.has_idempotency_key(exit_idem_key):
        return None

    exit_price = live_price
    exit_notional = exit_price * qty
    exit_fee = estimate_fee(market, exit_notional, exit_action)

    if live_armed:
        if market != "CRYPTO":
            return None
        order_resp = _place_live_binance_order(
            symbol=sym,
            side=exit_action,
            quantity=qty,
            live_client=live_client,
        )
        exit_price = float(order_resp.get("average") or order_resp.get("price") or exit_price)
        exit_notional = exit_price * qty
        fee_info = order_resp.get("fee") or {}
        if isinstance(fee_info, dict) and fee_info.get("cost") is not None:
            exit_fee = float(fee_info["cost"])

    gross_pnl = (exit_price - entry) * qty if side == "BUY" else (entry - exit_price) * qty
    net_pnl_native = gross_pnl - exit_fee
    if side == "SELL":
        net_proceeds_native = (entry * qty) + net_pnl_native
    else:
        net_proceeds_native = exit_notional - exit_fee

    net_pnl_usd = amount_to_usd(market, net_pnl_native)
    close_res = db.close_position_atomic(
        position_id=pos_id,
        market=market,
        exit_action=exit_action,
        exit_price=exit_price,
        exit_qty=qty,
        exit_fee_native=round(exit_fee, 6),
        net_proceeds_native=round(net_proceeds_native, 6),
        pnl_native=round(net_pnl_native, 4),
        pnl_usd=round(net_pnl_usd, 4),
        agent_reasoning=f"[{trigger}] Auto-closed {side} position @ {exit_price} (Entry: {entry})",
        mode=mode_label,
        idempotency_key=exit_idem_key,
    )
    if close_res.get("already_closed"):
        return None

    cur = "₹" if market == "NSE" else "$"
    if notifier is not None:
        notifier.send_raw(
            f"[{mode_label}] POSITION CLOSED ({trigger})\n"
            f"Asset: {sym} | Closed: {side} -> {exit_action}\n"
            f"Entry: {cur}{entry} -> Exit: {cur}{exit_price} | Qty: {qty}\n"
            f"Realized PnL (net fees): {cur}{net_pnl_native:+.4f}"
        )
    return {"symbol": sym, "trigger": trigger, "pnl": round(net_pnl_native, 4), "pnl_usd": round(net_pnl_usd, 4)}


def monitor_open_positions(
    db: DatabaseClient,
    notifier: Any = None,
    price_fetcher: Callable[[str, str], float] | None = None,
    live_client: Any = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Monitor all OPEN positions against hard Stop-Loss & Take-Profit targets.
    Closes triggered positions atomically, credits net proceeds to the separated
    INR/USDT wallet, logs realized PnL, and sends Telegram confirmation.
    """
    state = db.get_bot_state()
    if not state.get("db_healthy", True):
        return {"checked": 0, "closed": 0, "skipped": True, "reason": "DB_UNAVAILABLE"}

    open_positions = db.get_open_positions()
    if not open_positions:
        return {"checked": 0, "closed": 0, "skipped": False}

    live_armed = config.is_live_trading_enabled()
    mode_label = "LIVE" if live_armed else "PAPER"

    checked = 0
    closed_events: list[dict[str, Any]] = []

    for pos in open_positions:
        pos_id = str(pos.get("id", ""))
        sym = str(pos.get("symbol", ""))
        market = str(pos.get("market", "CRYPTO")).upper()
        if not pos_id or not sym:
            continue
        if market == "NSE" and not is_nse_market_open(now_utc):
            continue

        checked += 1
        entry = float(pos.get("entry_price", 0.0) or 0.0)
        qty = float(pos.get("quantity", 0.0) or 0.0)
        sl = float(pos.get("stop_loss", 0.0) or 0.0)
        tp = float(pos.get("take_profit", 0.0) or 0.0)
        side = str(pos.get("side", "BUY")).upper()
        if entry <= 0 or qty <= 0:
            continue

        try:
            if price_fetcher is not None:
                live_price = float(price_fetcher(sym, market))
            else:
                q = fetch_live_ticker(sym, "indian" if market == "NSE" else "crypto", fallback_prev_close=entry)
                live_price = float(q["live_price"])
        except Exception as exc:
            logger.warning("SL/TP monitor price check failed for %s: %s", sym, redact_secrets(str(exc)))
            continue

        trigger: str | None = None
        if side == "BUY":
            if sl > 0 and live_price <= sl:
                trigger = "SL_HIT"
            elif tp > 0 and live_price >= tp:
                trigger = "TP_HIT"
        elif side == "SELL":
            if sl > 0 and live_price >= sl:
                trigger = "SL_HIT"
            elif tp > 0 and live_price <= tp:
                trigger = "TP_HIT"

        if trigger is None:
            continue

        closed_evt = _close_single_position(
            pos,
            trigger=trigger,
            live_price=live_price,
            db=db,
            notifier=notifier,
            live_armed=live_armed,
            mode_label=mode_label,
            live_client=live_client,
        )
        if closed_evt is not None:
            closed_events.append(closed_evt)

    return {"checked": checked, "closed": len(closed_events), "events": closed_events}


def square_off_intraday_nse_positions(
    db: DatabaseClient,
    notifier: Any = None,
    price_fetcher: Callable[[str, str], float] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Flatten all open NSE positions prior to market close (15:08 IST) in INTRADAY mode."""
    state = db.get_bot_state()
    if not state.get("db_healthy", True):
        return {"closed": 0, "skipped": True, "reason": "DB_UNAVAILABLE"}

    open_nse = db.get_open_positions(market="NSE")
    if not open_nse:
        return {"closed": 0, "skipped": False, "events": []}

    live_armed = config.is_live_trading_enabled()
    mode_label = "LIVE" if live_armed else "PAPER"
    events: list[dict[str, Any]] = []

    for pos in open_nse:
        pos_id = str(pos.get("id", ""))
        sym = str(pos.get("symbol", ""))
        entry = float(pos.get("entry_price", 0.0) or 0.0)
        qty = float(pos.get("quantity", 0.0) or 0.0)
        if not pos_id or not sym or entry <= 0 or qty <= 0:
            continue
        try:
            if price_fetcher is not None:
                live_price = float(price_fetcher(sym, "NSE"))
            else:
                q = fetch_live_ticker(sym, "indian", fallback_prev_close=entry)
                live_price = float(q["live_price"])
        except Exception as exc:
            logger.warning("Intraday square-off ticker failed for %s (%s); using entry fallback.", sym, redact_secrets(str(exc)))
            live_price = entry

        evt = _close_single_position(
            pos,
            trigger="INTRADAY_SQUAREOFF",
            live_price=live_price,
            db=db,
            notifier=notifier,
            live_armed=live_armed,
            mode_label=mode_label,
        )
        if evt is not None:
            events.append(evt)

    return {"closed": len(events), "skipped": False, "events": events}
