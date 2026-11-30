"""
Deterministic Risk Guard, Validator & Circuit Breaker Engine
============================================================
Non-AI-overridable gatekeeper enforcing:
  - Strict Pydantic proposal validation (NaN/negative/missing/inverted SL)
  - Price staleness & abnormal candle deviation checks
  - Daily drawdown & consecutive-error auto-halt circuit breakers
  - Rate limits (hourly/daily), per-symbol cooldown, and idempotency keys
  - Position caps (MAX_OPEN_POSITIONS, MAX_POSITION_SIZE_PCT)
  - Momentum-shift fee protection when slots are full
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from src import config
from src.database import DatabaseClient
from src.security_audit import redact_secrets


class TradeProposal(BaseModel):
    """Structured output returned by AI agents; strictly validated before risk checks."""

    symbol: str = Field(..., min_length=1)
    market: Literal["NSE", "CRYPTO"]
    action: Literal["BUY", "SELL", "HOLD"]
    entry_price: float
    stop_loss: float
    take_profit: float
    confidence: float = Field(..., ge=0.0, le=1.0)
    momentum_score: float = 0.0
    reasoning: str = Field(..., min_length=1)
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = "LOW"

    @field_validator("symbol", "reasoning")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must be a non-empty string.")
        return cleaned

    @field_validator("entry_price", "stop_loss", "take_profit", "confidence", "momentum_score")
    @classmethod
    def _finite_number(cls, value: float) -> float:
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            raise ValueError("Numeric field must be finite (no NaN or Inf).")
        return num

    @model_validator(mode="after")
    def _validate_levels(self) -> TradeProposal:
        if self.action == "HOLD":
            return self

        if self.entry_price <= 0 or self.stop_loss <= 0 or self.take_profit <= 0:
            raise ValueError("entry_price, stop_loss, and take_profit must all be > 0.")

        sl_distance_pct = abs(self.entry_price - self.stop_loss) / self.entry_price
        if sl_distance_pct < 0.001 or sl_distance_pct > 0.35:
            raise ValueError(
                f"Unrealistic stop_loss distance ({sl_distance_pct:.2%}); must be between 0.1% and 35%."
            )

        if self.action == "BUY":
            if self.stop_loss >= self.entry_price:
                raise ValueError("For BUY, stop_loss must be strictly below entry_price.")
            if self.take_profit <= self.entry_price:
                raise ValueError("For BUY, take_profit must be strictly above entry_price.")
        elif self.action == "SELL":
            if self.stop_loss <= self.entry_price:
                raise ValueError("For SELL, stop_loss must be strictly above entry_price.")
            if self.take_profit >= self.entry_price:
                raise ValueError("For SELL, take_profit must be strictly below entry_price.")

        return self


class MarketSnapshot(BaseModel):
    """Latest verified market quote used for staleness and sanity validation."""

    symbol: str
    price: float
    prev_close: float
    timestamp_utc: datetime

    @field_validator("price", "prev_close")
    @classmethod
    def _valid_positive_price(cls, value: float) -> float:
        num = float(value)
        if math.isnan(num) or math.isinf(num) or num <= 0:
            raise ValueError("Market price must be finite and > 0.")
        return num

    @field_validator("timestamp_utc")
    @classmethod
    def _ensure_utc(cls, dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)


class GuardDecision(BaseModel):
    """Deterministic verdict produced by TradeGuard prior to execution."""

    approved: bool
    action: Literal["BUY", "SELL", "HOLD", "SWITCH_SKIPPED"]
    reason: str
    proposal: TradeProposal | None = None
    quantity: float = 0.0
    estimated_fee: float = 0.0
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = "LOW"
    idempotency_key: str = ""
    is_momentum_switch: bool = False
    switch_out_position_id: str | None = None
    malfunction: bool = False


def estimate_fee(market: str, notional: float, side: str = "BUY") -> float:
    """
    Calculate realistic trading fees:
      - CRYPTO (Binance Spot): 0.1% per side.
      - NSE (Indian Equities): brokerage + STT + exchange txn + GST + stamp duty.
    """
    if notional <= 0:
        return 0.0
    if market == "CRYPTO":
        return round(notional * config.BINANCE_SPOT_FEE_PCT, 6)

    brokerage = min(20.0, notional * 0.0003)
    stt = notional * 0.001  # 0.1% equity delivery STT estimate
    exchange_txn = notional * 0.0000325
    gst = 0.18 * (brokerage + exchange_txn)
    stamp = notional * 0.00015 if side.upper() == "BUY" else 0.0
    return round(brokerage + stt + exchange_txn + gst + stamp, 4)


def parse_proposal(raw_proposal: dict[str, Any] | str | TradeProposal) -> TradeProposal:
    """Validate an untrusted agent dict or JSON string into a strict TradeProposal."""
    if isinstance(raw_proposal, TradeProposal):
        return TradeProposal.model_validate(raw_proposal.model_dump())
    if isinstance(raw_proposal, str):
        parsed = json.loads(raw_proposal)
        if not isinstance(parsed, dict):
            raise ValueError("Proposal JSON must decode to an object.")
        return TradeProposal.model_validate(parsed)
    if isinstance(raw_proposal, dict):
        return TradeProposal.model_validate(raw_proposal)
    raise ValueError(f"Unsupported proposal payload type: {type(raw_proposal).__name__}")


def build_idempotency_key(
    symbol: str,
    market: str,
    action: str,
    now_utc: datetime | None = None,
    bucket_minutes: int = 15,
) -> str:
    """Build deterministic per-cycle idempotency key to prevent duplicate execution on retries."""
    ts = now_utc or datetime.now(timezone.utc)
    bucket_epoch = int(ts.timestamp()) // max(60, bucket_minutes * 60)
    raw = f"{symbol.upper()}:{market.upper()}:{action.upper()}:{bucket_epoch}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{symbol.upper()}-{action.upper()}-{bucket_epoch}-{digest}"


def _reject_malfunction(
    reason: str,
    symbol: str | None,
    db: DatabaseClient,
    notifier: Any = None,
    idempotency_key: str = "",
    event_type: str = "GUARD_REJECTED",
    severity: str = "CRITICAL",
) -> GuardDecision:
    clean_reason = redact_secrets(reason)
    db.insert_audit_log(
        event_type=event_type,
        severity=severity,
        symbol=symbol,
        details={"reason": clean_reason, "idempotency_key": idempotency_key},
    )
    if notifier is not None and severity == "CRITICAL":
        notifier.notify_critical_alert(event_type, symbol, clean_reason)
    return GuardDecision(
        approved=False,
        action="HOLD",
        reason=clean_reason,
        idempotency_key=idempotency_key,
        malfunction=(severity == "CRITICAL"),
    )


def evaluate_trade_guard(
    raw_proposal: dict[str, Any] | str | TradeProposal,
    snapshot: MarketSnapshot | dict[str, Any] | None,
    db: DatabaseClient,
    notifier: Any = None,
    idempotency_key: str | None = None,
    now_utc: datetime | None = None,
    unrealized_pnl: float = 0.0,
) -> GuardDecision:
    """
    Run all deterministic risk, freshness, rate-limit, idempotency,
    circuit-breaker, and momentum-switch checks before any order execution.
    """
    current_time = now_utc or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    fallback_symbol = (
        raw_proposal.get("symbol")
        if isinstance(raw_proposal, dict)
        else getattr(raw_proposal, "symbol", None)
    )

    # 1. Fail-closed DB & Pause state check
    bot_state = db.get_bot_state()
    if not bot_state.get("db_healthy", True):
        return _reject_malfunction(
            bot_state.get("pause_reason") or "Database unreachable — fail-closed abort.",
            fallback_symbol,
            db,
            notifier=notifier,
            event_type="CIRCUIT_BREAKER",
        )

    if bot_state.get("is_paused", False):
        return _reject_malfunction(
            f"Trading is PAUSED: {bot_state.get('pause_reason') or 'Manual/Circuit-Breaker halt'}",
            fallback_symbol,
            db,
            notifier=None,
            severity="WARNING",
        )

    cash_balance = float(bot_state.get("cash_balance", 0.0))
    daily_pnl = float(bot_state.get("daily_pnl", 0.0))
    consecutive_errors = int(bot_state.get("consecutive_errors", 0))

    # 2. Circuit Breaker: Daily Loss & Consecutive Error Limit
    total_daily_pnl = daily_pnl + float(unrealized_pnl)
    if cash_balance > 0 and total_daily_pnl < 0:
        loss_pct = abs(total_daily_pnl) / cash_balance
        if loss_pct >= config.MAX_DAILY_LOSS_PCT:
            halt_msg = (
                f"Daily loss {loss_pct:.2%} breached limit {config.MAX_DAILY_LOSS_PCT:.2%}. "
                "Auto-halting trading."
            )
            db.set_paused(True, halt_msg)
            return _reject_malfunction(
                halt_msg,
                fallback_symbol,
                db,
                notifier=notifier,
                event_type="CIRCUIT_BREAKER",
            )

    if consecutive_errors >= config.CONSECUTIVE_ERROR_LIMIT:
        halt_msg = (
            f"Consecutive API/execution errors ({consecutive_errors}) "
            f"reached limit {config.CONSECUTIVE_ERROR_LIMIT}."
        )
        db.set_paused(True, halt_msg)
        return _reject_malfunction(
            halt_msg,
            fallback_symbol,
            db,
            notifier=notifier,
            event_type="CIRCUIT_BREAKER",
        )

    # 3. Strict Schema Validation (Pydantic)
    try:
        proposal = parse_proposal(raw_proposal)
    except Exception as exc:
        return _reject_malfunction(
            f"Malformed or invalid trade proposal rejected: {exc}",
            fallback_symbol,
            db,
            notifier=notifier,
        )

    idem_key = idempotency_key or build_idempotency_key(
        proposal.symbol, proposal.market, proposal.action, now_utc=current_time
    )

    if proposal.action == "HOLD":
        return GuardDecision(
            approved=False,
            action="HOLD",
            reason="Proposal action is HOLD; no trade required.",
            proposal=proposal,
            idempotency_key=idem_key,
        )

    # 4. Data Freshness & Price Sanity Validation
    if snapshot is None:
        return _reject_malfunction(
            "Missing market snapshot — fail-closed abort.",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    try:
        snap = snapshot if isinstance(snapshot, MarketSnapshot) else MarketSnapshot.model_validate(snapshot)
    except Exception as exc:
        return _reject_malfunction(
            f"Invalid market price snapshot: {exc}",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    age_sec = (current_time - snap.timestamp_utc).total_seconds()
    if age_sec > config.MAX_PRICE_STALENESS_SEC:
        return _reject_malfunction(
            f"Stale market price for {proposal.symbol}: age {age_sec:.0f}s > {config.MAX_PRICE_STALENESS_SEC}s.",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    deviation_pct = abs(snap.price - snap.prev_close) / snap.prev_close
    if deviation_pct > config.MAX_PRICE_DEVIATION_PCT:
        return _reject_malfunction(
            f"Abnormal price deviation {deviation_pct:.1%} from previous candle for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    # 5. Idempotency Check (Duplicate / Retry Protection)
    if db.has_idempotency_key(idem_key):
        return _reject_malfunction(
            f"Duplicate idempotency key '{idem_key}' — aborting double execution.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    # 6. Rate Limits (Hourly / Daily) & Per-Symbol Cooldown
    trades_hour, trades_day = db.get_daily_window_counts()
    if trades_hour >= config.MAX_TRADES_PER_HOUR:
        return _reject_malfunction(
            f"Hourly trade limit reached ({trades_hour}/{config.MAX_TRADES_PER_HOUR}).",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    if trades_day >= config.MAX_TRADES_PER_DAY:
        return _reject_malfunction(
            f"Daily trade limit reached ({trades_day}/{config.MAX_TRADES_PER_DAY}).",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    last_sym_time = db.get_last_symbol_trade_time(proposal.symbol)
    if last_sym_time is not None:
        cooldown_elapsed = (current_time - last_sym_time).total_seconds()
        if cooldown_elapsed < config.SYMBOL_COOLDOWN_SEC:
            return _reject_malfunction(
                f"Symbol cooldown active for {proposal.symbol} "
                f"({cooldown_elapsed:.0f}s < {config.SYMBOL_COOLDOWN_SEC}s).",
                proposal.symbol,
                db,
                notifier=None,
                idempotency_key=idem_key,
                severity="WARNING",
            )

    # 7. Capital & Position Size Cap (MAX_POSITION_SIZE_PCT)
    if cash_balance <= 0:
        return _reject_malfunction(
            "Insufficient cash balance (<= 0).",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    max_order_value = cash_balance * config.MAX_POSITION_SIZE_PCT
    if proposal.market == "CRYPTO":
        quantity = round(max_order_value / proposal.entry_price, 6)
    else:
        quantity = float(int(max_order_value // proposal.entry_price))

    if quantity <= 0:
        return _reject_malfunction(
            f"Calculated quantity is 0 for {proposal.symbol} within {config.MAX_POSITION_SIZE_PCT:.0%} capital cap.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    order_notional = quantity * proposal.entry_price
    est_entry_fee = estimate_fee(proposal.market, order_notional, proposal.action)

    # 8. Open Positions Cap & Momentum-Shift Fee Protection
    open_positions = db.get_open_positions()
    risk_level = proposal.risk_level
    is_momentum_switch = False
    switch_out_id: str | None = None

    if len(open_positions) >= config.MAX_OPEN_POSITIONS:
        weakest = min(open_positions, key=lambda p: float(p.get("momentum_score", 0.0)))
        weakest_score = float(weakest.get("momentum_score", 0.0))
        score_delta = proposal.momentum_score - weakest_score

        weakest_notional = float(weakest.get("entry_price", 0.0)) * float(weakest.get("quantity", 0.0))
        exit_fee_old = estimate_fee(str(weakest.get("market", proposal.market)), weakest_notional, "SELL")
        round_trip_fee_pct = (exit_fee_old + est_entry_fee) / max(order_notional, 1e-9)
        expected_gain_pct = abs(proposal.take_profit - proposal.entry_price) / proposal.entry_price

        if score_delta < config.MOMENTUM_SWITCH_THRESHOLD or expected_gain_pct <= (round_trip_fee_pct * 3.0):
            skip_reason = (
                f"Slots full ({len(open_positions)}/{config.MAX_OPEN_POSITIONS}); holding weakest "
                f"{weakest.get('symbol')} (delta={score_delta:.2f} < {config.MOMENTUM_SWITCH_THRESHOLD:.2f} "
                f"or gain {expected_gain_pct:.2%} <= fee hurdle {round_trip_fee_pct * 3.0:.2%})."
            )
            db.insert_trade_log(
                {
                    "idempotency_key": f"{idem_key}-SKIP",
                    "symbol": proposal.symbol,
                    "market": proposal.market,
                    "action": "SWITCH_SKIPPED",
                    "price": proposal.entry_price,
                    "quantity": 0.0,
                    "fee": 0.0,
                    "pnl": 0.0,
                    "risk_level": "LOW",
                    "agent_reasoning": skip_reason,
                    "mode": config.get_trading_mode(),
                }
            )
            db.insert_audit_log(
                event_type="GUARD_REJECTED",
                severity="INFO",
                symbol=proposal.symbol,
                details={"reason": skip_reason},
            )
            return GuardDecision(
                approved=False,
                action="SWITCH_SKIPPED",
                reason=skip_reason,
                proposal=proposal,
                idempotency_key=idem_key,
            )

        is_momentum_switch = True
        switch_out_id = str(weakest["id"])
        risk_level = "HIGH"
        if notifier is not None:
            notifier.notify_high_risk_or_switch(
                proposal.symbol,
                proposal.action,
                f"Momentum switch approved replacing {weakest.get('symbol')} "
                f"(delta={score_delta:+.2f}, expected gain={expected_gain_pct:.2%}).",
            )

    if cash_balance < (order_notional + est_entry_fee) and not is_momentum_switch:
        return _reject_malfunction(
            "Insufficient available cash for order notional + estimated fee.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    return GuardDecision(
        approved=True,
        action=proposal.action,
        reason="All deterministic risk, freshness, and circuit-breaker checks passed.",
        proposal=proposal,
        quantity=quantity,
        estimated_fee=est_entry_fee,
        risk_level=risk_level,
        idempotency_key=idem_key,
        is_momentum_switch=is_momentum_switch,
        switch_out_position_id=switch_out_id,
    )
