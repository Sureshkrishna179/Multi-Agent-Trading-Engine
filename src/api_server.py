"""
FastAPI Backend API Server
==========================
Production REST & WebSocket API powering the custom React / HTML5 Dark Terminal.
Decouples the 8-Agent algorithmic trading engine from the user interface.
"""

import asyncio
import hmac
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from src import config, scheduler
from src.agents import risk_executor_agent
from src.connectors import crypto_market, indian_market
from src.connectors.live_ticker import check_volatility, get_recent_alerts
from src.database import get_db
from src.market_data import fetch_live_ticker
from src.pipeline import run_guarded_pipeline
from src.screener import screen_with_context
from src.security_audit import redact_secrets, run_startup_audit
from src.telegram_commands import start_telegram_command_listener, stop_telegram_command_listener
from src.trade_guard import to_ist

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage startup integrity audit, APScheduler, and Telegram listener cleanly."""
    scheduler_started = False
    should_start_bg = (
        config.ENABLE_EMBEDDED_SCHEDULER in ("YES", "TRUE", "1")
        and "PYTEST_CURRENT_TEST" not in os.environ
        and os.getenv("DISABLE_EMBEDDED_SCHEDULER", "NO").upper() not in ("YES", "TRUE", "1")
    )
    if should_start_bg:
        try:
            await asyncio.to_thread(run_startup_audit, db=get_db())
        except Exception as exc:
            logger.warning("Startup security audit warning: %s", redact_secrets(str(exc)))
        try:
            scheduler.start_scheduler()
            scheduler_started = True
        except Exception as exc:
            logger.warning("Failed starting embedded scheduler: %s", redact_secrets(str(exc)))
        try:
            start_telegram_command_listener()
        except Exception as exc:
            logger.warning("Failed starting Telegram command listener: %s", redact_secrets(str(exc)))

    try:
        yield
    finally:
        if scheduler_started:
            try:
                stop_telegram_command_listener()
            except Exception:
                pass
            try:
                scheduler.stop_scheduler()
            except Exception:
                pass


app = FastAPI(
    title="Multi-Agent Trading Engine API",
    description="Asynchronous institutional backend for 8-agent algorithmic trading",
    version="2.0.0",
    lifespan=lifespan,
)

# CORS: never combine wildcard origins with allow_credentials=True (rejected by browsers)
_cors_origins = config.CORS_ALLOWED_ORIGINS or ["*"]
_allow_credentials = "*" not in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _require_scan_auth(
    x_dashboard_pin: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    """Enforce PIN / Bearer auth on mutating endpoints when configured."""
    pin = config.DASHBOARD_PIN.strip()
    token = config.API_AUTH_TOKEN.strip()
    if not pin and not token:
        return

    supplied = (x_dashboard_pin or "").strip()
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()

    pin_ok = bool(pin and supplied and hmac.compare_digest(supplied, pin))
    tok_ok = bool(token and supplied and hmac.compare_digest(supplied, token))
    if not (pin_ok or tok_ok):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: provide valid X-Dashboard-Pin or Authorization Bearer token.",
        )


# ── WebSocket Connection Manager ──────────────────────────────────────────────
class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        dead_connections: list[WebSocket] = []
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                dead_connections.append(connection)
        for dead in dead_connections:
            self.disconnect(dead)


manager = ConnectionManager()


# ── REST API Endpoints ────────────────────────────────────────────────────────


@app.get("/api/health")
def health_check():
    return {
        "status": "ONLINE",
        "engine": "8-Agent Async DAG",
        "mode": config.get_trading_mode(),
        "nse_style": config.NSE_TRADING_STYLE,
        "auth_required": bool(config.DASHBOARD_PIN.strip() or config.API_AUTH_TOKEN.strip()),
        "active_clients": len(manager.active_connections),
    }


def _parse_iso_ist(raw_ts: Any) -> tuple[str, str]:
    if not raw_ts:
        now_ist = to_ist(datetime.now(timezone.utc))
        return now_ist.strftime("%Y-%m-%d"), now_ist.strftime("%H:%M:%S")
    try:
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        ist_dt = to_ist(dt)
        return ist_dt.strftime("%Y-%m-%d"), ist_dt.strftime("%H:%M:%S")
    except Exception:
        return str(raw_ts)[:10], str(raw_ts)[11:19] or "00:00:00"


def _fetch_live_prices_for_positions(positions: list[dict[str, Any]]) -> dict[str, float]:
    """Fetch live spot prices concurrently for OPEN positions; fall back to entry price."""
    prices: dict[str, float] = {}
    if not positions:
        return prices

    def _one(pos: dict[str, Any]) -> tuple[str, float]:
        sym = str(pos.get("symbol", ""))
        mkt = str(pos.get("market", "CRYPTO")).upper()
        entry = float(pos.get("entry_price", 0.0) or 0.0)
        try:
            q = fetch_live_ticker(sym, "indian" if mkt == "NSE" else "crypto", fallback_prev_close=entry)
            return sym, float(q["live_price"])
        except Exception:
            return sym, entry

    with ThreadPoolExecutor(max_workers=min(5, len(positions))) as pool:
        for sym, px in pool.map(_one, positions):
            prices[sym] = px
    return prices


def _calc_position_unrealized(pos: dict[str, Any], cur_price: float) -> tuple[float, float]:
    entry = float(pos.get("entry_price", 0.0) or 0.0)
    qty = float(pos.get("quantity", 0.0) or 0.0)
    side = str(pos.get("side", "BUY")).upper()
    if entry <= 0 or qty <= 0 or cur_price <= 0:
        return 0.0, 0.0
    pnl = (entry - cur_price) * qty if side == "SELL" else (cur_price - entry) * qty
    pnl_pct = ((pnl / (entry * qty)) * 100.0) if (entry * qty) > 0 else 0.0
    return round(pnl, 4), round(pnl_pct, 2)


def _is_today_ist(raw_ts: Any, today_ist: str) -> bool:
    if not raw_ts:
        return True  # Preserves unit test fixtures without timestamps
    dt_str, _ = _parse_iso_ist(raw_ts)
    return dt_str == today_ist


def _trade_realized_pnl_native(trade: dict[str, Any]) -> float:
    """Return a trade row's realized P&L in native market currency (INR or USDT)."""
    if trade.get("pnl_native") is not None:
        return float(trade.get("pnl_native") or 0.0)
    idem = str(trade.get("idempotency_key", ""))
    reason = str(trade.get("agent_reasoning", ""))
    is_exit = bool(
        trade.get("is_exit") is True
        or idem.startswith("EXIT-")
        or reason.startswith(("[SL_HIT]", "[TP_HIT]", "[INTRADAY_SQUAREOFF]"))
    )
    if is_exit:
        return float(trade.get("pnl") or 0.0)
    return -float(trade.get("fee") or 0.0)


