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
import threading
from datetime import datetime, time, timezone
from typing import Any, Literal

import pytz
from pydantic import BaseModel, Field, field_validator, model_validator

from src import config
from src.database import DatabaseClient
from src.security_audit import redact_secrets

IST = pytz.timezone("Asia/Kolkata")
NSE_OPEN_TIME = time(9, 15)
NSE_CLOSE_TIME = time(15, 10)
_FEED_LOCK = threading.Lock()
_FEED_FAILURE_STREAK = 0
_WEAK_SETUP_MARKERS = (
    "zero confluence",
    "zero conviction",
    "no confluence",
    "weak setup",
)


def reset_feed_failure_streak() -> None:
    """Reset the consecutive stale/unreachable feed failure counter."""
    global _FEED_FAILURE_STREAK
    with _FEED_LOCK:
        _FEED_FAILURE_STREAK = 0


def get_feed_failure_streak() -> int:
    """Return current consecutive stale/unreachable feed failure count."""
    with _FEED_LOCK:
        return _FEED_FAILURE_STREAK


def get_nse_close_time() -> time:
    """Parse configurable NSE_CLOSE_CUTOFF_IST (e.g. '15:10' or '15:25')."""
    raw = str(getattr(config, "NSE_CLOSE_CUTOFF_IST", "15:10")).strip()
    try:
        hh_str, mm_str = raw.split(":", 1)
        return time(int(hh_str), int(mm_str))
    except Exception:
        return NSE_CLOSE_TIME


def to_ist(dt: datetime | None = None) -> datetime:
    """Convert any datetime strictly into Asia/Kolkata (IST)."""
    if dt is None:
        return datetime.now(IST)
    if dt.tzinfo is None:
        return IST.localize(dt)
    return dt.astimezone(IST)


def is_nse_market_open(now_ist: datetime | None = None) -> bool:
    """
    Non-bypassable NSE equity market-hours and holiday gate in Asia/Kolkata:
      - Monday–Friday only
      - Strictly 09:15 <= time <= NSE_CLOSE_CUTOFF_IST (default 15:10 IST)
      - Blocks all configured NSE holidays (including 2026-12-25)
    """
    ist_dt = to_ist(now_ist)
    if ist_dt.weekday() >= 5:
        return False
    if ist_dt.strftime("%Y-%m-%d") in config.get_nse_holidays():
        return False
    current_t = ist_dt.time()
    return NSE_OPEN_TIME <= current_t <= get_nse_close_time()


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
    weighted_score: float | None = None
    analysis_price: float | None = None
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

    @model_validator(mode="before")
    @classmethod
    def _accept_live_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            if "price" not in normalized and "live_price" in normalized:
                normalized["price"] = normalized["live_price"]
            if "timestamp_utc" not in normalized and "live_timestamp_utc" in normalized:
                normalized["timestamp_utc"] = normalized["live_timestamp_utc"]
            if "prev_close" not in normalized and "price" in normalized:
                normalized["prev_close"] = normalized["price"]
            return normalized
        return data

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
    round_trip_cost: float = 0.0
    expected_rr: float = 0.0
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = "LOW"
    idempotency_key: str = ""
    is_momentum_switch: bool = False
    switch_out_position_id: str | None = None
    malfunction: bool = False


def estimate_fee(market: str, notional: float, side: str = "BUY") -> float:
    """
    Calculate single-side transaction fees in the asset's native currency:
      - CRYPTO (Binance Spot): 0.1% per side (USDT).
      - NSE SWING (Delivery): brokerage + 0.1% STT each side + exchange + SEBI + GST
        + 0.015% buy stamp duty + ₹18 flat DP charge on SELL (INR).
      - NSE INTRADAY (MIS): brokerage + 0.025% STT sell-only + exchange + SEBI + GST
        + 0.003% buy stamp duty + ₹0 DP charge (INR).
    """
    if notional <= 0:
        return 0.0
    if market == "CRYPTO":
        return round(notional * config.BINANCE_SPOT_FEE_PCT, 6)

    is_intraday = config.is_nse_intraday_enabled()
    is_buy = side.upper() == "BUY"
    is_sell = side.upper() == "SELL"

    brokerage = min(20.0, notional * 0.0003)
    exchange_txn = notional * 0.0000325
    sebi = notional * 0.000001
    gst = 0.18 * (brokerage + exchange_txn + sebi)

    if is_intraday:
        stt = (notional * 0.00025) if is_sell else 0.0
        stamp = (notional * 0.00003) if is_buy else 0.0
        dp_charge = 0.0
    else:
        stt = notional * 0.001
        stamp = (notional * 0.00015) if is_buy else 0.0
        dp_charge = config.NSE_DP_CHARGE_INR if is_sell else 0.0

    return round(brokerage + stt + exchange_txn + sebi + gst + stamp + dp_charge, 4)


