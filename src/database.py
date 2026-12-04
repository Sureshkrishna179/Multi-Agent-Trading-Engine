"""
Supabase Persistence & Fail-Closed State Layer
===============================================
Provides retried CRUD helpers for:
  - positions
  - trade_logs (idempotency-enforced)
  - bot_state (singleton row id=1)
  - audit_logs (immutable security & guard trail)

Fail-Safe Rule:
  If Supabase is unconfigured or unreachable, database calls fail closed by
  marking ``is_paused = True`` locally so the bot never trades blind.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from src import config
from src.security_audit import redact_secrets

try:
    from supabase import Client, create_client
except ImportError:
    Client = Any  # type: ignore[misc, assignment]
    create_client = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class DatabaseUnavailableError(RuntimeError):
    """Raised when Supabase is unconfigured or unreachable after retries."""


class DatabaseClient:
    """Thread-safe, retried Supabase persistence wrapper with fail-closed fallback."""

    def __init__(self, client: Any = None, max_retries: int = 3, retry_delay: float = 0.5) -> None:
        self._client = client
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._lock = threading.Lock()
        self._fail_closed = False
        self._fail_reason = ""

    def is_configured(self) -> bool:
        """Return True when a Supabase client is injected or credentials exist."""
        if self._client is not None:
            return True
        return bool(config.SUPABASE_URL and config.SUPABASE_KEY and create_client is not None)

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not config.SUPABASE_URL or not config.SUPABASE_KEY:
            raise DatabaseUnavailableError("SUPABASE_URL or SUPABASE_KEY is not configured.")
        if "supabase.com/dashboard" in config.SUPABASE_URL:
            raise DatabaseUnavailableError(
                "SUPABASE_URL is set to the Supabase Dashboard URL; "
                "use the Project API URL (https://<project-ref>.supabase.co) instead."
            )
        if create_client is None:
            raise DatabaseUnavailableError("supabase package is not installed.")
        with self._lock:
            if self._client is None:
                self._client = create_client(config.SUPABASE_URL, config.SUPABASE_KEY)
        return self._client

    def _execute_with_retry(self, op_name: str, fn: Any, critical: bool = True) -> Any:
        last_exc: Exception | None = None
        attempts = self._max_retries if critical else 1
        for attempt in range(1, attempts + 1):
            try:
                client = self._get_client()
                result = fn(client)
                if critical:
                    self._fail_closed = False
                    self._fail_reason = ""
                return result
            except DatabaseUnavailableError as exc:
                last_exc = exc
                break
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    time.sleep(self._retry_delay * attempt)

        reason = redact_secrets(f"Supabase error during {op_name}: {last_exc}")
        if critical:
            self._fail_closed = True
            self._fail_reason = reason
            logger.error(reason)
        raise DatabaseUnavailableError(reason) from last_exc

    def get_bot_state(self) -> dict[str, Any]:
        """
        Fetch singleton bot_state (id=1).
        Fails CLOSED (is_paused=True) if Supabase is unreachable or unconfigured.
        """
        if not self.is_configured():
            self._fail_closed = True
            self._fail_reason = "Supabase not configured — trading paused fail-closed."
            return {
                "id": 1,
                "cash_balance": config.DEFAULT_PAPER_CASH_USDT,
                "cash_balance_inr": config.DEFAULT_PAPER_CASH_INR,
                "cash_balance_usdt": config.DEFAULT_PAPER_CASH_USDT,
                "daily_pnl": 0.0,
                "consecutive_errors": 0,
                "is_paused": True,
                "pause_reason": self._fail_reason,
                "last_stock_run": None,
                "last_crypto_run": None,
                "db_healthy": False,
            }

        try:
            resp = self._execute_with_retry(
                "get_bot_state",
                lambda c: c.table("bot_state").select("*").eq("id", 1).limit(1).execute(),
            )
            rows = getattr(resp, "data", None) or []
            if rows:
                state = dict(rows[0])
                usdt_val = state.get("cash_balance_usdt")
                if usdt_val is None:
                    usdt_val = state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT)
                inr_val = state.get("cash_balance_inr")
                if inr_val is None:
                    inr_val = config.DEFAULT_PAPER_CASH_INR
                state["cash_balance_usdt"] = float(usdt_val)
                state["cash_balance_inr"] = float(inr_val)
                state["cash_balance"] = float(state.get("cash_balance", usdt_val))
                state["db_healthy"] = True
                return state

            seed = {
                "id": 1,
                "cash_balance": config.DEFAULT_PAPER_CASH_USDT,
                "cash_balance_inr": config.DEFAULT_PAPER_CASH_INR,
                "cash_balance_usdt": config.DEFAULT_PAPER_CASH_USDT,
                "daily_pnl": 0.0,
                "consecutive_errors": 0,
                "is_paused": False,
                "pause_reason": "",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                self._execute_with_retry("seed_bot_state", lambda c: c.table("bot_state").upsert(seed).execute())
            except DatabaseUnavailableError:
                legacy_seed = {
                    k: v
                    for k, v in seed.items()
                    if k not in ("cash_balance_inr", "cash_balance_usdt")
                }
                self._execute_with_retry(
                    "seed_bot_state_legacy",
                    lambda c: c.table("bot_state").upsert(legacy_seed).execute(),
                )
            seed["db_healthy"] = True
            return seed
        except DatabaseUnavailableError as exc:
            return {
                "id": 1,
                "cash_balance": config.DEFAULT_PAPER_CASH_USDT,
                "cash_balance_inr": config.DEFAULT_PAPER_CASH_INR,
                "cash_balance_usdt": config.DEFAULT_PAPER_CASH_USDT,
                "daily_pnl": 0.0,
                "consecutive_errors": 0,
                "is_paused": True,
                "pause_reason": str(exc),
                "last_stock_run": None,
                "last_crypto_run": None,
                "db_healthy": False,
            }

    def update_bot_state(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Update singleton bot_state fields with UTC timestamp; fail closed on schema mismatch."""
        payload = {**fields, "updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            resp = self._execute_with_retry(
                "update_bot_state",
                lambda c: c.table("bot_state").update(payload).eq("id", 1).execute(),
            )
            rows = getattr(resp, "data", None) or []
            return dict(rows[0]) if rows else payload
        except DatabaseUnavailableError as exc:
            msg = str(exc)
            if (
                "cash_balance_inr" in payload or "cash_balance_usdt" in payload or "last_pnl_reset_date" in payload
            ) and ("PGRST204" in msg or "column" in msg.lower()):
                self._fail_closed = True
                self._fail_reason = (
                    "Supabase bot_state schema outdated (missing INR/USDT/reset columns) — "
                    "run migrations/upgrade_schema.sql in Supabase SQL Editor."
                )
                logger.critical(self._fail_reason)
                raise DatabaseUnavailableError(self._fail_reason) from exc
            raise

    def reset_daily_pnl(self, ist_date_str: str) -> dict[str, Any]:
        """Reset daily_pnl to 0.0 for the new IST trading day."""
        try:
            return self.update_bot_state({"daily_pnl": 0.0, "last_pnl_reset_date": ist_date_str})
        except DatabaseUnavailableError as exc:
            if "last_pnl_reset_date" in str(exc):
                return self.update_bot_state({"daily_pnl": 0.0})
            raise

    def set_paused(self, paused: bool, reason: str = "") -> dict[str, Any]:
        """Set or clear the circuit-breaker pause flag in bot_state."""
        clean_reason = redact_secrets(reason) if paused else ""
        try:
            return self.update_bot_state({"is_paused": paused, "pause_reason": clean_reason})
        except DatabaseUnavailableError:
            self._fail_closed = True
            self._fail_reason = clean_reason or "Database unreachable"
            return {"id": 1, "is_paused": True, "pause_reason": self._fail_reason, "db_healthy": False}

    def increment_consecutive_errors(self, error_msg: str) -> int:
        """Increment consecutive_errors and return updated count."""
        state = self.get_bot_state()
        if not state.get("db_healthy", False):
            return config.CONSECUTIVE_ERROR_LIMIT
        new_count = int(state.get("consecutive_errors", 0)) + 1
        updates: dict[str, Any] = {"consecutive_errors": new_count}
        if new_count >= config.CONSECUTIVE_ERROR_LIMIT:
            updates["is_paused"] = True
            updates["pause_reason"] = redact_secrets(
                f"Auto-halt: {new_count} consecutive errors ({error_msg[:180]})"
            )
        self.update_bot_state(updates)
        return new_count

    def reset_consecutive_errors(self) -> None:
        """Reset consecutive_errors counter after a clean execution cycle."""
        try:
            state = self.get_bot_state()
            if state.get("db_healthy", False) and int(state.get("consecutive_errors", 0)) > 0:
                self.update_bot_state({"consecutive_errors": 0})
        except DatabaseUnavailableError:
            pass

    def get_open_positions(self, market: str | None = None) -> list[dict[str, Any]]:
        """Fetch all OPEN positions, optionally filtered by market ('NSE' or 'CRYPTO')."""
        def _query(client: Any) -> Any:
            q = client.table("positions").select("*").eq("status", "OPEN")
            if market:
                q = q.eq("market", market)
            return q.order("opened_at", desc=False).execute()

        resp = self._execute_with_retry("get_open_positions", _query)
        return [dict(r) for r in (getattr(resp, "data", None) or [])]

    def insert_position(self, position: dict[str, Any]) -> dict[str, Any]:
        """Insert a new OPEN position row."""
        resp = self._execute_with_retry(
            "insert_position",
            lambda c: c.table("positions").insert(position).execute(),
        )
        rows = getattr(resp, "data", None) or []
        return dict(rows[0]) if rows else position

    def close_position(self, position_id: str) -> dict[str, Any] | None:
        """Mark an open position CLOSED with UTC timestamp."""
        payload = {"status": "CLOSED", "closed_at": datetime.now(timezone.utc).isoformat()}
        resp = self._execute_with_retry(
            "close_position",
            lambda c: c.table("positions").update(payload).eq("id", position_id).execute(),
        )
        rows = getattr(resp, "data", None) or []
        return dict(rows[0]) if rows else None

    def has_idempotency_key(self, idempotency_key: str) -> bool:
        """Check whether an idempotency key already exists in trade_logs."""
        resp = self._execute_with_retry(
            "has_idempotency_key",
            lambda c: c.table("trade_logs").select("id").eq("idempotency_key", idempotency_key).limit(1).execute(),
        )
        return bool(getattr(resp, "data", None))

    def insert_trade_log(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert a trade log row (enforcing unique idempotency_key)."""
        clean_record = {
            **record,
            "agent_reasoning": redact_secrets(str(record.get("agent_reasoning", ""))),
        }
        try:
            resp = self._execute_with_retry(
                "insert_trade_log",
                lambda c: c.table("trade_logs").insert(clean_record).execute(),
            )
        except DatabaseUnavailableError as exc:
            msg = str(exc)
            if "PGRST204" in msg or "column" in msg.lower():
                legacy_record = {
                    k: v
                    for k, v in clean_record.items()
                    if k not in ("pnl_native", "pnl_usd", "is_exit")
                }
                resp = self._execute_with_retry(
                    "insert_trade_log_legacy",
                    lambda c: c.table("trade_logs").insert(legacy_record).execute(),
                )
            else:
                raise
        rows = getattr(resp, "data", None) or []
        return dict(rows[0]) if rows else clean_record

    def execute_trade_atomic(
        self,
        *,
        symbol: str,
        market: str,
        action: str,
        price: float,
        quantity: float,
        stop_loss: float,
        take_profit: float,
        momentum_score: float,
        fee_native: float,
        pnl_native: float,
        pnl_usd: float,
        daily_pnl_delta_usd: float,
        risk_level: str,
        agent_reasoning: str,
        mode: str,
        idempotency_key: str,
        max_open_positions: int = 5,
        switch_out_id: str | None = None,
        switch_credit_market: str | None = None,
        switch_credit_native: float = 0.0,
    ) -> dict[str, Any]:
        """
        Execute trade entry (+ optional momentum switch close) atomically.
        Uses Postgres ACID RPC `execute_trade_atomic` when available, falling back
        to a serialized lock with compensating rollback for in-memory tests.
        """
        client = self._get_client()
        if callable(getattr(client, "rpc", None)):
            rpc_params = {
                "p_symbol": symbol,
                "p_market": market.upper(),
                "p_action": action.upper(),
                "p_price": float(price),
                "p_quantity": float(quantity),
                "p_stop_loss": float(stop_loss),
                "p_take_profit": float(take_profit),
                "p_momentum_score": float(momentum_score),
                "p_fee_native": float(fee_native),
                "p_pnl_native": float(pnl_native),
                "p_pnl_usd": float(pnl_usd),
                "p_daily_pnl_delta_usd": float(daily_pnl_delta_usd),
                "p_risk_level": risk_level.upper(),
                "p_agent_reasoning": redact_secrets(str(agent_reasoning)),
                "p_mode": mode.upper(),
                "p_idempotency_key": idempotency_key,
                "p_max_open_positions": int(max_open_positions),
                "p_switch_out_id": switch_out_id,
                "p_switch_credit_market": switch_credit_market.upper() if switch_credit_market else None,
                "p_switch_credit_native": float(switch_credit_native),
            }
            try:
                resp = self._execute_with_retry(
                    "execute_trade_atomic",
                    lambda c: c.rpc("execute_trade_atomic", rpc_params).execute(),
                )
                data = getattr(resp, "data", None)
                if isinstance(data, dict):
                    return data
            except DatabaseUnavailableError as exc:
                msg = str(exc).lower()
                if "pgrst202" not in msg and "could not find the function" not in msg:
                    raise

        with self._lock:
            state = self.get_bot_state()
            if not state.get("db_healthy", True) or state.get("is_paused", False):
                raise RuntimeError(state.get("pause_reason") or "Bot paused prior to execution.")
            if self.has_idempotency_key(idempotency_key):
                raise RuntimeError(f"Duplicate idempotency_key {idempotency_key}")

            cash_inr = float(state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR))
            cash_usdt = float(state.get("cash_balance_usdt", state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT)))
            daily_pnl_usd = float(state.get("daily_pnl", 0.0))

            switched_pos = None
            if switch_out_id:
                open_rows = self.get_open_positions()
                switched_pos = next((p for p in open_rows if str(p.get("id")) == str(switch_out_id)), None)
                if switched_pos is None:
                    raise RuntimeError(f"Momentum switch target {switch_out_id} is no longer OPEN.")
                credit_mkt = (switch_credit_market or str(switched_pos.get("market", market))).upper()
                if credit_mkt == "NSE":
                    cash_inr += float(switch_credit_native)
                else:
                    cash_usdt += float(switch_credit_native)
                self.close_position(str(switch_out_id))

            open_after = self.get_open_positions()
            if len(open_after) >= max_open_positions:
                if switched_pos is not None:
                    self._restore_open_position(str(switch_out_id))
                raise RuntimeError(f"MAX_OPEN_POSITIONS ({len(open_after)}/{max_open_positions}) reached.")

            if any(
                str(p.get("symbol", "")).upper() == symbol.upper()
                and str(p.get("side", "")).upper() == action.upper()
                for p in open_after
            ):
                if switched_pos is not None:
                    self._restore_open_position(str(switch_out_id))
                raise RuntimeError(f"Duplicate OPEN position exists for {symbol} ({action}).")

            notional = float(price) * float(quantity)
            if market.upper() == "NSE":
                if cash_inr + 1e-6 < (notional + float(fee_native)):
                    if switched_pos is not None:
                        self._restore_open_position(str(switch_out_id))
                    raise RuntimeError(f"Insufficient INR cash ({cash_inr:.2f} < {notional + fee_native:.2f}).")
                new_cash_inr = max(0.0, cash_inr - notional - float(fee_native))
                new_cash_usdt = max(0.0, cash_usdt)
            else:
                if cash_usdt + 1e-6 < (notional + float(fee_native)):
                    if switched_pos is not None:
                        self._restore_open_position(str(switch_out_id))
                    raise RuntimeError(f"Insufficient USDT cash ({cash_usdt:.4f} < {notional + fee_native:.4f}).")
                new_cash_inr = max(0.0, cash_inr)
                new_cash_usdt = max(0.0, cash_usdt - notional - float(fee_native))

            inserted_pos = self.insert_position(
                {
                    "symbol": symbol,
                    "market": market.upper(),
                    "side": action.upper(),
                    "entry_price": float(price),
                    "quantity": float(quantity),
                    "stop_loss": float(stop_loss),
                    "take_profit": float(take_profit),
                    "momentum_score": float(momentum_score),
                    "status": "OPEN",
                    "mode": mode.upper(),
                }
            )
            try:
                trade_rec = self.insert_trade_log(
                    {
                        "idempotency_key": idempotency_key,
                        "symbol": symbol,
                        "market": market.upper(),
                        "action": action.upper(),
                        "price": float(price),
                        "quantity": float(quantity),
                        "fee": float(fee_native),
                        "pnl": round(float(pnl_usd), 4),
                        "pnl_native": round(float(pnl_native), 4),
                        "pnl_usd": round(float(pnl_usd), 4),
                        "is_exit": False,
                        "risk_level": risk_level.upper(),
                        "agent_reasoning": agent_reasoning,
                        "mode": mode.upper(),
                    }
                )
            except Exception:
                if inserted_pos.get("id"):
                    self.close_position(str(inserted_pos["id"]))
                if switched_pos is not None:
                    self._restore_open_position(str(switch_out_id))
                raise

            self.update_bot_state(
                {
                    "cash_balance": round(new_cash_usdt, 4),
                    "cash_balance_inr": round(new_cash_inr, 2),
                    "cash_balance_usdt": round(new_cash_usdt, 4),
                    "daily_pnl": round(daily_pnl_usd + float(daily_pnl_delta_usd), 4),
                    "consecutive_errors": 0,
                }
            )
            return {
                "position": inserted_pos,
                "trade_record": trade_rec,
                "cash_balance_inr": round(new_cash_inr, 2),
                "cash_balance_usdt": round(new_cash_usdt, 4),
            }

    def close_position_atomic(
        self,
        *,
        position_id: str,
        market: str,
        exit_action: str,
        exit_price: float,
        exit_qty: float,
        exit_fee_native: float,
        net_proceeds_native: float,
        pnl_native: float,
        pnl_usd: float,
        agent_reasoning: str,
        mode: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Close an OPEN position, log exit trade, and credit wallet cash atomically."""
        client = self._get_client()
        if callable(getattr(client, "rpc", None)):
            rpc_params = {
                "p_position_id": str(position_id),
                "p_exit_action": exit_action.upper(),
                "p_exit_price": float(exit_price),
                "p_exit_qty": float(exit_qty),
                "p_exit_fee_native": float(exit_fee_native),
                "p_net_proceeds_native": float(net_proceeds_native),
                "p_pnl_native": float(pnl_native),
                "p_pnl_usd": float(pnl_usd),
                "p_agent_reasoning": redact_secrets(str(agent_reasoning)),
                "p_mode": mode.upper(),
                "p_idempotency_key": idempotency_key,
            }
            try:
                resp = self._execute_with_retry(
                    "close_position_atomic",
                    lambda c: c.rpc("close_position_atomic", rpc_params).execute(),
                )
                data = getattr(resp, "data", None)
                if isinstance(data, dict):
                    return data
            except DatabaseUnavailableError as exc:
                msg = str(exc).lower()
                if "pgrst202" not in msg and "could not find the function" not in msg:
                    raise

        with self._lock:
            if self.has_idempotency_key(idempotency_key):
                return {"already_closed": True}
            open_rows = self.get_open_positions()
            pos = next((p for p in open_rows if str(p.get("id")) == str(position_id)), None)
            if pos is None:
                return {"already_closed": True}

            state = self.get_bot_state()
            cash_inr = float(state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR))
            cash_usdt = float(state.get("cash_balance_usdt", state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT)))
            daily_pnl_usd = float(state.get("daily_pnl", 0.0))

            mkt_upper = str(pos.get("market", market)).upper()
            if mkt_upper == "NSE":
                cash_inr = max(0.0, cash_inr + float(net_proceeds_native))
            else:
                cash_usdt = max(0.0, cash_usdt + float(net_proceeds_native))

            self.close_position(str(position_id))
            try:
                trade_rec = self.insert_trade_log(
                    {
                        "idempotency_key": idempotency_key,
                        "symbol": str(pos.get("symbol", "")),
                        "market": mkt_upper,
                        "action": exit_action.upper(),
                        "price": float(exit_price),
                        "quantity": float(exit_qty),
                        "fee": float(exit_fee_native),
                        "pnl": round(float(pnl_usd), 4),
                        "pnl_native": round(float(pnl_native), 4),
                        "pnl_usd": round(float(pnl_usd), 4),
                        "is_exit": True,
                        "risk_level": "LOW",
                        "agent_reasoning": agent_reasoning,
                        "mode": mode.upper(),
                    }
                )
            except Exception:
                self._restore_open_position(str(position_id))
                raise

            self.update_bot_state(
                {
                    "cash_balance": round(cash_usdt, 4),
                    "cash_balance_inr": round(cash_inr, 2),
                    "cash_balance_usdt": round(cash_usdt, 4),
                    "daily_pnl": round(daily_pnl_usd + float(pnl_usd), 4),
                }
            )
            return {
                "already_closed": False,
                "position": pos,
                "trade_record": trade_rec,
                "cash_balance_inr": round(cash_inr, 2),
                "cash_balance_usdt": round(cash_usdt, 4),
            }

    def _restore_open_position(self, position_id: str) -> None:
        """Best-effort rollback if a multi-step non-RPC close/open needs reverting."""
        try:
            self._execute_with_retry(
                "restore_open_position",
                lambda c: c.table("positions").update({"status": "OPEN", "closed_at": None}).eq("id", position_id).execute(),
                critical=False,
            )
        except Exception:
            pass

    def get_recent_trade_logs(self, limit: int = 50, market: str | None = None) -> list[dict[str, Any]]:
        """Return newest trade_logs entries, optionally filtered by market ('NSE' or 'CRYPTO')."""
        def _query(c: Any) -> Any:
            q = c.table("trade_logs").select("*")
            if market:
                q = q.eq("market", market.upper())
            return q.order("created_at", desc=True).limit(limit).execute()

        resp = self._execute_with_retry("get_recent_trade_logs", _query)
        return [dict(r) for r in (getattr(resp, "data", None) or [])]

    def get_recent_positions(self, limit: int = 100, market: str | None = None) -> list[dict[str, Any]]:
        """Return newest OPEN and CLOSED positions for enriching closed-trade SL/TP/R:R history."""
        def _query(c: Any) -> Any:
            q = c.table("positions").select("*")
            if market:
                q = q.eq("market", market.upper())
            return q.order("opened_at", desc=True).limit(limit).execute()

        resp = self._execute_with_retry("get_recent_positions", _query)
        return [dict(r) for r in (getattr(resp, "data", None) or [])]

    def count_trades_since(
        self,
        since_utc: datetime,
        actions: tuple[str, ...] = ("BUY", "SELL"),
        entry_only: bool = True,
        market: str | None = None,
    ) -> int:
        """Count executed trades since UTC timestamp (excluding SL/TP exits when entry_only=True)."""
        since_iso = since_utc.isoformat()

        def _query(c: Any) -> Any:
            q = (
                c.table("trade_logs")
                .select("id, idempotency_key, action, market, is_exit, agent_reasoning")
                .in_("action", list(actions))
                .gte("created_at", since_iso)
            )
            if market:
                q = q.eq("market", market.upper())
            return q.limit(10000).execute()

        resp = self._execute_with_retry("count_trades_since", _query)
        rows = getattr(resp, "data", None) or []
        if not entry_only:
            return len(rows)

        count = 0
        for r in rows:
            if r.get("is_exit") is True:
                continue
            idem = str(r.get("idempotency_key", ""))
            reason = str(r.get("agent_reasoning", ""))
            if idem.startswith("EXIT-") or reason.startswith(("[SL_HIT]", "[TP_HIT]", "[INTRADAY_SQUAREOFF]")):
                continue
            count += 1
        return count

    def get_last_symbol_trade_time(self, symbol: str) -> datetime | None:
        """Return UTC timestamp of the most recent BUY/SELL for symbol, if any."""
        resp = self._execute_with_retry(
            "get_last_symbol_trade_time",
            lambda c: (
                c.table("trade_logs")
                .select("created_at")
                .eq("symbol", symbol)
                .in_("action", ["BUY", "SELL"])
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            ),
        )
        rows = getattr(resp, "data", None) or []
        if not rows:
            return None
        raw_ts = rows[0].get("created_at")
        if not raw_ts:
            return None
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def insert_audit_log(
        self,
        event_type: str,
        severity: str = "INFO",
        symbol: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Append an immutable audit log entry with secret-sanitized details."""
        safe_details = {
            k: redact_secrets(str(v)) if isinstance(v, str) else v
            for k, v in (details or {}).items()
        }
        payload = {
            "event_type": event_type,
            "severity": severity,
            "symbol": symbol,
            "details": safe_details,
        }
        try:
            resp = self._execute_with_retry(
                "insert_audit_log",
                lambda c: c.table("audit_logs").insert(payload).execute(),
            )
            rows = getattr(resp, "data", None) or []
            return dict(rows[0]) if rows else payload
        except DatabaseUnavailableError:
            return None

    def get_recent_audit_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return newest audit_logs entries."""
        resp = self._execute_with_retry(
            "get_recent_audit_logs",
            lambda c: c.table("audit_logs").select("*").order("created_at", desc=True).limit(limit).execute(),
        )
        return [dict(r) for r in (getattr(resp, "data", None) or [])]

    def count_rejections_today(self) -> int:
        """Count GUARD_REJECTED audit events since UTC midnight."""
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        resp = self._execute_with_retry(
            "count_rejections_today",
            lambda c: (
                c.table("audit_logs")
                .select("id")
                .eq("event_type", "GUARD_REJECTED")
                .gte("created_at", day_start)
                .execute()
            ),
        )
        return len(getattr(resp, "data", None) or [])

    def get_daily_window_counts(self) -> tuple[int, int]:
        """Return (trades_last_hour, trades_today_utc)."""
        now = datetime.now(timezone.utc)
        one_hour_ago = now - timedelta(hours=1)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return self.count_trades_since(one_hour_ago), self.count_trades_since(day_start)

    # ── Safe Analytics Persistence Helpers (Never halt main scan loop) ──

    def insert_signal_outcome(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Persist a REJECTED or NEAR_MISS signal outcome for Guardrail ROI & radar tracking."""
        payload = {
            **record,
            "block_reason": redact_secrets(str(record.get("block_reason", ""))),
            "checked_24h": bool(record.get("checked_24h", False)),
        }
        try:
            resp = self._execute_with_retry(
                "insert_signal_outcome",
                lambda c: c.table("signal_outcomes").insert(payload).execute(),
                critical=False,
            )
            rows = getattr(resp, "data", None) or []
            return dict(rows[0]) if rows else payload
        except Exception as exc:
            logger.warning("Analytics insert_signal_outcome skipped: %s", redact_secrets(str(exc)))
            return None

    def get_signal_outcomes(
        self,
        limit: int = 50,
        outcome_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent signal_outcomes safely without failing closed on missing table."""
        def _query(client: Any) -> Any:
            q = client.table("signal_outcomes").select("*")
            if outcome_type:
                q = q.eq("outcome_type", outcome_type)
            return q.order("created_at", desc=True).limit(limit).execute()

        try:
            resp = self._execute_with_retry("get_signal_outcomes", _query, critical=False)
            return [dict(r) for r in (getattr(resp, "data", None) or [])]
        except Exception as exc:
            logger.warning("Analytics get_signal_outcomes skipped: %s", redact_secrets(str(exc)))
            return []

    def get_unchecked_signal_outcomes(
        self,
        older_than_hours: int = 24,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return unchecked signal_outcomes older than ``older_than_hours`` hours."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=older_than_hours)).isoformat()
        try:
            resp = self._execute_with_retry(
                "get_unchecked_signal_outcomes",
                lambda c: (
                    c.table("signal_outcomes")
                    .select("*")
                    .eq("checked_24h", False)
                    .lte("created_at", cutoff)
                    .order("created_at", desc=False)
                    .limit(limit)
                    .execute()
                ),
                critical=False,
            )
            return [dict(r) for r in (getattr(resp, "data", None) or [])]
        except Exception as exc:
            logger.warning("Analytics get_unchecked_signal_outcomes skipped: %s", redact_secrets(str(exc)))
            return []

    def update_signal_outcome(self, outcome_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Update 24h evaluation fields on a signal_outcomes row safely."""
        try:
            resp = self._execute_with_retry(
                "update_signal_outcome",
                lambda c: c.table("signal_outcomes").update(fields).eq("id", outcome_id).execute(),
                critical=False,
            )
            rows = getattr(resp, "data", None) or []
            return dict(rows[0]) if rows else fields
        except Exception as exc:
            logger.warning("Analytics update_signal_outcome skipped: %s", redact_secrets(str(exc)))
            return None

    def upsert_daily_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """Upsert a daily equity/benchmark snapshot safely."""
        try:
            resp = self._execute_with_retry(
                "upsert_daily_snapshot",
                lambda c: c.table("daily_snapshots").upsert(snapshot, on_conflict="snapshot_date").execute(),
                critical=False,
            )
            rows = getattr(resp, "data", None) or []
            return dict(rows[0]) if rows else snapshot
        except Exception as exc:
            logger.warning("Analytics upsert_daily_snapshot skipped: %s", redact_secrets(str(exc)))
            return None

    def get_daily_snapshots(self, limit: int = 90) -> list[dict[str, Any]]:
        """Return chronological daily equity snapshots safely."""
        try:
            resp = self._execute_with_retry(
                "get_daily_snapshots",
                lambda c: (
                    c.table("daily_snapshots")
                    .select("*")
                    .order("snapshot_date", desc=False)
                    .limit(limit)
                    .execute()
                ),
                critical=False,
            )
            return [dict(r) for r in (getattr(resp, "data", None) or [])]
        except Exception as exc:
            logger.warning("Analytics get_daily_snapshots skipped: %s", redact_secrets(str(exc)))
            return []


_DEFAULT_DB: DatabaseClient | None = None
_DB_LOCK = threading.Lock()


def get_db() -> DatabaseClient:
    """Return process-wide DatabaseClient singleton."""
    global _DEFAULT_DB
    with _DB_LOCK:
        if _DEFAULT_DB is None:
            _DEFAULT_DB = DatabaseClient()
        return _DEFAULT_DB