def _build_supabase_portfolio(clean_market: str) -> dict[str, Any] | None:
    db = get_db()
    if not db.is_configured():
        return None
    state = db.get_bot_state()
    if not state.get("db_healthy", False):
        return None

    target_mkt = "NSE" if clean_market == "indian" else "CRYPTO"
    currency = "₹" if clean_market == "indian" else "$"
    available_cash = float(
        state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR)
        if target_mkt == "NSE"
        else state.get("cash_balance_usdt", state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT))
    )

    open_positions = db.get_open_positions(market=target_mkt)
    live_prices = _fetch_live_prices_for_positions(open_positions)

    enriched_positions: list[dict[str, Any]] = []
    unrealized_total = 0.0
    deployed_capital = 0.0
    for pos in open_positions:
        sym = str(pos.get("symbol", ""))
        entry_px = float(pos.get("entry_price", 0.0) or 0.0)
        qty = float(pos.get("quantity", 0.0) or 0.0)
        deployed_capital += entry_px * qty
        cur_px = live_prices.get(sym, entry_px)
        u_pnl, u_pct = _calc_position_unrealized(pos, cur_px)
        unrealized_total += u_pnl
        enriched_positions.append({**pos, "current_price": cur_px, "unrealized_pnl": u_pnl, "unrealized_pct": u_pct})

    recent_trades = db.get_recent_trade_logs(limit=200, market=target_mkt)
    mkt_trades = [
        t
        for t in recent_trades
        if str(t.get("market", "")).upper() == target_mkt
        and str(t.get("action", "")).upper() in ("BUY", "SELL")
    ]
    today_ist = to_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    today_trades = [t for t in mkt_trades if _is_today_ist(t.get("created_at"), today_ist)]
    today_realized_native = sum(_trade_realized_pnl_native(t) for t in today_trades)
    total_equity = available_cash + deployed_capital + unrealized_total

    return {
        "market": clean_market,
        "currency": currency,
        "available_capital": round(available_cash, 2),
        "deployed_capital": round(deployed_capital, 2),
        "total_equity": round(total_equity, 2),
        "daily_pnl": round(unrealized_total + today_realized_native, 2),
        "unrealized_pnl": round(unrealized_total, 2),
        "max_daily_loss_pct": round(config.MAX_DAILY_LOSS_PCT * 100.0, 1),
        "open_positions": len(enriched_positions),
        "total_trades": len(mkt_trades),
        "positions": enriched_positions,
        "source": "supabase",
    }


