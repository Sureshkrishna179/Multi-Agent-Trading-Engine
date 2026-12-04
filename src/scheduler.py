"""
Dual Market Scheduler (APScheduler — Asia/Kolkata)
===================================================
- Indian Equities (NSE): Mon-Fri at 09:30, 11:30, 13:30, and 15:00 IST
- Crypto (Binance/CCXT): 24/7 on configurable interval (default 30 min)
- Daily Telegram Summary: 15:45 IST

Concurrency & Fail-Closed Guarantees:
  - max_instances=1, coalesce=True, and a shared threading.Lock prevent overlap.
  - Always re-reads bot_state.is_paused before scanning.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src import config
from src.analytics.guardrail_roi import (
    evaluate_pending_signal_outcomes,
    get_guardrail_roi_summary,
)
from src.analytics.regime_brief import generate_and_send_regime_brief
from src.analytics.weekly_report import (
    generate_and_send_weekly_report,
    record_daily_equity_snapshot,
)
from src.database import DatabaseClient, get_db
from src.execution_engine import monitor_open_positions
from src.notifier import TelegramNotifier, get_notifier
from src.pipeline import run_guarded_pipeline
from src.screener import screen_universe
from src.security_audit import get_last_audit_report, redact_secrets
from src.trade_guard import is_nse_market_open, to_ist

logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

_SCAN_LOCK = threading.Lock()
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER: BackgroundScheduler | None = None


def _ensure_daily_pnl_reset(db: DatabaseClient, now_utc: datetime | None = None) -> None:
    """Reset bot_state.daily_pnl once per IST calendar day when crossing midnight."""
    try:
        state = db.get_bot_state()
        if not state.get("db_healthy", True) or state.get("is_paused", False):
            return
        last_reset = state.get("last_pnl_reset_date")
        if not last_reset:
            return
        today_ist = to_ist(now_utc).strftime("%Y-%m-%d")
        if str(last_reset) < today_ist:
            db.reset_daily_pnl(today_ist)
            logger.info("Auto-reset daily_pnl for new IST date %s (previous: %s)", today_ist, last_reset)
    except Exception as exc:
        logger.warning("Daily PnL rollover check failed: %s", redact_secrets(str(exc)))


def run_daily_pnl_reset_job(
    db: DatabaseClient | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Midnight IST (00:01) cron job resetting daily_pnl to 0.0 for the new trading day."""
    active_db = db or get_db()
    today_ist = to_ist(now_utc).strftime("%Y-%m-%d")
    res = active_db.reset_daily_pnl(today_ist)
    logger.info("Reset daily_pnl to 0.0 for IST date %s", today_ist)
    return res


