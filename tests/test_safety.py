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
from src import config, execution_engine, security_audit
from src.database import DatabaseClient
from src.notifier import TelegramNotifier
from src.trade_guard import MarketSnapshot, evaluate_trade_guard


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
            for row in rows:
                if row.get("id") == rec.get("id"):
                    row.update(rec)
                    return _FakeResp([dict(row)])
            rows.append(rec)
            return _FakeResp([dict(rec)])

        return _FakeResp([])


class FakeSupabaseClient:
    """In-memory stand-in for supabase.Client for deterministic unit tests."""

    def __init__(self, initial_cash: float = 10_000.0) -> None:
        self.store: dict[str, list[dict[str, Any]]] = {
            "bot_state": [
                {
                    "id": 1,
                    "cash_balance": initial_cash,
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