@app.get("/api/portfolio")
def get_portfolio(market: str = Query("indian")):
    """Returns live Supabase INR/USDT wallet capital, live unrealized PnL, and open positions."""
    clean_market = market.lower() if market in ("indian", "crypto") else "indian"
    supa_portfolio = _build_supabase_portfolio(clean_market)
    if supa_portfolio is not None:
        return supa_portfolio

    status = risk_executor_agent.get_portfolio_status(clean_market)
    currency = "₹" if clean_market == "indian" else "$"
    return {
        "market": clean_market,
        "currency": currency,
        "available_capital": status["available_capital"],
        "daily_pnl": status["daily_pnl"],
        "open_positions": status["open_positions"],
        "total_trades": status["total_trades"],
        "positions": status.get("positions", []),
        "source": "local_legacy",
    }


@app.get("/api/trades")
def get_trades(market: str | None = Query(None)):
    """Returns live Supabase positions, executed trades, and TradeGuard vetoes with IST timestamps."""
    clean_market = market.lower() if market in ("indian", "crypto") else None
    db = get_db()
    if db.is_configured():
        state = db.get_bot_state()
        if state.get("db_healthy", False):
            target_mkt = "NSE" if clean_market == "indian" else ("CRYPTO" if clean_market == "crypto" else None)
            open_positions = db.get_open_positions(market=target_mkt)
            live_prices = _fetch_live_prices_for_positions(open_positions)

            trade_logs = db.get_recent_trade_logs(limit=80, market=target_mkt)
            recent_positions = db.get_recent_positions(limit=100, market=target_mkt)
            pos_by_id = {str(p.get("id")): p for p in recent_positions if p.get("id")}
            pos_by_sym: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for p in recent_positions:
                pos_by_sym.setdefault(
                    (str(p.get("symbol", "")).upper(), str(p.get("market", "CRYPTO")).upper()),
                    [],
                ).append(p)

            matched_entry_ids: set[str] = set()
            unmatched_entries: list[dict[str, Any]] = []
            for t in trade_logs:
                action = str(t.get("action", "HOLD")).upper()
                idem = str(t.get("idempotency_key", ""))
                reason = str(t.get("agent_reasoning", ""))
                is_exit = bool(
                    t.get("is_exit") is True
                    or idem.startswith("EXIT-")
                    or reason.startswith(("[SL_HIT]", "[TP_HIT]", "[INTRADAY_SQUAREOFF]", "[MOMENTUM_SWITCH]"))
                )
                if action in ("BUY", "SELL") and not is_exit:
                    unmatched_entries.append(t)

            rows: list[dict[str, Any]] = []
            for pos in open_positions:
                sym = str(pos.get("symbol", ""))
                mkt = str(pos.get("market", "CRYPTO")).upper()
                entry = float(pos.get("entry_price", 0.0) or 0.0)
                sl = float(pos.get("stop_loss", 0.0) or 0.0)
                tp = float(pos.get("take_profit", 0.0) or 0.0)
                qty = float(pos.get("quantity", 0.0) or 0.0)
                side = str(pos.get("side", "BUY")).upper()

                # Link active OPEN position to its corresponding entry trade_log to prevent duplicate rows
                matched_log: dict[str, Any] | None = None
                for t in unmatched_entries:
                    tid = str(t.get("id", ""))
                    if tid and tid in matched_entry_ids:
                        continue
                    if (
                        str(t.get("symbol", "")).upper() == sym.upper()
                        and str(t.get("market", "")).upper() == mkt
                        and str(t.get("action", "")).upper() == side
                        and abs(float(t.get("quantity", 0.0) or 0.0) - qty) <= max(1e-6, qty * 0.01)
                    ):
                        matched_log = t
                        if tid:
                            matched_entry_ids.add(tid)
                        break

                cur_px = live_prices.get(sym, entry)
                u_pnl, u_pct = _calc_position_unrealized(pos, cur_px)
                risk = abs(entry - sl)
                rr_num = (abs(tp - entry) / risk) if risk > 0 else 0.0
                date_str, time_str = _parse_iso_ist(pos.get("opened_at"))
                score = float(pos.get("momentum_score", 0.0) or 0.0)
                judge_note = (
                    str(matched_log.get("agent_reasoning", ""))
                    if matched_log and matched_log.get("agent_reasoning")
                    else f"Open {pos.get('mode', 'PAPER')} position @ {entry}"
                )

                rows.append(
                    {
                        "id": f"POS-{pos.get('id', sym)}",
                        "date": date_str,
                        "time": time_str,
                        "symbol": sym,
                        "market": mkt,
                        "side": "SHORT" if side == "SELL" else "LONG",
                        "position_size": round(qty, 6) if mkt == "CRYPTO" else int(qty),
                        "entry": entry,
                        "exit": cur_px,
                        "sl": sl,
                        "tp": tp,
                        "rr": f"1:{rr_num:.1f}" if rr_num > 0 else "N/A",
                        "consensus_score": score if side == "BUY" else -abs(score),
                        "consensus_action": side,
                        "pnl": round(u_pnl, 2),
                        "pnl_pct": round(u_pct, 2),
                        "status": "ACTIVE",
                        "status_type": "OPEN",
                        "risk_check": f"LIVE PAPER ({pos.get('mode', 'PAPER')})",
                        "active": True,
                        "debate": {
                            "bull": f"Active {side} thesis triggered on {sym} @ {entry} (SL {sl} / TP {tp}).",
                            "bear": f"Downside risk capped at SL {sl}; live unrealized PnL {u_pct:+.2f}%.",
                            "judge": judge_note,
                        },
                    }
                )

            for t in trade_logs:
                tid = str(t.get("id", ""))
                if tid and tid in matched_entry_ids:
                    continue
                mkt = str(t.get("market", "CRYPTO")).upper()
                if target_mkt and mkt != target_mkt:
                    continue
                action = str(t.get("action", "HOLD")).upper()
                if action not in ("BUY", "SELL"):
                    continue
                price = float(t.get("price", 0.0) or 0.0)
                qty = float(t.get("quantity", 0.0) or 0.0)
                fee = float(t.get("fee", 0.0) or 0.0)
                pnl_val = _trade_realized_pnl_native(t)
                idem = str(t.get("idempotency_key", ""))
                reason = str(t.get("agent_reasoning", ""))
                is_exit = bool(
                    t.get("is_exit") is True
                    or idem.startswith("EXIT-")
                    or reason.startswith(("[SL_HIT]", "[TP_HIT]", "[INTRADAY_SQUAREOFF]", "[MOMENTUM_SWITCH]"))
                )

                # Recover entry, SL, TP, and R:R from the associated position row
                matched_pos: dict[str, Any] | None = None
                if idem.startswith("EXIT-"):
                    core = idem[5:]
                    last_dash = core.rfind("-")
                    pos_lookup_id = core[:last_dash] if last_dash > 0 else core
                    matched_pos = pos_by_id.get(pos_lookup_id)
                if matched_pos is None:
                    for cand in pos_by_sym.get((str(t.get("symbol", "")).upper(), mkt), []):
                        c_qty = float(cand.get("quantity", 0.0) or 0.0)
                        if abs(c_qty - qty) <= max(1e-6, qty * 0.01):
                            matched_pos = cand
                            break

                sl = float(matched_pos.get("stop_loss", 0.0) or 0.0) if matched_pos else 0.0
                tp = float(matched_pos.get("take_profit", 0.0) or 0.0) if matched_pos else 0.0
                entry_px = (
                    float(matched_pos.get("entry_price", 0.0) or price)
                    if (is_exit and matched_pos)
                    else price
                )
                exit_px = price if is_exit else 0.0
                orig_side = (
                    str(matched_pos.get("side", action)).upper()
                    if (is_exit and matched_pos)
                    else action
                )
                risk = abs(entry_px - sl) if sl > 0 else 0.0
                rr_num = (abs(tp - entry_px) / risk) if (risk > 0 and tp > 0) else 0.0
                rr_str = f"1:{rr_num:.1f}" if rr_num > 0 else "N/A"

                notional = entry_px * qty
                pnl_pct = round((pnl_val / notional) * 100.0, 2) if notional > 0 else 0.0
                date_str, time_str = _parse_iso_ist(t.get("created_at"))
                rows.append(
                    {
                        "id": f"TRD-{t.get('id', date_str)}",
                        "date": date_str,
                        "time": time_str,
                        "symbol": str(t.get("symbol", "")),
                        "market": mkt,
                        "side": "SHORT" if orig_side == "SELL" else "LONG",
                        "position_size": round(qty, 6) if mkt == "CRYPTO" else int(qty),
                        "entry": entry_px,
                        "exit": exit_px,
                        "sl": sl,
                        "tp": tp,
                        "rr": rr_str,
                        "consensus_score": 0.5 if orig_side == "BUY" else -0.5,
                        "consensus_action": orig_side,
                        "pnl": round(pnl_val, 2),
                        "pnl_pct": pnl_pct,
                        "status": "EXECUTED",
                        "status_type": "WIN" if pnl_val >= 0 else "LOSS",
                        "risk_check": f"Fee: {fee:.4f} | Risk: {t.get('risk_level', 'LOW')}",
                        "active": False,
                        "debate": {
                            "bull": (
                                f"Consensus favored {orig_side} on {t.get('symbol')} @ {entry_px}."
                                if orig_side == "BUY"
                                else "Counter-trend buyers absorbed near entry levels."
                            ),
                            "bear": (
                                f"Consensus favored {orig_side} on {t.get('symbol')} @ {entry_px}."
                                if orig_side == "SELL"
                                else f"Risk-capped entry with SL {sl or 'N/A'} and fee overhead {fee:.4f}."
                            ),
                            "judge": str(t.get("agent_reasoning", "")),
                        },
                    }
                )

            audit_logs = db.get_recent_audit_logs(limit=100)
            for a in audit_logs:
                if a.get("event_type") != "GUARD_REJECTED":
                    continue
                sym = str(a.get("symbol") or "ENGINE")
                details = a.get("details") or {}
                mkt = str(
                    details.get("market")
                    or ("NSE" if sym.endswith(".NS") else ("CRYPTO" if "/" in sym else ""))
                ).upper()
                if target_mkt and mkt and mkt != target_mkt:
                    continue
                if target_mkt and not mkt:
                    continue
                reason = str(details.get("reason", "Rejected by TradeGuard"))
                date_str, time_str = _parse_iso_ist(a.get("created_at"))
                rows.append(
                    {
                        "id": f"AUD-{a.get('id', time_str)}",
                        "date": date_str,
                        "time": time_str,
                        "symbol": sym,
                        "market": mkt,
                        "side": "HOLD",
                        "position_size": 0,
                        "entry": 0.0,
                        "exit": 0.0,
                        "sl": 0.0,
                        "tp": 0.0,
                        "rr": "N/A",
                        "consensus_score": 0.0,
                        "consensus_action": "VETO",
                        "pnl": 0.0,
                        "pnl_pct": 0.0,
                        "status": "VETOED",
                        "status_type": "VETO",
                        "risk_check": reason,
                        "active": False,
                        "debate": {
                            "bull": f"Setup candidate reviewed for {sym}.",
                            "bear": f"Blocked deterministically: {reason}",
                            "judge": f"GUARD_REJECTED ({sym}): {reason}",
                        },
                    }
                )

            return {"trades": rows, "source": "supabase"}

    return {"trades": risk_executor_agent.get_trade_history(clean_market), "source": "local_legacy"}