def run_intraday_squareoff_job(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Square off open NSE positions at 15:08 IST when NSE_TRADING_STYLE=INTRADAY."""
    from src.execution_engine import square_off_intraday_nse_positions

    if not config.is_nse_intraday_enabled():
        return {"skipped": True, "reason": "NSE_TRADING_STYLE is not INTRADAY"}
    return square_off_intraday_nse_positions(
        db=db or get_db(),
        notifier=notifier or get_notifier(),
        now_utc=now_utc,
    )


def _run_market_cycle(
    market_key: str,
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Execute one non-overlapping market scan & guarded execution cycle."""
    active_db = db or get_db()
    active_notifier = notifier or get_notifier()

    if not _SCAN_LOCK.acquire(blocking=False):
        return {"skipped": True, "reason": "Previous scan cycle still running."}

    try:
        _ensure_daily_pnl_reset(active_db, now_utc=now_utc)
        bot_state = active_db.get_bot_state()
        if not bot_state.get("db_healthy", True) or bot_state.get("is_paused", False):
            reason = bot_state.get("pause_reason") or "Bot is paused."
            return {"skipped": True, "reason": reason}

        if market_key == "NSE" and not is_nse_market_open(now_utc):
            ist_str = to_ist(now_utc).strftime("%Y-%m-%d %H:%M IST")
            active_db.insert_audit_log(
                event_type="GUARD_REJECTED",
                severity="INFO",
                symbol=None,
                details={
                    "market": "NSE",
                    "reason": "SKIPPED_MARKET_CLOSED",
                    "checked_at_ist": ist_str,
                },
            )
            return {"skipped": True, "reason": "SKIPPED_MARKET_CLOSED"}

        if market_key == "NSE" and config.is_nse_intraday_enabled():
            if to_ist(now_utc).strftime("%H:%M") >= "15:00":
                return {"skipped": True, "reason": "SKIPPED_INTRADAY_ENTRY_CUTOFF"}

        # Settle any Stop-Loss / Take-Profit exits before scanning for new entries
        monitor_open_positions(active_db, notifier=active_notifier, now_utc=now_utc)

        screen_market = "indian" if market_key == "NSE" else "crypto"
        run_field = "last_stock_run" if market_key == "NSE" else "last_crypto_run"

        picks = screen_universe(screen_market, top_n=config.SCREENER_TOP_N)
        executed = 0
        evaluated = 0

        for pick in picks:
            latest_state = active_db.get_bot_state()
            if latest_state.get("is_paused", False) or not latest_state.get("db_healthy", True):
                break

            symbol = str(pick["symbol"])
            evaluated += 1
            res = run_guarded_pipeline(
                symbol=symbol,
                market_type=screen_market,
                df=pick.get("df"),
                current_price=pick.get("latest_price"),
                db=active_db,
                notifier=active_notifier,
            )
            if res.get("execution", {}).get("executed"):
                executed += 1

        try:
            active_db.update_bot_state({run_field: datetime.now(timezone.utc).isoformat()})
        except Exception as exc:
            logger.warning("Failed updating %s timestamp: %s", run_field, redact_secrets(str(exc)))

        return {
            "skipped": False,
            "market": market_key,
            "evaluated": evaluated,
            "executed": executed,
        }
    except Exception as exc:
        clean_err = redact_secrets(str(exc))
        err_count = active_db.increment_consecutive_errors(clean_err)
        active_db.insert_audit_log(
            event_type="API_ERROR",
            severity="CRITICAL",
            symbol=None,
            details={"market": market_key, "error": clean_err, "consecutive_errors": err_count},
        )
        active_notifier.notify_critical_alert(f"{market_key} Scheduler Error", None, clean_err)
        return {"skipped": False, "market": market_key, "error": clean_err}
    finally:
        _SCAN_LOCK.release()


def run_stock_scan_cycle(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run one Indian NSE watchlist scan cycle."""
    return _run_market_cycle("NSE", db=db, notifier=notifier, now_utc=now_utc)


def run_crypto_scan_cycle(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run one 24/7 Crypto watchlist scan cycle."""
    return _run_market_cycle("CRYPTO", db=db, notifier=notifier, now_utc=now_utc)


def run_daily_summary_job(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> bool:
    """Send the daily 15:45 IST summary report with separated wallets, Near-Miss & ROI."""
    active_db = db or get_db()
    active_notifier = notifier or get_notifier()
    state = active_db.get_bot_state()
    open_positions = active_db.get_open_positions() if state.get("db_healthy", False) else []
    rejected_count = active_db.count_rejections_today() if state.get("db_healthy", False) else 0
    roi_summary = get_guardrail_roi_summary(active_db) if state.get("db_healthy", False) else {}
    audit_status = str(get_last_audit_report().get("status", "UNKNOWN"))

    return active_notifier.send_daily_summary(
        open_positions=open_positions,
        daily_pnl=float(state.get("daily_pnl", 0.0)),
        rejected_count=rejected_count,
        audit_status=audit_status,
        cash_balance_inr=float(state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR)),
        cash_balance_usdt=float(state.get("cash_balance_usdt", config.DEFAULT_PAPER_CASH_USDT)),
        near_misses=roi_summary.get("top_near_misses") if roi_summary else [],
        guardrail_roi=roi_summary or None,
    )


def run_morning_regime_job(notifier: TelegramNotifier | None = None) -> dict[str, Any]:
    """Run the Mon-Fri 09:00 IST Market Regime Brief."""
    return generate_and_send_regime_brief(notifier=notifier or get_notifier())


def run_guardrail_roi_job(db: DatabaseClient | None = None) -> dict[str, Any]:
    """Evaluate >=24h unchecked signal outcomes and store daily equity snapshot (16:00 IST)."""
    active_db = db or get_db()
    roi_res = evaluate_pending_signal_outcomes(active_db)
    record_daily_equity_snapshot(active_db)
    return roi_res


def run_weekly_report_job(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> dict[str, Any]:
    """Generate and send Sunday 18:00 IST Weekly Quant Scorecard & Equity Chart."""
    return generate_and_send_weekly_report(db=db or get_db(), notifier=notifier or get_notifier())


def run_position_monitor_job(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> dict[str, Any]:
    """Check OPEN positions against hard Stop-Loss & Take-Profit targets."""
    return monitor_open_positions(db=db or get_db(), notifier=notifier or get_notifier())


def start_scheduler() -> BackgroundScheduler:
    """Initialize and start the singleton BackgroundScheduler (Asia/Kolkata)."""
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None and _SCHEDULER.running:
            return _SCHEDULER

        scheduler = BackgroundScheduler(timezone=IST)

        # Daily PnL midnight reset: 00:01 IST every day
        scheduler.add_job(
            run_daily_pnl_reset_job,
            trigger=CronTrigger(hour=0, minute=1, timezone=IST),
            id="daily_pnl_midnight_reset",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Morning Market Regime Brief: Mon-Fri at 09:00 IST
        scheduler.add_job(
            run_morning_regime_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=0, timezone=IST),
            id="morning_regime_brief",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        if config.is_nse_intraday_enabled():
            # Indian Stocks Intraday (NSE): Mon-Fri 15-min interval during market hours
            scheduler.add_job(
                run_stock_scan_cycle,
                trigger=IntervalTrigger(minutes=15, timezone=IST),
                id="nse_intraday_scan",
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
        else:
            # Indian Stocks Swing (NSE): Mon-Fri at 09:30, 11:30, 13:30 IST
            scheduler.add_job(
                run_stock_scan_cycle,
                trigger=CronTrigger(day_of_week="mon-fri", hour="9,11,13", minute="30", timezone=IST),
                id="nse_scan_30m_slots",
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
            # Indian Stocks Swing (NSE): Mon-Fri at 15:00 IST
            scheduler.add_job(
                run_stock_scan_cycle,
                trigger=CronTrigger(day_of_week="mon-fri", hour="15", minute="0", timezone=IST),
                id="nse_scan_1500_slot",
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
        # Intraday Auto Square-Off (Mon-Fri at 15:08 IST — no-op in SWING mode)
        scheduler.add_job(
            run_intraday_squareoff_job,
            trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=8, timezone=IST),
            id="nse_intraday_squareoff",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Crypto (Binance): 24/7 configurable interval
        scheduler.add_job(
            run_crypto_scan_cycle,
            trigger=IntervalTrigger(minutes=max(1, config.CRYPTO_SCAN_INTERVAL_MIN), timezone=IST),
            id="crypto_scan_interval",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Automated Stop-Loss / Take-Profit Exit Monitor every 5 minutes
        scheduler.add_job(
            run_position_monitor_job,
            trigger=IntervalTrigger(minutes=5, timezone=IST),
            id="position_sl_tp_monitor",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Daily Summary at 15:45 IST
        scheduler.add_job(
            run_daily_summary_job,
            trigger=CronTrigger(hour=15, minute=45, timezone=IST),
            id="daily_telegram_summary",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Daily Guardrail ROI 24h checker & equity snapshot at 16:00 IST
        scheduler.add_job(
            run_guardrail_roi_job,
            trigger=CronTrigger(hour=16, minute=0, timezone=IST),
            id="daily_guardrail_roi_check",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Weekly Quant Scorecard & Equity Chart: Sunday at 18:00 IST
        scheduler.add_job(
            run_weekly_report_job,
            trigger=CronTrigger(day_of_week="sun", hour=18, minute=0, timezone=IST),
            id="weekly_quant_report",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )

        scheduler.start()
        _SCHEDULER = scheduler
        logger.info("BackgroundScheduler started in Asia/Kolkata timezone.")
        return scheduler


def stop_scheduler() -> None:
    """Gracefully shut down the active BackgroundScheduler if running."""
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None:
            if _SCHEDULER.running:
                _SCHEDULER.shutdown(wait=False)
            _SCHEDULER = None


def get_scheduler_status() -> dict[str, Any]:
    """Return running state and registered job next-run timestamps."""
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None or not _SCHEDULER.running:
            return {"running": False, "jobs": []}
        jobs = [
            {
                "id": job.id,
                "next_run_time": str(job.next_run_time) if job.next_run_time else "N/A",
            }
            for job in _SCHEDULER.get_jobs()
        ]
        return {"running": True, "jobs": jobs}
