"""
Hugging Face Spaces Gradio Dashboard & 24/7 Autonomous Runtime
==============================================================
Exposes:
  - Read-only Trading Mode, Security & Health Audit status, Pause/Circuit-Breaker status,
    Cash Balance, Daily P&L, Open Positions, Recent Trade Logs, and Audit Logs.
  - PIN-protected manual controls (DASHBOARD_PIN):
      * Run Stock Scan Now
      * Run Crypto Scan Now
      * Send Test Telegram Alert
      * Emergency Kill Switch (Pause / Resume)
"""

from __future__ import annotations

import hmac
import io
import os
import sys
from pathlib import Path
from typing import Any

from PIL import Image

try:
    import spaces  # type: ignore[import-not-found]
except ImportError:
    class _NoOpSpaces:
        @staticmethod
        def GPU(fn: Any = None, **_kwargs: Any) -> Any:
            if fn is None:
                return lambda inner: inner
            return fn

    spaces = _NoOpSpaces()  # type: ignore[assignment]

import gradio as gr
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src import config
from src.analytics.guardrail_roi import get_guardrail_roi_summary
from src.analytics.weekly_report import compute_quant_scorecard, render_equity_chart_png
from src.database import DatabaseClient, get_db
from src.notifier import TelegramNotifier, get_notifier
from src.scheduler import get_scheduler_status, run_crypto_scan_cycle, run_stock_scan_cycle, start_scheduler
from src.security_audit import get_last_audit_report, redact_secrets, run_startup_audit
from src.telegram_commands import start_telegram_command_listener

_RUNTIME_INITIALIZED = False


def verify_dashboard_pin(entered_pin: str) -> tuple[bool, str]:
    """Constant-time verification against DASHBOARD_PIN; fails closed if unset."""
    configured_pin = config.DASHBOARD_PIN or os.getenv("DASHBOARD_PIN", "")
    if not configured_pin:
        return False, "DASHBOARD_PIN is not configured — manual controls locked (fail-closed)."
    if not entered_pin or not hmac.compare_digest(str(entered_pin).strip(), str(configured_pin).strip()):
        return False, "Invalid DASHBOARD_PIN."
    return True, "PIN verified."


def initialize_runtime(
    db: DatabaseClient | None = None,
    notifier: TelegramNotifier | None = None,
) -> dict[str, Any]:
    """Run startup security audit and start APScheduler & read-only Telegram command polling."""
    global _RUNTIME_INITIALIZED
    active_db = db or get_db()
    active_notifier = notifier or get_notifier()
    audit_report = run_startup_audit(db=active_db, notifier=active_notifier)
    start_scheduler()
    start_telegram_command_listener()
    _RUNTIME_INITIALIZED = True
    return audit_report


def _format_audit_badge(report: dict[str, Any]) -> str:
    status = report.get("status", "UNKNOWN")
    issues = report.get("issues") or []
    live_str = "LIVE ARMED" if report.get("live_execution_reachable") else "PAPER LOCKED"
    detail = "; ".join(issues) if issues else "All capability, .gitignore & guard checks passed."
    return f"**Security Audit:** `{status}` | **Execution Lock:** `{live_str}`\n\n_{detail}_"