@app.get("/api/watchlists")
def get_watchlists():
    """Returns the default Indian and Crypto watchlists."""
    return {"indian": config.INDIAN_WATCHLIST, "crypto": config.CRYPTO_WATCHLIST}


@app.get("/api/screen")
async def get_screened_universe(market: str = Query("indian"), top_n: int = Query(5)):
    """Fast Macro News Pulse + 3-step funnel screener across 50 tickers (0 Gemini calls)."""
    clean_market = (
        market.lower() if market.lower() in ("indian", "crypto") else "indian"
    )
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, screen_with_context, clean_market, top_n)
    return result


@app.get("/api/alerts")
def get_alerts():
    """Returns recent volatility and risk alerts."""
    return {"alerts": get_recent_alerts(max_age_hours=6)}


@app.get("/api/ohlcv")
def get_ohlcv(symbol: str, market: str = "indian"):
    """Returns OHLCV candlestick data formatted for Lightweight Charts."""
    try:
        clean_symbol = symbol.strip().upper()
        clean_market = market.lower()
        intraday_nse = clean_market == "indian" and config.is_nse_intraday_enabled()
        if clean_market == "indian":
            if intraday_nse:
                df = indian_market.fetch_ohlcv(
                    clean_symbol,
                    period_days=14,
                    interval=config.NSE_INTRADAY_INTERVAL,
                )
            else:
                df = indian_market.fetch_ohlcv(clean_symbol, period_days=90)
        else:
            df = crypto_market.fetch_ohlcv(clean_symbol, timeframe="1d", limit=60)

        dedup: dict[str | int, dict[str, Any]] = {}
        for index, row in zip(df.index, df.to_dict("records"), strict=True):
            if intraday_nse and hasattr(index, "timestamp"):
                bar_key: str | int = int(index.timestamp())
            else:
                fmt_fn = getattr(index, "strftime", None)
                bar_key = fmt_fn("%Y-%m-%d") if callable(fmt_fn) else str(index)[:10]
            raw_vol = row.get("volume", 0)
            vol_val = float(raw_vol) if raw_vol is not None else 0.0
            dedup[bar_key] = {
                "time": bar_key,
                "open": config.round_price(float(row["open"])),
                "high": config.round_price(float(row["high"])),
                "low": config.round_price(float(row["low"])),
                "close": config.round_price(float(row["close"])),
                "volume": round(vol_val, 2),
            }
        candles = [dedup[k] for k in sorted(dedup.keys())]
        return {"symbol": clean_symbol, "market": clean_market, "candles": candles}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


