"""
Mandatory Safety, Guardrail & Malfunction Verification Suite
============================================================
Verifies fail-closed protection across all 8 required malfunction scenarios
plus privilege isolation, PIN protection, and fail-closed DB behavior.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import app as gradio_app
from src import config, execution_engine, pipeline, security_audit
from src.database import DatabaseClient
from src.notifier import TelegramNotifier, truncate_on_word_boundary
from src.scheduler import run_stock_scan_cycle
from src.trade_guard import (
    IST,
    MarketSnapshot,
    evaluate_trade_guard,
    is_nse_market_open,
    reset_feed_failure_streak,
)


class _FakeResp:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class _FakeQuery:
    def __init__(self, store: dict[str, list[dict[str, Any]]], table_name: str) -> None:
        self._store = store
        self._table = table_name
        self._op = "select"
        self._payload: Any = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_col: str | None = None
        self._order_desc = False
        self._limit_n: int | None = None

    def select(self, *_args: Any) -> _FakeQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict[str, Any]) -> _FakeQuery:
        self._op = "insert"
        self._payload = dict(payload)
        return self

    def update(self, payload: dict[str, Any]) -> _FakeQuery:
        self._op = "update"
        self._payload = dict(payload)
        return self

    def upsert(self, payload: dict[str, Any]) -> _FakeQuery:
        self._op = "upsert"
        self._payload = dict(payload)
        return self

    def eq(self, col: str, val: Any) -> _FakeQuery:
        self._filters.append(("eq", col, val))
        return self

    def in_(self, col: str, vals: list[Any]) -> _FakeQuery:
        self._filters.append(("in", col, set(vals)))
        return self

    def gte(self, col: str, val: Any) -> _FakeQuery:
        self._filters.append(("gte", col, val))
        return self

    def lte(self, col: str, val: Any) -> _FakeQuery:
        self._filters.append(("lte", col, val))
        return self

    def order(self, col: str, desc: bool = False) -> _FakeQuery:
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, n: int) -> _FakeQuery:
        self._limit_n = n
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, col, val in self._filters:
            rv = row.get(col)
            if op == "eq" and rv != val:
                return False
            if op == "in" and rv not in val:
                return False
            if op == "gte":
                if rv is None or str(rv) < str(val):
                    return False
            if op == "lte":
                if rv is None or str(rv) > str(val):
                    return False
        return True

    def execute(self) -> _FakeResp:
        rows = self._store.setdefault(self._table, [])
        now_iso = datetime.now(timezone.utc).isoformat()

        if self._op == "select":
            matched = [dict(r) for r in rows if self._matches(r)]
            order_col = self._order_col
            if order_col:
                matched.sort(key=lambda r: str(r.get(order_col, "")), reverse=self._order_desc)
            if self._limit_n is not None:
                matched = matched[: self._limit_n]
            return _FakeResp(matched)

        if self._op == "insert":
            rec = dict(self._payload)
            rec.setdefault("id", str(uuid.uuid4()))
            if self._table == "positions":
                rec.setdefault("opened_at", now_iso)
            else:
                rec.setdefault("created_at", now_iso)
            if self._table == "trade_logs":
                for existing in rows:
                    if existing.get("idempotency_key") == rec.get("idempotency_key"):
                        raise RuntimeError("duplicate key value violates unique constraint idempotency_key")
            rows.append(rec)
            return _FakeResp([dict(rec)])

        if self._op == "update":
            updated = []
            for row in rows:
                if self._matches(row):
                    row.update(self._payload)
                    updated.append(dict(row))
            return _FakeResp(updated)

        if self._op == "upsert":
            rec = dict(self._payload)
            key_field = "snapshot_date" if self._table == "daily_snapshots" else "id"
            for row in rows:
                if row.get(key_field) == rec.get(key_field) and rec.get(key_field) is not None:
                    row.update(rec)
                    return _FakeResp([dict(row)])
            rec.setdefault("id", str(uuid.uuid4()))
            rows.append(rec)
            return _FakeResp([dict(rec)])

        return _FakeResp([])


class FakeSupabaseClient:
    """In-memory stand-in for supabase.Client for deterministic unit tests."""

    def __init__(self, initial_cash: float = 10_000.0, initial_cash_inr: float = 100_000.0) -> None:
        self.store: dict[str, list[dict[str, Any]]] = {
            "bot_state": [
                {
                    "id": 1,
                    "cash_balance": initial_cash,
                    "cash_balance_usdt": initial_cash,
                    "cash_balance_inr": initial_cash_inr,
                    "daily_pnl": 0.0,
                    "consecutive_errors": 0,
                    "is_paused": False,
                    "pause_reason": "",
                    "last_stock_run": None,
                    "last_crypto_run": None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
            "positions": [],
            "trade_logs": [],
            "audit_logs": [],
            "signal_outcomes": [],
            "daily_snapshots": [],
        }

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self.store, name)


class _DummyNotifier(TelegramNotifier):
    def __init__(self) -> None:
        super().__init__(bot_token="", chat_id="")
        self.messages: list[str] = []

    def send_raw(self, message: str) -> bool:
        from src.security_audit import redact_secrets

        self.messages.append(redact_secrets(message))
        return True


def _valid_proposal(symbol: str = "BTC/USDT", momentum_score: float = 0.75) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "market": "CRYPTO",
        "action": "BUY",
        "entry_price": 100.0,
        "stop_loss": 95.0,
        "take_profit": 112.0,
        "confidence": 0.8,
        "momentum_score": momentum_score,
        "reasoning": "Strong multi-agent bullish breakout consensus.",
        "risk_level": "LOW",
    }


def _fresh_snapshot(symbol: str = "BTC/USDT", price: float = 100.0) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        price=price,
        prev_close=99.0,
        timestamp_utc=datetime.now(timezone.utc) - timedelta(seconds=5),
    )


@pytest.fixture(autouse=True)
def _reset_paper_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRADING_MODE", "PAPER")
    monkeypatch.setattr(config, "CONFIRM_LIVE_TRADING", "NO")
    monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 5)
    monkeypatch.setattr(config, "MAX_POSITION_SIZE_PCT", 0.15)
    monkeypatch.setattr(config, "MAX_DAILY_LOSS_PCT", 0.03)
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 6)
    monkeypatch.setattr(config, "MAX_TRADES_PER_HOUR", 2)
    monkeypatch.setattr(config, "MOMENTUM_SWITCH_THRESHOLD", 0.25)
    monkeypatch.setattr(config, "MAX_PRICE_STALENESS_SEC", 120)
    monkeypatch.setattr(config, "SYMBOL_COOLDOWN_SEC", 1800)
    monkeypatch.setattr(config, "MIN_CONVICTION_SCORE", 0.30)
    monkeypatch.setattr(config, "MIN_RISK_REWARD_RATIO", 2.0)
    monkeypatch.setattr(config, "MIN_REWARD_TO_FEE_RATIO", 5.0)
    monkeypatch.setattr(config, "MIN_NSE_ORDER_VALUE_INR", 5000.0)
    monkeypatch.setattr(config, "ALLOW_CRYPTO_SHORT", "NO")
    monkeypatch.setattr(config, "USD_INR_RATE", 85.0)
    monkeypatch.setattr(config, "MAX_PRICE_DRIFT_PCT", 0.01)
    monkeypatch.setattr(config, "NSE_CLOSE_CUTOFF_IST", "15:10")
    monkeypatch.setattr(config, "DEFAULT_PAPER_CASH_INR", 100_000.0)
    monkeypatch.setattr(config, "DEFAULT_PAPER_CASH_USDT", 10_000.0)
    monkeypatch.setattr(config, "NSE_HOLIDAYS", set(config.DEFAULT_NSE_HOLIDAYS))
    reset_feed_failure_streak()


# 1. Malformed JSON, missing stop-loss, or negative/NaN price
@pytest.mark.parametrize(
    "bad_proposal",
    [
        "{not-valid-json",
        {
            "symbol": "BTC/USDT", "market": "CRYPTO", "action": "BUY",
            "entry_price": 100.0, "take_profit": 110.0, "confidence": 0.8,
            "reasoning": "Missing SL",
        },
        {
            "symbol": "BTC/USDT", "market": "CRYPTO", "action": "BUY",
            "entry_price": -50.0, "stop_loss": 95.0, "take_profit": 110.0,
            "confidence": 0.8, "reasoning": "Negative entry",
        },
        {
            "symbol": "BTC/USDT", "market": "CRYPTO", "action": "BUY",
            "entry_price": float("nan"), "stop_loss": 95.0, "take_profit": 110.0,
            "confidence": 0.8, "reasoning": "NaN entry",
        },
        {
            "symbol": "BTC/USDT", "market": "CRYPTO", "action": "BUY",
            "entry_price": 100.0, "stop_loss": 105.0, "take_profit": 110.0,
            "confidence": 0.8, "reasoning": "Inverted SL",
        },
    ],
)
def test_malformed_or_invalid_proposal_blocked(bad_proposal: Any) -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    decision = evaluate_trade_guard(bad_proposal, _fresh_snapshot(), db, notifier=notifier)
    assert decision.approved is False
    assert decision.action == "HOLD"

    exec_res = execution_engine.execute_decision(decision, db, notifier=notifier)
    assert exec_res["executed"] is False
    assert len(fake_supa.store["positions"]) == 0
    assert len(fake_supa.store["trade_logs"]) == 0
    assert len(fake_supa.store["audit_logs"]) == 1


# 2. Stale market price beyond MAX_PRICE_STALENESS_SEC
def test_stale_price_blocked() -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()
    stale_snap = MarketSnapshot(
        symbol="BTC/USDT",
        price=100.0,
        prev_close=99.0,
        timestamp_utc=datetime.now(timezone.utc) - timedelta(seconds=config.MAX_PRICE_STALENESS_SEC + 30),
    )

    decision = evaluate_trade_guard(_valid_proposal(), stale_snap, db, notifier=notifier)
    assert decision.approved is False
    assert "Stale market price" in decision.reason
    assert len(fake_supa.store["positions"]) == 0


# 3. Duplicate / retried trade hits idempotency lock
def test_duplicate_idempotency_key_blocked() -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()
    fixed_key = "BTC/USDT-BUY-TEST-IDEM-1"

    d1 = evaluate_trade_guard(_valid_proposal(), _fresh_snapshot(), db, notifier=notifier, idempotency_key=fixed_key)
    assert d1.approved is True
    r1 = execution_engine.execute_decision(d1, db, notifier=notifier)
    assert r1["executed"] is True
    assert len(fake_supa.store["trade_logs"]) == 1

    d2 = evaluate_trade_guard(_valid_proposal(), _fresh_snapshot(), db, notifier=notifier, idempotency_key=fixed_key)
    assert d2.approved is False
    assert "idempotency" in d2.reason.lower()
    assert len(fake_supa.store["trade_logs"]) == 1


# 4. Hourly & Daily trade rate limits enforced
def test_hourly_and_daily_rate_limits_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()
    monkeypatch.setattr(config, "MAX_TRADES_PER_HOUR", 2)
    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 3)

    for idx, sym in enumerate(("BTC/USDT", "ETH/USDT")):
        d = evaluate_trade_guard(
            _valid_proposal(symbol=sym),
            _fresh_snapshot(symbol=sym),
            db,
            notifier=notifier,
            idempotency_key=f"RATE-{idx}",
        )
        assert d.approved is True
        assert execution_engine.execute_decision(d, db, notifier=notifier)["executed"] is True

    d_hour_block = evaluate_trade_guard(
        _valid_proposal(symbol="SOL/USDT"),
        _fresh_snapshot(symbol="SOL/USDT"),
        db,
        notifier=notifier,
        idempotency_key="RATE-HOURLY-BLOCK",
    )
    assert d_hour_block.approved is False
    assert "Hourly trade limit" in d_hour_block.reason

    # Backdate prior 2 logs > 1h ago (same day) and consume 3rd daily slot, then hit daily limit
    for row in fake_supa.store["trade_logs"]:
        row["created_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    monkeypatch.setattr(config, "MAX_TRADES_PER_DAY", 2)
    d_day_block = evaluate_trade_guard(
        _valid_proposal(symbol="ADA/USDT"),
        _fresh_snapshot(symbol="ADA/USDT"),
        db,
        notifier=notifier,
        idempotency_key="RATE-DAILY-BLOCK",
    )
    assert d_day_block.approved is False
    assert "Daily trade limit" in d_day_block.reason


# 5. Daily loss breaches MAX_DAILY_LOSS_PCT and trips is_paused = True
def test_daily_loss_circuit_breaker_trips_pause() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    fake_supa.store["bot_state"][0]["daily_pnl"] = -350.0  # -3.5% > 3.0% limit
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    decision = evaluate_trade_guard(_valid_proposal(), _fresh_snapshot(), db, notifier=notifier)
    assert decision.approved is False
    assert "Daily loss" in decision.reason
    assert fake_supa.store["bot_state"][0]["is_paused"] is True
    assert any(a["event_type"] == "CIRCUIT_BREAKER" for a in fake_supa.store["audit_logs"])
    assert len(notifier.messages) >= 1


# 6. Double-Lock blocks live execution unless TRADING_MODE=LIVE AND CONFIRM_LIVE_TRADING=YES
def test_double_lock_blocks_live_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    class _SpyLiveClient:
        def __init__(self) -> None:
            self.called = False

        def create_order(self, **_kwargs: Any) -> dict[str, Any]:
            self.called = True
            return {}

    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()
    spy_live = _SpyLiveClient()

    # Case A: PAPER mode -> live client must NOT be called
    monkeypatch.setattr(config, "TRADING_MODE", "PAPER")
    monkeypatch.setattr(config, "CONFIRM_LIVE_TRADING", "NO")
    d1 = evaluate_trade_guard(_valid_proposal(), _fresh_snapshot(), db, notifier=notifier, idempotency_key="DL-1")
    assert d1.approved is True
    res1 = execution_engine.execute_decision(d1, db, notifier=notifier, live_client=spy_live)
    assert res1["executed"] is True
    assert res1["mode"] == "PAPER"
    assert spy_live.called is False

    # Case B: TRADING_MODE=LIVE WITHOUT CONFIRM_LIVE_TRADING=YES -> live client still blocked
    monkeypatch.setattr(config, "TRADING_MODE", "LIVE")
    monkeypatch.setattr(config, "CONFIRM_LIVE_TRADING", "NO")
    assert config.is_live_trading_enabled() is False
    with pytest.raises(execution_engine.LiveTradingLockedError):
        execution_engine._place_live_binance_order("BTC/USDT", "BUY", 1.0, live_client=spy_live)
    assert spy_live.called is False


# 7. Momentum switch below MOMENTUM_SWITCH_THRESHOLD is rejected
def test_momentum_switch_below_threshold_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient()
    monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 1)
    monkeypatch.setattr(config, "MOMENTUM_SWITCH_THRESHOLD", 0.25)
    fake_supa.store["positions"].append(
        {
            "id": "pos-1",
            "symbol": "ETH/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 100.0,
            "quantity": 10.0,
            "stop_loss": 95.0,
            "take_profit": 110.0,
            "momentum_score": 0.65,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    # New momentum 0.75 vs weakest 0.65 => delta = 0.10 < 0.25 threshold
    decision = evaluate_trade_guard(
        _valid_proposal(symbol="SOL/USDT", momentum_score=0.75),
        _fresh_snapshot(symbol="SOL/USDT"),
        db,
        notifier=notifier,
        idempotency_key="MSW-1",
    )
    assert decision.approved is False
    assert decision.action == "SWITCH_SKIPPED"
    assert any(t["action"] == "SWITCH_SKIPPED" for t in fake_supa.store["trade_logs"])


# 8. Secret sanitizer strips API keys & tokens from tracebacks and Telegram messages
def test_secret_sanitizer_strips_keys_from_tracebacks_and_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_gemini = "AIzaSyTestSecretKey9876543210ABCDEF"
    fake_binance_sec = "super_secret_binance_key_xyz_999"
    monkeypatch.setattr(config, "GEMINI_API_KEY", fake_gemini)
    monkeypatch.setattr(config, "BINANCE_SECRET", fake_binance_sec)

    try:
        raise RuntimeError(f"Request failed with key={fake_gemini} and secret={fake_binance_sec}")
    except RuntimeError as exc:
        sanitized = security_audit.sanitize_exception(exc)

    assert fake_gemini not in sanitized
    assert fake_binance_sec not in sanitized
    assert "[REDACTED]" in sanitized

    notifier = _DummyNotifier()
    notifier.notify_critical_alert("API Leak Test", "BTC/USDT", f"Leak: {fake_gemini} / {fake_binance_sec}")
    assert len(notifier.messages) == 1
    assert fake_gemini not in notifier.messages[0]
    assert fake_binance_sec not in notifier.messages[0]


def test_agent_capability_isolation_and_gradio_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    violations = security_audit.audit_agent_capability_isolation()
    assert violations == []

    monkeypatch.setattr(config, "DASHBOARD_PIN", "4242")
    ok_good, _ = gradio_app.verify_dashboard_pin("4242")
    ok_bad, _ = gradio_app.verify_dashboard_pin("0000")
    assert ok_good is True
    assert ok_bad is False
    assert gradio_app.demo is not None


def test_momentum_switch_above_threshold_executes_and_tags_high_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient()
    monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 1)
    monkeypatch.setattr(config, "MOMENTUM_SWITCH_THRESHOLD", 0.25)
    fake_supa.store["positions"].append(
        {
            "id": "pos-1",
            "symbol": "ETH/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 100.0,
            "quantity": 10.0,
            "stop_loss": 95.0,
            "take_profit": 110.0,
            "momentum_score": 0.40,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    # New momentum 0.85 vs weakest 0.40 => delta = 0.45 >= 0.25 and 12% target >> ~0.6% hurdle
    decision = evaluate_trade_guard(
        _valid_proposal(symbol="SOL/USDT", momentum_score=0.85),
        _fresh_snapshot(symbol="SOL/USDT"),
        db,
        notifier=notifier,
        idempotency_key="MSW-PASS-1",
    )
    assert decision.approved is True
    assert decision.is_momentum_switch is True
    assert decision.risk_level == "HIGH"

    res = execution_engine.execute_decision(decision, db, notifier=notifier)
    assert res["executed"] is True
    assert res["risk_level"] == "HIGH"
    closed = [p for p in fake_supa.store["positions"] if p["id"] == "pos-1"]
    assert closed[0]["status"] == "CLOSED"


def test_supabase_unreachable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "SUPABASE_URL", "")
    monkeypatch.setattr(config, "SUPABASE_KEY", "")
    db = DatabaseClient(client=None)
    state = db.get_bot_state()
    assert state["is_paused"] is True
    assert state["db_healthy"] is False


def _nse_proposal(
    symbol: str = "RELIANCE.NS",
    entry: float = 1000.0,
    sl: float = 970.0,
    tp: float = 1080.0,
    momentum: float = 0.72,
    reasoning: str = "Strong institutional NSE breakout.",
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "market": "NSE",
        "action": "BUY",
        "entry_price": entry,
        "stop_loss": sl,
        "take_profit": tp,
        "confidence": 0.82,
        "momentum_score": momentum,
        "weighted_score": momentum,
        "reasoning": reasoning,
        "risk_level": "LOW",
    }


def _nse_snapshot(
    symbol: str = "RELIANCE.NS",
    price: float = 1000.0,
    now_utc: datetime | None = None,
) -> MarketSnapshot:
    ref = now_utc or datetime.now(timezone.utc)
    return MarketSnapshot(
        symbol=symbol,
        price=price,
        prev_close=price * 0.99,
        timestamp_utc=ref - timedelta(seconds=5),
    )


# 9. Strict non-bypassable NSE Market-Hours & Holiday Guard
@pytest.mark.parametrize(
    "label,ist_dt",
    [
        ("20:30 IST after close", datetime(2026, 12, 1, 20, 30)),
        ("09:10 IST pre-open", datetime(2026, 12, 1, 9, 10)),
        ("15:20 IST CAS window", datetime(2026, 12, 1, 15, 20)),
        ("Saturday weekend", datetime(2026, 12, 5, 11, 0)),
        ("2026-12-25 Christmas holiday", datetime(2026, 12, 25, 11, 0)),
    ],
)
def test_nse_blocked_outside_market_hours_and_holidays(label: str, ist_dt: datetime) -> None:
    localized_ist = IST.localize(ist_dt)
    utc_dt = localized_ist.astimezone(timezone.utc)
    assert is_nse_market_open(localized_ist) is False, label

    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    decision = evaluate_trade_guard(
        _nse_proposal(),
        _nse_snapshot(now_utc=utc_dt),
        db,
        notifier=notifier,
        now_utc=utc_dt,
        idempotency_key=f"NSE-CLOSED-{ist_dt.strftime('%Y%m%d%H%M')}",
    )
    assert decision.approved is False
    assert "SKIPPED_MARKET_CLOSED" in decision.reason

    exec_res = execution_engine.execute_decision(decision, db, notifier=notifier, now_utc=utc_dt)
    assert exec_res["executed"] is False
    assert len(fake_supa.store["positions"]) == 0
    assert len(fake_supa.store["trade_logs"]) == 0
    assert fake_supa.store["bot_state"][0]["cash_balance"] == 10_000.0
    assert notifier.messages == []
    assert any(a["event_type"] == "GUARD_REJECTED" for a in fake_supa.store["audit_logs"])


def test_nse_scheduler_scan_returns_skipped_market_closed_off_hours() -> None:
    off_hours_utc = IST.localize(datetime(2026, 12, 1, 20, 30)).astimezone(timezone.utc)
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    res = run_stock_scan_cycle(db=db, notifier=notifier, now_utc=off_hours_utc)
    assert res == {"skipped": True, "reason": "SKIPPED_MARKET_CLOSED"}
    assert len(fake_supa.store["positions"]) == 0
    assert notifier.messages == []
    assert any(
        a["event_type"] == "GUARD_REJECTED" and a.get("details", {}).get("reason") == "SKIPPED_MARKET_CLOSED"
        for a in fake_supa.store["audit_logs"]
    )


def test_nse_allowed_during_market_hours_with_inr_usd_conversion() -> None:
    open_ist = IST.localize(datetime(2026, 12, 1, 10, 30))
    open_utc = open_ist.astimezone(timezone.utc)
    assert is_nse_market_open(open_ist) is True

    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    decision = evaluate_trade_guard(
        _nse_proposal(),
        _nse_snapshot(now_utc=open_utc),
        db,
        notifier=notifier,
        now_utc=open_utc,
        idempotency_key="NSE-OPEN-1030",
    )
    assert decision.approved is True
    assert decision.quantity * 1000.0 >= config.MIN_NSE_ORDER_VALUE_INR

    exec_res = execution_engine.execute_decision(decision, db, notifier=notifier, now_utc=open_utc)
    assert exec_res["executed"] is True
    # Separate INR wallet deducted cleanly; USDT wallet remains completely untouched at $10,000
    bot_row = fake_supa.store["bot_state"][0]
    assert bot_row["cash_balance_inr"] < 100_000.0
    assert bot_row["cash_balance_usdt"] == 10_000.0
    assert "Expected R:R:" in notifier.messages[-1]
    assert "Est. Round-Trip Cost: ₹" in notifier.messages[-1]


def test_crypto_runs_24_7_including_off_hours_but_rejects_stale_quotes() -> None:
    off_hours_utc = IST.localize(datetime(2026, 12, 25, 20, 30)).astimezone(timezone.utc)
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    fresh = MarketSnapshot(
        symbol="BTC/USDT",
        price=100.0,
        prev_close=99.0,
        timestamp_utc=off_hours_utc - timedelta(seconds=5),
    )
    d_ok = evaluate_trade_guard(
        _valid_proposal(),
        fresh,
        db,
        notifier=notifier,
        now_utc=off_hours_utc,
        idempotency_key="CRY-247",
    )
    assert d_ok.approved is True

    stale = MarketSnapshot(
        symbol="BTC/USDT",
        price=100.0,
        prev_close=99.0,
        timestamp_utc=off_hours_utc - timedelta(seconds=config.MAX_PRICE_STALENESS_SEC + 30),
    )
    d_stale = evaluate_trade_guard(
        _valid_proposal(),
        stale,
        db,
        notifier=notifier,
        now_utc=off_hours_utc,
        idempotency_key="CRY-STALE",
    )
    assert d_stale.approved is False
    assert "Stale market price" in d_stale.reason


# 10. Conviction Score, Risk-Reward & Fee Protection Guards
def test_low_conviction_score_and_weak_judge_rejected() -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)

    low_conv = _valid_proposal(momentum_score=0.16)
    low_conv["weighted_score"] = 0.16
    d_low = evaluate_trade_guard(low_conv, _fresh_snapshot(), db, idempotency_key="CONV-016")
    assert d_low.approved is False
    assert "conviction" in d_low.reason.lower()

    weak_judge = _valid_proposal(momentum_score=0.70)
    weak_judge["reasoning"] = "Judge: Strategy desk is flashing zero confluence on this trade."
    d_weak = evaluate_trade_guard(weak_judge, _fresh_snapshot(), db, idempotency_key="CONV-WEAK")
    assert d_weak.approved is False
    assert "zero-confluence" in d_weak.reason.lower()


def test_fee_to_reward_and_min_rr_and_min_nse_order_rejected() -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)

    # Low R:R (1.5 < 2.0)
    low_rr = _valid_proposal()
    low_rr["stop_loss"] = 90.0
    low_rr["take_profit"] = 115.0  # reward 15 / risk 10 = 1.5
    d_rr = evaluate_trade_guard(low_rr, _fresh_snapshot(), db, idempotency_key="RR-LOW")
    assert d_rr.approved is False
    assert "Risk-Reward" in d_rr.reason

    # R:R >= 2.0 (2.5), but expected profit (0.5%) < 5x round-trip cost (5 * 0.3% = 1.5%)
    fee_trap = _valid_proposal()
    fee_trap["entry_price"] = 100.0
    fee_trap["stop_loss"] = 99.8
    fee_trap["take_profit"] = 100.5
    d_fee = evaluate_trade_guard(fee_trap, _fresh_snapshot(), db, idempotency_key="FEE-TRAP")
    assert d_fee.approved is False
    assert "round-trip cost" in d_fee.reason.lower()

    # Tiny NSE order (< ₹5,000) rejected
    open_utc = IST.localize(datetime(2026, 12, 1, 10, 30)).astimezone(timezone.utc)
    tiny_supa = FakeSupabaseClient(initial_cash=10_000.0, initial_cash_inr=20_000.0)  # ₹20k * 15% = ₹3k < ₹5k
    tiny_db = DatabaseClient(client=tiny_supa)
    d_tiny = evaluate_trade_guard(
        _nse_proposal(entry=100.0, sl=95.0, tp=115.0),
        _nse_snapshot(price=100.0, now_utc=open_utc),
        tiny_db,
        now_utc=open_utc,
        idempotency_key="NSE-TINY",
    )
    assert d_tiny.approved is False
    assert "MIN_NSE_ORDER_VALUE_INR" in d_tiny.reason


# 11. Spot-Only Short Guard
def test_crypto_short_blocked_without_open_long(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)

    short_prop = {
        "symbol": "GALA/USDT",
        "market": "CRYPTO",
        "action": "SELL",
        "entry_price": 100.0,
        "stop_loss": 105.0,
        "take_profit": 85.0,
        "confidence": 0.8,
        "momentum_score": 0.6,
        "reasoning": "Bearish breakdown with strong volume.",
        "risk_level": "LOW",
    }
    snap = _fresh_snapshot(symbol="GALA/USDT", price=100.0)
    d_blocked = evaluate_trade_guard(short_prop, snap, db, idempotency_key="SHORT-BLK")
    assert d_blocked.approved is False
    assert "Spot-only short guard" in d_blocked.reason

    # Allowed when an OPEN long position exists
    fake_supa.store["positions"].append(
        {
            "id": "long-1",
            "symbol": "GALA/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 0.9,
            "quantity": 100.0,
            "stop_loss": 0.85,
            "take_profit": 1.1,
            "momentum_score": 0.5,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    d_exit = evaluate_trade_guard(short_prop, snap, db, idempotency_key="SHORT-EXIT")
    assert d_exit.approved is True

    # Also allowed if ALLOW_CRYPTO_SHORT=YES even with no open long
    fake_supa.store["positions"].clear()
    monkeypatch.setattr(config, "ALLOW_CRYPTO_SHORT", "YES")
    d_short_ok = evaluate_trade_guard(short_prop, snap, db, idempotency_key="SHORT-YES")
    assert d_short_ok.approved is True


# 12. Word-Boundary Telegram Rationale Truncation
def test_telegram_rationale_truncation_never_splits_words() -> None:
    long_text = (
        "The technical desk confirms strong breakout momentum above resistance while macro sentiment "
        "remains supportive across sectors and institutional volume surges heavily throughout the "
        "trading session without significant conviction erosion or adverse tail risk."
    )
    trimmed = truncate_on_word_boundary(long_text, max_len=220)
    assert trimmed.endswith("...")
    assert len(trimmed) <= 223
    without_ellipsis = trimmed[:-3]
    last_word = without_ellipsis.split()[-1]
    assert last_word in long_text.split()
    assert not trimmed.endswith("convi...")


# 13. Slow LLM Debate + Live Ticker Freshness & Drift Guard
def test_slow_debate_passes_with_fresh_live_quote_and_blocks_excess_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pandas as pd

    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    old_candle_ts = datetime.now(timezone.utc) - timedelta(seconds=200)
    dummy_df = pd.DataFrame(
        {
            "open": [99.0, 99.5],
            "high": [101.0, 101.0],
            "low": [98.0, 99.0],
            "close": [99.0, 100.0],
            "volume": [100, 120],
        }
    )
    stale_snap = MarketSnapshot(symbol="BTC/USDT", price=100.0, prev_close=99.0, timestamp_utc=old_candle_ts)

    def _fake_propose(**_kwargs: Any) -> tuple[dict[str, Any], MarketSnapshot, dict[str, Any]]:
        return (
            {
                "symbol": "BTC/USDT",
                "market": "CRYPTO",
                "action": "BUY",
                "entry_price": 100.0,
                "analysis_price": 100.0,
                "stop_loss": 95.0,
                "take_profit": 112.0,
                "confidence": 0.85,
                "momentum_score": 0.75,
                "weighted_score": 0.75,
                "reasoning": "Strong multi-agent consensus.",
                "risk_level": "LOW",
            },
            stale_snap,
            {"agent_votes": {"technical": "BUY"}},
        )

    monkeypatch.setattr(pipeline, "propose_trade", _fake_propose)

    # Case A: Fresh live quote with 0.5% drift <= 1.0% passes despite 200s candle timestamp
    monkeypatch.setattr(
        pipeline,
        "fetch_live_ticker",
        lambda *_a, **_kw: {
            "symbol": "BTC/USDT",
            "market": "CRYPTO",
            "live_price": 100.5,
            "prev_close": 99.5,
            "live_timestamp_utc": datetime.now(timezone.utc) - timedelta(seconds=2),
            "source": "ccxt_live",
        },
    )
    res_ok = pipeline.run_guarded_pipeline(
        "BTC/USDT",
        "crypto",
        df=dummy_df,
        db=db,
        notifier=notifier,
        idempotency_key="DRIFT-PASS",
    )
    assert res_ok["execution"]["executed"] is True

    # Case B: Live quote moved +2.5% (> 1.0% drift) -> PRICE_DRIFT_EXCEEDED without CRITICAL spam
    monkeypatch.setattr(
        pipeline,
        "fetch_live_ticker",
        lambda *_a, **_kw: {
            "symbol": "BTC/USDT",
            "market": "CRYPTO",
            "live_price": 102.5,
            "prev_close": 100.0,
            "live_timestamp_utc": datetime.now(timezone.utc) - timedelta(seconds=2),
            "source": "ccxt_live",
        },
    )
    res_drift = pipeline.run_guarded_pipeline(
        "BTC/USDT",
        "crypto",
        df=dummy_df,
        db=db,
        notifier=notifier,
        idempotency_key="DRIFT-FAIL",
    )
    assert res_drift["execution"]["executed"] is False
    assert "PRICE_DRIFT_EXCEEDED" in res_drift["guard_decision"]["reason"]
    assert fake_supa.store["audit_logs"][-1]["severity"] == "WARNING"


# 14. Single Stale Quote Logs WARNING; 3 Consecutive Failures Fire [CRITICAL]
def test_stale_price_suppresses_single_critical_and_alerts_on_third_consecutive() -> None:
    fake_supa = FakeSupabaseClient()
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    for idx in range(1, 4):
        sym = f"COIN{idx}/USDT"
        stale = MarketSnapshot(
            symbol=sym,
            price=100.0,
            prev_close=99.0,
            timestamp_utc=datetime.now(timezone.utc) - timedelta(seconds=config.MAX_PRICE_STALENESS_SEC + 30),
        )
        d = evaluate_trade_guard(
            _valid_proposal(symbol=sym),
            stale,
            db,
            notifier=notifier,
            idempotency_key=f"STK-{idx}",
        )
        assert d.approved is False
        last_audit = fake_supa.store["audit_logs"][-1]
        if idx < 3:
            assert last_audit["severity"] == "WARNING"
            assert notifier.messages == []
        else:
            assert last_audit["severity"] == "CRITICAL"
            assert len(notifier.messages) == 1
            assert "[CRITICAL]" in notifier.messages[0]


# 15. Duplicate Same-Side Open Position Blocked (No Stacking Same Coin)
def test_duplicate_open_position_on_same_symbol_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_supa = FakeSupabaseClient()
    monkeypatch.setattr(config, "SYMBOL_COOLDOWN_SEC", 0)
    fake_supa.store["positions"].append(
        {
            "id": "open-atom-1",
            "symbol": "ATOM/USDT",
            "market": "CRYPTO",
            "side": "BUY",
            "entry_price": 1.20,
            "quantity": 500.0,
            "stop_loss": 1.15,
            "take_profit": 1.35,
            "momentum_score": 0.45,
            "status": "OPEN",
            "mode": "PAPER",
        }
    )
    db = DatabaseClient(client=fake_supa)

    d = evaluate_trade_guard(
        _valid_proposal(symbol="ATOM/USDT"),
        _fresh_snapshot(symbol="ATOM/USDT"),
        db,
        idempotency_key="DUP-POS-1",
    )
    assert d.approved is False
    assert "Duplicate open position" in d.reason
    assert len(fake_supa.store["positions"]) == 1


# 16. 2% Risk-Per-Trade Cap & Automated SL/TP Exit Monitor
def test_2pct_risk_per_trade_caps_wide_sl_position_size() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=10_000.0)
    db = DatabaseClient(client=fake_supa)

    wide_sl_prop = {
        "symbol": "ETH/USDT",
        "market": "CRYPTO",
        "action": "BUY",
        "entry_price": 100.0,
        "stop_loss": 80.0,   # 20% SL distance
        "take_profit": 140.0,  # R:R = 2.0
        "confidence": 0.85,
        "momentum_score": 0.70,
        "reasoning": "Strong trend breakout with volume confirmation.",
        "risk_level": "LOW",
    }
    snap = _fresh_snapshot(symbol="ETH/USDT", price=100.0)
    d = evaluate_trade_guard(wide_sl_prop, snap, db, idempotency_key="RISK-CAP-2PCT")
    assert d.approved is True
    # 2% of $10,000 = $200 max loss; $200 / ($100 - $80) = 10 units ($1,000 notional < $1,500)
    assert d.quantity == pytest.approx(10.0, abs=1e-4)
    assert (d.quantity * abs(100.0 - 80.0)) <= (10_000.0 * config.MAX_RISK_PER_TRADE + 1e-6)


def test_monitor_open_positions_closes_sl_and_tp_accurately() -> None:
    fake_supa = FakeSupabaseClient(initial_cash=8_000.0, initial_cash_inr=100_000.0)
    fake_supa.store["positions"].extend(
        [
            {
                "id": "pos-tp-1",
                "symbol": "SOL/USDT",
                "market": "CRYPTO",
                "side": "BUY",
                "entry_price": 100.0,
                "quantity": 10.0,
                "stop_loss": 95.0,
                "take_profit": 120.0,
                "momentum_score": 0.65,
                "status": "OPEN",
                "mode": "PAPER",
            },
            {
                "id": "pos-sl-2",
                "symbol": "ATOM/USDT",
                "market": "CRYPTO",
                "side": "BUY",
                "entry_price": 2.0,
                "quantity": 500.0,
                "stop_loss": 1.80,
                "take_profit": 2.50,
                "momentum_score": 0.45,
                "status": "OPEN",
                "mode": "PAPER",
            },
        ]
    )
    db = DatabaseClient(client=fake_supa)
    notifier = _DummyNotifier()

    prices = {"SOL/USDT": 125.0, "ATOM/USDT": 1.75}  # TP hit (+250), SL hit (-125)
    res1 = execution_engine.monitor_open_positions(
        db,
        notifier=notifier,
        price_fetcher=lambda s, _m: prices[s],
    )
    assert res1["checked"] == 2
    assert res1["closed"] == 2
    assert all(p["status"] == "CLOSED" for p in fake_supa.store["positions"])
    # SOL proceeds: 1250 - 1.25 fee = 1248.75; ATOM proceeds: 875 - 0.875 fee = 874.125
    # Starting cash 8000 -> 8000 + 1248.75 + 874.125 = 10122.875
    assert fake_supa.store["bot_state"][0]["cash_balance_usdt"] == pytest.approx(10_122.875, abs=0.05)
    assert len(notifier.messages) == 2

    # Idempotency: re-running monitor must not double-close
    res2 = execution_engine.monitor_open_positions(
        db,
        notifier=notifier,
        price_fetcher=lambda s, _m: prices[s],
    )
    assert res2["closed"] == 0