def fetch_dashboard_snapshot(db: DatabaseClient | None = None) -> tuple[Any, ...]:
    """Fetch current state, audit badge, positions, trade logs, and audit logs for UI."""
    active_db = db or get_db()
    state = active_db.get_bot_state()
    audit = get_last_audit_report()
    sched = get_scheduler_status()

    mode_str = config.get_trading_mode()
    double_lock = "ARMED" if config.is_live_trading_enabled() else "LOCKED (PAPER)"
    paused = bool(state.get("is_paused", False))
    pause_reason = state.get("pause_reason") or ("Paused" if paused else "Active — Scanning")
    cash_inr = float(state.get("cash_balance_inr", config.DEFAULT_PAPER_CASH_INR))
    cash_usdt = float(state.get("cash_balance_usdt", state.get("cash_balance", config.DEFAULT_PAPER_CASH_USDT)))
    daily_pnl = float(state.get("daily_pnl", 0.0))
    db_healthy = bool(state.get("db_healthy", False))

    status_md = (
        f"### Mode: `{mode_str}` (`{double_lock}`) | "
        f"Status: **{'PAUSED ⛔' if paused else 'RUNNING 🟢'}** | "
        f"INR Wallet: `₹{cash_inr:,.2f}` | USDT Wallet: `${cash_usdt:,.2f}` | "
        f"Daily PnL: `${daily_pnl:+,.2f}`\n\n"
        f"**Supabase:** `{'CONNECTED' if db_healthy else 'DISCONNECTED (FAIL-CLOSED)'}` | "
        f"**Scheduler:** `{'RUNNING' if sched.get('running') else 'STANDBY'}` | "
        f"**Reason:** {redact_secrets(pause_reason)}"
    )
    audit_md = _format_audit_badge(audit)

    if db_healthy:
        pos_rows = active_db.get_open_positions()
        trade_rows = active_db.get_recent_trade_logs(limit=25)
        audit_rows = active_db.get_recent_audit_logs(limit=25)
        snapshots = active_db.get_daily_snapshots(limit=90)
        scorecard = compute_quant_scorecard(active_db)
        roi_summary = get_guardrail_roi_summary(active_db)
        near_miss_rows = roi_summary.get("top_near_misses") or []
    else:
        pos_rows, trade_rows, audit_rows, snapshots, near_miss_rows = [], [], [], [], []
        scorecard = {
            "trade_count": 0,
            "win_rate_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "profit_factor": 0.0,
            "sharpe_ratio": 0.0,
            "fee_drag_pct": 0.0,
            "guardrail_roi_inr": 0.0,
            "guardrail_roi_usdt": 0.0,
            "per_agent_hit_rate": {},
        }

    pos_df = pd.DataFrame(pos_rows) if pos_rows else pd.DataFrame(
        columns=[
            "symbol", "market", "side", "entry_price", "quantity",
            "stop_loss", "take_profit", "momentum_score", "mode", "opened_at",
        ]
    )
    trade_df = pd.DataFrame(trade_rows) if trade_rows else pd.DataFrame(
        columns=[
            "created_at", "symbol", "market", "action", "price",
            "quantity", "fee", "pnl", "risk_level", "mode", "agent_reasoning",
        ]
    )
    audit_df = pd.DataFrame(audit_rows) if audit_rows else pd.DataFrame(
        columns=["created_at", "event_type", "severity", "symbol", "details"]
    )
    near_miss_df = pd.DataFrame(near_miss_rows) if near_miss_rows else pd.DataFrame(
        columns=[
            "created_at", "symbol", "market", "proposed_side",
            "conviction_score", "outcome_type", "block_reason", "avoided_pnl_with_fees",
        ]
    )

    hits = scorecard.get("per_agent_hit_rate") or {}
    hits_str = ", ".join(f"`{k}: {v:.1f}%`" for k, v in hits.items()) if hits else "_Collecting 24h outcomes_"
    metrics_md = (
        f"### Quant Metrics Summary\n"
        f"- **Trades:** `{scorecard['trade_count']}` | **Win Rate:** `{scorecard['win_rate_pct']:.1f}%` | "
        f"**Max Drawdown:** `{scorecard['max_drawdown_pct']:.2f}%`\n"
        f"- **Profit Factor:** `{scorecard['profit_factor']}` | **Sharpe:** `{scorecard['sharpe_ratio']}` | "
        f"**Fee Drag:** `{scorecard['fee_drag_pct']:.3f}%`\n"
        f"- **Guardrail ROI (Avoided):** `₹{scorecard['guardrail_roi_inr']:+,.2f}` / "
        f"`${scorecard['guardrail_roi_usdt']:+,.2f}`\n"
        f"- **Per-Agent Hit Rate:** {hits_str}"
    )

    chart_bytes = render_equity_chart_png(snapshots)
    chart_img = Image.open(io.BytesIO(chart_bytes))

    return status_md, audit_md, pos_df, trade_df, audit_df, chart_img, metrics_md, near_miss_df


@spaces.GPU
def handle_stock_scan(pin: str) -> tuple[Any, ...]:
    ok, msg = verify_dashboard_pin(pin)
    if not ok:
        return f"⛔ {msg}", *fetch_dashboard_snapshot()
    res = run_stock_scan_cycle()
    return f"Stock Scan Result: {res}", *fetch_dashboard_snapshot()


def handle_crypto_scan(pin: str) -> tuple[Any, ...]:
    ok, msg = verify_dashboard_pin(pin)
    if not ok:
        return f"⛔ {msg}", *fetch_dashboard_snapshot()
    res = run_crypto_scan_cycle()
    return f"Crypto Scan Result: {res}", *fetch_dashboard_snapshot()


def handle_test_telegram(pin: str) -> tuple[Any, ...]:
    ok, msg = verify_dashboard_pin(pin)
    if not ok:
        return f"⛔ {msg}", *fetch_dashboard_snapshot()
    sent = get_notifier().send_raw("[TEST ALERT] Multi-Agent Trading Engine Telegram link verified.")
    status = "✅ Test Telegram alert sent." if sent else "⚠️ Telegram not configured or send failed."
    return status, *fetch_dashboard_snapshot()


