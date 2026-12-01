"""
Strictly Read-Only Telegram Command Bot (/status, /top, /audit, /report)
========================================================================
Runs one resilient polling daemon verifying TELEGRAM_CHAT_ID on every update
and silently dropping unauthorized senders. NEVER imports execution engines,
broker APIs, or pause/resume state mutators.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import requests

from src import config
from src.analytics.guardrail_roi import get_guardrail_roi_summary
from src.analytics.weekly_report import compute_quant_scorecard, format_scorecard_caption
from src.database import DatabaseClient, get_db
from src.notifier import TelegramNotifier, get_notifier
from src.security_audit import get_last_audit_report, redact_secrets

logger = logging.getLogger(__name__)

_POLL_LOCK = threading.Lock()
_POLL_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()


def handle_telegram_update(
    update: dict[str, Any],
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> str | None:
    """
    Process a single Telegram update strictly read-only.
    Silently drops any sender whose chat_id does not match TELEGRAM_CHAT_ID.
    """
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    sender_chat_id = str(chat.get("id", "")).strip()
    authorized_chat_id = str(config.TELEGRAM_CHAT_ID).strip()

    if not authorized_chat_id or sender_chat_id != authorized_chat_id:
        return None

    text = str(message.get("text", "")).strip()
    if not text.startswith("/"):
        return None

    command = text.split()[0].split("@")[0].lower()
    active_db = db or get_db()
    active_notifier = notifier or get_notifier()

    if command == "/status":
        reply = _build_status_reply(active_db)
    elif command == "/top":
        reply = _build_top_reply(active_db)
    elif command == "/audit":
        reply = _build_audit_reply(active_db)
    elif command == "/report":
        scorecard = compute_quant_scorecard(active_db)
        reply = format_scorecard_caption(scorecard)
    else:
        return None

    active_notifier.send_raw(reply)
    return reply


def _build_status_reply(db: DatabaseClient) -> str:
    state = db.get_bot_state()
    audit = get_last_audit_report()
    positions = db.get_open_positions() if state.get("db_healthy", False) else []
    mode = config.get_trading_mode()
    paused = bool(state.get("is_paused", False))
    inr_bal = float(state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR))
    usdt_bal = float(state.get("cash_balance_usdt", config.DEFAULT_PAPER_CASH_USDT))
    daily_pnl = float(state.get("daily_pnl", 0.0))
    return (
        f"[STATUS] Mode: {mode} | Engine: {'PAUSED' if paused else 'RUNNING'}\n"
        f"Security Audit: {audit.get('status', 'UNKNOWN')}\n"
        f"Wallets: INR ₹{inr_bal:,.2f} | USDT ${usdt_bal:,.2f}\n"
        f"Open Positions: {len(positions)} | Daily PnL: ${daily_pnl:+,.2f}"
    )


def _build_top_reply(db: DatabaseClient) -> str:
    roi = get_guardrail_roi_summary(db)
    trades = db.get_recent_trade_logs(limit=10)
    top_syms = []
    seen: set[str] = set()
    for t in trades:
        sym = str(t.get("symbol", ""))
        if sym and sym not in seen:
            seen.add(sym)
            top_syms.append(f"{sym} ({t.get('action')})")
        if len(top_syms) >= 5:
            break

    near_misses = roi.get("top_near_misses") or []
    nm_lines = [
        f"{m.get('symbol')} ({float(m.get('conviction_score', 0.0)):.2f})"
        for m in near_misses[:2]
    ]
    return (
        "[TOP SCAN & NEAR-MISS RADAR]\n"
        f"Latest Top Signals: {', '.join(top_syms) or 'None yet'}\n"
        f"Top Near-Misses: {', '.join(nm_lines) or 'None logged'}"
    )


def _build_audit_reply(db: DatabaseClient) -> str:
    audits = db.get_recent_audit_logs(limit=10)
    rejections = [a for a in audits if a.get("event_type") == "GUARD_REJECTED"][:5]
    roi = get_guardrail_roi_summary(db)
    lines = ["[RECENT GUARD AUDIT]"]
    for a in rejections:
        reason = str((a.get("details") or {}).get("reason", ""))[:90]
        lines.append(f"- {a.get('symbol') or 'ENGINE'}: {reason}")
    if not rejections:
        lines.append("- No recent rejections.")
    lines.append(
        f"Guardrail ROI: ₹{roi['avoided_inr']:+,.2f} / ${roi['avoided_usdt']:+,.2f} avoided"
    )
    return "\n".join(lines)


def _drop_pending_updates(token: str) -> int:
    """Drain stale backlog updates at startup (drop_pending_updates equivalent)."""
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"offset": -1, "limit": 1, "timeout": 1},
            timeout=6.0,
        )
        if resp.status_code == 200:
            results = resp.json().get("result") or []
            if results:
                return int(results[-1]["update_id"]) + 1
    except Exception:
        pass
    return 0


def _polling_loop(stop_event: threading.Event) -> None:
    token = config.TELEGRAM_BOT_TOKEN
    if not token or not config.TELEGRAM_CHAT_ID:
        logger.info("Telegram polling skipped: token or chat_id not configured.")
        return

    offset = _drop_pending_updates(token)
    backoff = 2.0
    while not stop_event.is_set():
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"offset": offset, "timeout": 15, "allowed_updates": '["message"]'},
                timeout=22.0,
            )
            if resp.status_code == 200:
                backoff = 2.0
                for upd in resp.json().get("result") or []:
                    offset = max(offset, int(upd["update_id"]) + 1)
                    handle_telegram_update(upd)
            else:
                logger.warning("Telegram getUpdates HTTP %s", resp.status_code)
                stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 60.0)
        except Exception as exc:
            logger.warning("Telegram polling error: %s", redact_secrets(str(exc)))
            stop_event.wait(backoff)
            backoff = min(backoff * 2.0, 60.0)


def start_telegram_command_listener() -> threading.Thread | None:
    """Start the single read-only Telegram command polling daemon once."""
    global _POLL_THREAD
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return None
    with _POLL_LOCK:
        if _POLL_THREAD is not None and _POLL_THREAD.is_alive():
            return _POLL_THREAD
        _STOP_EVENT.clear()
        thread = threading.Thread(
            target=_polling_loop,
            args=(_STOP_EVENT,),
            name="telegram-readonly-commands",
            daemon=True,
        )
        thread.start()
        _POLL_THREAD = thread
        return thread


def stop_telegram_command_listener() -> None:
    """Stop the background Telegram polling daemon."""
    global _POLL_THREAD
    _STOP_EVENT.set()
    with _POLL_LOCK:
        _POLL_THREAD = None