class ScanRequest(BaseModel):
    symbol: str
    market_type: str = "indian"  # "indian" or "crypto"


@app.post("/api/scan", dependencies=[Depends(_require_scan_auth)])
async def scan_symbol(req: ScanRequest):
    """
    Executes the full 8-agent pipeline for a single asset.
    Broadcasts real-time events over WebSocket to all connected terminals.
    """
    symbol = req.symbol.strip().upper()
    market = req.market_type.lower()

    if market not in ("indian", "crypto"):
        raise HTTPException(
            status_code=400, detail="market_type must be 'indian' or 'crypto'"
        )

    # Broadcast scan initiation event
    await manager.broadcast(
        {"type": "SCAN_STARTED", "symbol": symbol, "market": market}
    )

    try:
        # Serialize & run all blocking market/DB/guard calls in threadpool worker
        def _run_locked_scan() -> dict[str, Any]:
            with scheduler._SCAN_LOCK:
                res = run_guarded_pipeline(symbol, market)
                consensus = res.get("consensus", {})
                tech = res.get("agent_1_technical", {})
                price = tech.get("latest_price", 0) or res.get("proposal", {}).get("entry_price", 0)
                vol_alert = check_volatility(symbol, price, market)
                risk_exec = res.get("agent_4_risk_execution", {})
                live_portfolio = _build_supabase_portfolio(market) or risk_exec.get("portfolio_status", {})
                return {
                    "res": res,
                    "consensus": consensus,
                    "tech": tech,
                    "price": price,
                    "vol_alert": vol_alert,
                    "risk_exec": risk_exec,
                    "live_portfolio": live_portfolio,
                }

        loop = asyncio.get_running_loop()
        bundle = await loop.run_in_executor(None, _run_locked_scan)
        res = bundle["res"]
        consensus = bundle["consensus"]
        tech = bundle["tech"]
        price = bundle["price"]
        vol_alert = bundle["vol_alert"]
        risk_exec = bundle["risk_exec"]
        trade_record = risk_exec.get("execution", {}).get("trade_record")
        live_portfolio = bundle["live_portfolio"]

        output = {
            "symbol": symbol,
            "market": market,
            "price": price,
            "pipeline_time_seconds": res.get("pipeline_time_seconds", 0),
            "consensus": {
                "score": consensus.get("consensus_score", 0.0),
                "action": consensus.get("consensus_action", "HOLD"),
                "strength": consensus.get("strength", "WEAK"),
                "confidence": consensus.get("confidence", 0.0),
                "agent_votes": consensus.get("agent_votes", {}),
            },
            "technical": tech,
            "sentiment": res.get("agent_2_sentiment", {}),
            "strategy": res.get("agent_3_strategy", {}),
            "fundamental": res.get("agent_5_fundamental", {}),
            "optimizer": res.get("agent_8_optimizer", {}),
            "ml": res.get("agent_7_ml", {}),
            "ml_health": res.get("ml_health", {}),
            "debate": res.get("agent_6_debate", {}),
            "risk": risk_exec.get("risk_validation", {}),
            "trade_record": trade_record,
            "portfolio": live_portfolio,
            "volatility_alert": vol_alert,
        }

        # Broadcast completion to all connected terminals
        await manager.broadcast({"type": "SCAN_COMPLETED", "data": output})

        return output

    except Exception as e:
        error_msg = str(e)
        await manager.broadcast(
            {"type": "SCAN_FAILED", "symbol": symbol, "error": error_msg}
        )
        raise HTTPException(status_code=500, detail=error_msg) from e


# ── WebSocket Real-Time Channel ───────────────────────────────────────────────


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        await websocket.send_json(
            {
                "type": "CONNECTED",
                "message": "Connected to Multi-Agent Trading Engine WebSocket",
                "mode": config.EXECUTION_MODE,
            }
        )
        while True:
            # Keep connection alive & handle incoming client messages
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)


# ── Static Web Dashboard Hosting ──────────────────────────────────────────────
frontend_dist = root_dir / "frontend" / "dist"
assets_dir = frontend_dist / "assets"

if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.get("/")
def serve_frontend():
    index_file = frontend_dist / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "API Server Running. Interactive Docs at /docs"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