def estimate_round_trip_cost(market: str, notional: float) -> float:
    """
    Estimate full round-trip cost (BUY + SELL + slippage buffer) in native currency:
      - NSE (delivery or intraday): BUY fee + SELL fee
      - CRYPTO spot: 0.1% BUY + 0.1% SELL + 0.1% slippage buffer
    """
    if notional <= 0:
        return 0.0
    if market == "CRYPTO":
        buy_fee = estimate_fee("CRYPTO", notional, "BUY")
        sell_fee = estimate_fee("CRYPTO", notional, "SELL")
        slippage = notional * config.BINANCE_SLIPPAGE_PCT
        return round(buy_fee + sell_fee + slippage, 6)
    return round(
        estimate_fee("NSE", notional, "BUY") + estimate_fee("NSE", notional, "SELL"),
        4,
    )


def compute_risk_reward_ratio(proposal: TradeProposal) -> float:
    """Return side-adjusted (reward / risk) ratio."""
    if proposal.action == "BUY":
        risk = proposal.entry_price - proposal.stop_loss
        reward = proposal.take_profit - proposal.entry_price
    elif proposal.action == "SELL":
        risk = proposal.stop_loss - proposal.entry_price
        reward = proposal.entry_price - proposal.take_profit
    else:
        return 0.0
    if risk <= 0:
        return 0.0
    return round(reward / risk, 4)


def amount_to_usd(market: str, amount: float) -> float:
    """Convert native market currency (INR for NSE, USD for CRYPTO) to USD ledger units."""
    if market == "NSE":
        rate = max(1e-6, float(config.USD_INR_RATE))
        return amount / rate
    return amount


def usd_to_market_amount(market: str, usd_amount: float) -> float:
    """Convert USD ledger units to native market currency (INR for NSE, USD for CRYPTO)."""
    if market == "NSE":
        rate = max(1e-6, float(config.USD_INR_RATE))
        return usd_amount * rate
    return usd_amount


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