def handle_kill_switch(pin: str, action: str) -> tuple[Any, ...]:
    ok, msg = verify_dashboard_pin(pin)
    db = get_db()
    if not ok:
        db.insert_audit_log("MANUAL_OVERRIDE", "WARNING", None, {"action": action, "status": "PIN_FAILED"})
        return f"⛔ {msg}", *fetch_dashboard_snapshot(db)

    pause_flag = action == "PAUSE"
    reason = "Emergency Kill Switch activated via dashboard" if pause_flag else ""
    db.set_paused(pause_flag, reason)
    if not pause_flag:
        db.reset_consecutive_errors()
    db.insert_audit_log(
        "MANUAL_OVERRIDE",
        "CRITICAL" if pause_flag else "INFO",
        None,
        {"action": action, "is_paused": pause_flag},
    )
    if pause_flag:
        get_notifier().notify_critical_alert("Emergency Kill Switch Activated", None, reason)
    return f"Kill Switch executed: {action}", *fetch_dashboard_snapshot(db)


def create_app() -> gr.Blocks:
    """Build and return the Gradio dashboard Blocks application."""
    with gr.Blocks(title="Multi-Agent Quantitative Trading Engine") as demo:
        gr.Markdown("# ⬡ Multi-Agent Autonomous Trading Engine (Fail-Closed)")

        status_box = gr.Markdown()
        audit_box = gr.Markdown()

        with gr.Row():
            refresh_btn = gr.Button("🔄 Refresh Dashboard", variant="secondary")

        with gr.Accordion("🔐 Protected Desk Controls (Requires DASHBOARD_PIN)", open=True):
            pin_input = gr.Textbox(label="Dashboard PIN", type="password", placeholder="Enter DASHBOARD_PIN")
            action_output = gr.Textbox(label="Action Status", interactive=False)
            with gr.Row():
                stock_btn = gr.Button("🇮🇳 Run Stock Scan Now", variant="primary")
                crypto_btn = gr.Button("₿ Run Crypto Scan Now", variant="primary")
                tg_btn = gr.Button("📨 Send Test Telegram Alert")
            with gr.Row():
                pause_btn = gr.Button("⛔ Emergency Kill Switch (PAUSE)", variant="stop")
                resume_btn = gr.Button("▶️ Resume Trading (CLEAR PAUSE)")

        with gr.Tabs():
            with gr.Tab("Open Positions"):
                positions_table = gr.Dataframe(interactive=False, wrap=True)
            with gr.Tab("Recent Trade Logs"):
                trades_table = gr.Dataframe(interactive=False, wrap=True)
            with gr.Tab("Recent Audit Logs"):
                audits_table = gr.Dataframe(interactive=False, wrap=True)
            with gr.Tab("Analytics & Research"):
                equity_chart = gr.Image(label="Equity Curve vs Benchmarks (Nifty 50 & BTC)", interactive=False)
                metrics_md_box = gr.Markdown()
                gr.Markdown("#### Near-Miss Watchlist Radar (`signal_outcomes`)")
                near_miss_table = gr.Dataframe(interactive=False, wrap=True)

        outputs = [
            status_box,
            audit_box,
            positions_table,
            trades_table,
            audits_table,
            equity_chart,
            metrics_md_box,
            near_miss_table,
        ]

        demo.load(fn=fetch_dashboard_snapshot, outputs=outputs)
        refresh_btn.click(fn=fetch_dashboard_snapshot, outputs=outputs)

        stock_btn.click(fn=handle_stock_scan, inputs=[pin_input], outputs=[action_output, *outputs])
        crypto_btn.click(fn=handle_crypto_scan, inputs=[pin_input], outputs=[action_output, *outputs])
        tg_btn.click(fn=handle_test_telegram, inputs=[pin_input], outputs=[action_output, *outputs])
        pause_btn.click(
            fn=lambda p: handle_kill_switch(p, "PAUSE"),
            inputs=[pin_input],
            outputs=[action_output, *outputs],
        )
        resume_btn.click(
            fn=lambda p: handle_kill_switch(p, "RESUME"),
            inputs=[pin_input],
            outputs=[action_output, *outputs],
        )

    return demo


demo = create_app()

if __name__ == "__main__":
    initialize_runtime()
    port = int(os.getenv("PORT", "7860"))
    demo.launch(server_name="0.0.0.0", server_port=port)
