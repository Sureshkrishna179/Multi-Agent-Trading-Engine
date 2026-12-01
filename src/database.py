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
        """Update singleton bot_state fields with UTC timestamp."""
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
                "cash_balance_inr" in payload or "cash_balance_usdt" in payload
            ) and ("PGRST204" in msg or "column" in msg.lower()):
                fallback_payload = {
                    k: v
                    for k, v in payload.items()
                    if k not in ("cash_balance_inr", "cash_balance_usdt")
                }
                resp = self._execute_with_retry(
                    "update_bot_state_legacy",
                    lambda c: c.table("bot_state").update(fallback_payload).eq("id", 1).execute(),
                )
                rows = getattr(resp, "data", None) or []
                return dict(rows[0]) if rows else fallback_payload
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
        resp = self._execute_with_retry(
            "insert_trade_log",
            lambda c: c.table("trade_logs").insert(clean_record).execute(),
        )
        rows = getattr(resp, "data", None) or []
        return dict(rows[0]) if rows else clean_record

    def get_recent_trade_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return newest trade_logs entries."""
        resp = self._execute_with_retry(
            "get_recent_trade_logs",
            lambda c: c.table("trade_logs").select("*").order("created_at", desc=True).limit(limit).execute(),
        )
        return [dict(r) for r in (getattr(resp, "data", None) or [])]

    def count_trades_since(
        self,
        since_utc: datetime,
        actions: tuple[str, ...] = ("BUY", "SELL"),
    ) -> int:
        """Count executed trades since the given UTC timestamp."""
        since_iso = since_utc.isoformat()
        resp = self._execute_with_retry(
            "count_trades_since",
            lambda c: (
                c.table("trade_logs")
                .select("id")
                .in_("action", list(actions))
                .gte("created_at", since_iso)
                .execute()
            ),
        )
        return len(getattr(resp, "data", None) or [])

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