def record_feed_failure(
    reason: str,
    symbol: str | None,
    db: DatabaseClient,
    notifier: Any = None,
    idempotency_key: str = "",
) -> GuardDecision:
    """
    Record a stale or unreachable market quote without spamming Telegram on single hiccups.
    Logs WARNING for failures 1-2; triggers [CRITICAL] Telegram alert only when >=3
    consecutive symbols fail (real network/feed outage).
    """
    global _FEED_FAILURE_STREAK
    with _FEED_LOCK:
        _FEED_FAILURE_STREAK += 1
        streak = _FEED_FAILURE_STREAK

    is_outage = streak >= 3
    severity = "CRITICAL" if is_outage else "WARNING"
    full_reason = f"{reason} (consecutive feed failures: {streak})"
    return _reject_malfunction(
        full_reason,
        symbol,
        db,
        notifier=notifier if is_outage else None,
        idempotency_key=idempotency_key,
        severity=severity,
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

    cash_inr = float(bot_state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR))
    cash_usdt = float(bot_state.get("cash_balance_usdt", bot_state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT)))
    open_positions = db.get_open_positions()
    open_cost_usd = sum(
        amount_to_usd(
            str(p.get("market", "CRYPTO")).upper(),
            float(p.get("entry_price", 0.0) or 0.0) * float(p.get("quantity", 0.0) or 0.0),
        )
        for p in open_positions
    )
    total_equity_usd = max(
        0.0,
        cash_usdt + amount_to_usd("NSE", cash_inr) + open_cost_usd + float(unrealized_pnl),
    )
    daily_pnl = float(bot_state.get("daily_pnl", 0.0))
    consecutive_errors = int(bot_state.get("consecutive_errors", 0))

    # 2. Circuit Breaker: Daily Loss & Consecutive Error Limit
    total_daily_pnl = daily_pnl + float(unrealized_pnl)
    if total_equity_usd > 0 and total_daily_pnl < 0:
        loss_pct = abs(total_daily_pnl) / total_equity_usd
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

    # 3b. Strict Non-Bypassable NSE Market-Hours & Holiday Guard (PAPER & LIVE)
    if proposal.market == "NSE" and not is_nse_market_open(current_time):
        ist_str = to_ist(current_time).strftime("%Y-%m-%d %H:%M IST")
        return _reject_malfunction(
            f"SKIPPED_MARKET_CLOSED: NSE equity market closed at {ist_str} "
            "(allowed Mon-Fri 09:15-15:10 IST, excluding exchange holidays).",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    # 4. Data Freshness, Price-Drift & Sanity Validation
    if snapshot is None:
        return record_feed_failure(
            "Missing market snapshot — fail-closed abort.",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    try:
        snap = snapshot if isinstance(snapshot, MarketSnapshot) else MarketSnapshot.model_validate(snapshot)
    except Exception as exc:
        return record_feed_failure(
            f"Invalid market price snapshot: {exc}",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    age_sec = (current_time - snap.timestamp_utc).total_seconds()
    if age_sec > config.MAX_PRICE_STALENESS_SEC:
        return record_feed_failure(
            f"Stale market price for {proposal.symbol}: age {age_sec:.0f}s > {config.MAX_PRICE_STALENESS_SEC}s.",
            proposal.symbol,
            db,
            notifier=notifier,
            idempotency_key=idem_key,
        )

    reset_feed_failure_streak()

    ref_analysis_price = proposal.analysis_price if proposal.analysis_price is not None else proposal.entry_price
    if ref_analysis_price > 0:
        drift_pct = abs(snap.price - ref_analysis_price) / ref_analysis_price
        if drift_pct > config.MAX_PRICE_DRIFT_PCT:
            return _reject_malfunction(
                f"PRICE_DRIFT_EXCEEDED: live price {snap.price} drifted {drift_pct:.2%} "
                f"from analysis price {ref_analysis_price} (> {config.MAX_PRICE_DRIFT_PCT:.2%}) "
                f"for {proposal.symbol}.",
                proposal.symbol,
                db,
                notifier=None,
                idempotency_key=idem_key,
                severity="WARNING",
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

    # 4b. Conviction Score & Confluence Quality Gate
    conviction_score = (
        abs(proposal.weighted_score)
        if proposal.weighted_score is not None
        else abs(proposal.momentum_score)
    )
    if conviction_score < config.MIN_CONVICTION_SCORE:
        return _reject_malfunction(
            f"Low conviction score ({conviction_score:.2f} < {config.MIN_CONVICTION_SCORE:.2f}) "
            f"for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    lower_reason = proposal.reasoning.lower()
    if any(marker in lower_reason for marker in _WEAK_SETUP_MARKERS):
        return _reject_malfunction(
            f"Weak or zero-confluence setup flagged for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    # 4c. Minimum Risk-Reward Ratio Gate
    expected_rr = compute_risk_reward_ratio(proposal)
    if expected_rr + 1e-9 < config.MIN_RISK_REWARD_RATIO:
        return _reject_malfunction(
            f"Risk-Reward ratio {expected_rr:.2f} below MIN_RISK_REWARD_RATIO "
            f"{config.MIN_RISK_REWARD_RATIO:.2f} for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    # 4d. Spot-Only Short Guard (CRYPTO & NSE unless shorting explicitly enabled)
    short_blocked_market = (
        (proposal.market == "CRYPTO" and not config.is_crypto_short_enabled())
        or (proposal.market == "NSE" and not config.is_nse_short_enabled())
    )
    if proposal.action == "SELL" and short_blocked_market:
        has_open_long = any(
            str(p.get("symbol", "")).upper() == proposal.symbol.upper()
            and str(p.get("side", "")).upper() == "BUY"
            and str(p.get("status", "OPEN")).upper() == "OPEN"
            for p in open_positions
        )
        if not has_open_long:
            return _reject_malfunction(
                f"Spot-only short guard blocked SELL for {proposal.symbol} ({proposal.market}): "
                "no OPEN long position and naked shorting is disabled.",
                proposal.symbol,
                db,
                notifier=None,
                idempotency_key=idem_key,
                severity="WARNING",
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

    # 5b. Duplicate Open-Position Guard (Prevent Same-Side Coin Stacking)
    has_duplicate_open = any(
        str(p.get("symbol", "")).upper() == proposal.symbol.upper()
        and str(p.get("side", "")).upper() == proposal.action
        and str(p.get("status", "OPEN")).upper() == "OPEN"
        for p in open_positions
    )
    if has_duplicate_open:
        return _reject_malfunction(
            f"Duplicate open position blocked for {proposal.symbol} ({proposal.action}): "
            "already holding an OPEN position in this symbol.",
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

    # 7. Currency-Separated Wallet Capital & Position Size Cap (INR for NSE, USDT for CRYPTO)
    wallet_cash = cash_inr if proposal.market == "NSE" else cash_usdt
    currency_label = "INR" if proposal.market == "NSE" else "USDT"
    if wallet_cash <= 0:
        return _reject_malfunction(
            f"Insufficient {currency_label} cash balance (<= 0).",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    max_order_value_native = wallet_cash * config.MAX_POSITION_SIZE_PCT
    risk_per_unit = abs(proposal.entry_price - proposal.stop_loss)
    if risk_per_unit > 0 and config.MAX_RISK_PER_TRADE > 0:
        max_risk_budget = wallet_cash * config.MAX_RISK_PER_TRADE
        risk_capped_notional = (max_risk_budget / risk_per_unit) * proposal.entry_price
        max_order_value_native = min(max_order_value_native, risk_capped_notional)

    if proposal.market == "CRYPTO":
        quantity = round(max_order_value_native / proposal.entry_price, 6)
    else:
        quantity = float(int(max_order_value_native // proposal.entry_price))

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
    if proposal.market == "NSE" and order_notional < config.MIN_NSE_ORDER_VALUE_INR:
        return _reject_malfunction(
            f"NSE order value ₹{order_notional:,.2f} below MIN_NSE_ORDER_VALUE_INR "
            f"₹{config.MIN_NSE_ORDER_VALUE_INR:,.2f} for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    est_entry_fee = estimate_fee(proposal.market, order_notional, proposal.action)
    round_trip_cost = estimate_round_trip_cost(proposal.market, order_notional)
    expected_profit = abs(proposal.take_profit - proposal.entry_price) * quantity

    # 7b. Fee-Protection Ratio Gate (Expected Profit >= 5x Round-Trip Cost)
    if expected_profit + 1e-9 < (round_trip_cost * config.MIN_REWARD_TO_FEE_RATIO):
        return _reject_malfunction(
            f"Expected profit ({expected_profit:.4f}) below {config.MIN_REWARD_TO_FEE_RATIO:.1f}x "
            f"round-trip cost ({round_trip_cost:.4f}) for {proposal.symbol}.",
            proposal.symbol,
            db,
            notifier=None,
            idempotency_key=idem_key,
            severity="WARNING",
        )

    order_notional_usd = amount_to_usd(proposal.market, order_notional)
    est_entry_fee_usd = amount_to_usd(proposal.market, est_entry_fee)

    # 8. Open Positions Cap & Same-Wallet Momentum-Shift Fee Protection
    risk_level = proposal.risk_level
    is_momentum_switch = False
    switch_out_id: str | None = None
    estimated_switch_proceeds_native = 0.0

    if len(open_positions) >= config.MAX_OPEN_POSITIONS:
        same_market_open = [
            p for p in open_positions if str(p.get("market", "")).upper() == proposal.market
        ]
        if not same_market_open:
            skip_reason = (
                f"Slots full ({len(open_positions)}/{config.MAX_OPEN_POSITIONS}) and no open {proposal.market} "
                f"position available to switch into {currency_label}."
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

        weakest = min(same_market_open, key=lambda p: float(p.get("momentum_score", 0.0)))
        weakest_score = float(weakest.get("momentum_score", 0.0))
        score_delta = proposal.momentum_score - weakest_score

        weakest_market = str(weakest.get("market", proposal.market))
        weakest_notional = float(weakest.get("entry_price", 0.0)) * float(weakest.get("quantity", 0.0))
        exit_fee_old = estimate_fee(weakest_market, weakest_notional, "SELL")
        estimated_switch_proceeds_native = max(0.0, weakest_notional - exit_fee_old)
        exit_fee_old_usd = amount_to_usd(weakest_market, exit_fee_old)
        round_trip_fee_pct = (exit_fee_old_usd + est_entry_fee_usd) / max(order_notional_usd, 1e-9)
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

    available_after_switch = wallet_cash + (estimated_switch_proceeds_native if is_momentum_switch else 0.0)
    if available_after_switch + 1e-9 < (order_notional + est_entry_fee):
        return _reject_malfunction(
            f"Insufficient available {currency_label} cash for order notional + estimated fee.",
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
        round_trip_cost=round_trip_cost,
        expected_rr=expected_rr,
        risk_level=risk_level,
        idempotency_key=idem_key,
        is_momentum_switch=is_momentum_switch,
        switch_out_position_id=switch_out_id,
    )
