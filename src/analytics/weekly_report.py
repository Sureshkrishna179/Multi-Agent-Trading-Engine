"""
Weekly Quant Scorecard & Equity Curve Analytics (Sunday 18:00 IST)
==================================================================
Computes Win Rate %, Max Drawdown %, Profit Factor / Sharpe Ratio (graceful fallback
on low trade counts, zero NaN), Fee Drag %, Per-Agent Hit Rate, and Weekly Guardrail ROI.
Renders a dark-themed equity curve vs. Nifty 50 & BTC buy-and-hold PNG cleanly in memory.
"""

from __future__ import annotations

import io
import logging
import math
from datetime import datetime
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from src import config
from src.analytics.guardrail_roi import get_guardrail_roi_summary
from src.connectors import crypto_market, indian_market
from src.database import DatabaseClient
from src.security_audit import redact_secrets
from src.trade_guard import IST, amount_to_usd

logger = logging.getLogger(__name__)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
        return default if (math.isnan(num) or math.isinf(num)) else num
    except (TypeError, ValueError):
        return default


def _compute_max_drawdown_pct(snapshots: list[dict[str, Any]], pnls: list[float]) -> float:
    """Compute max drawdown % from equity snapshots or cumulative realized PnL."""
    series: list[float] = []
    if len(snapshots) >= 2:
        for row in snapshots:
            inr_usd = amount_to_usd("NSE", _safe_float(row.get("equity_inr"), config.DEFAULT_PAPER_CASH_INR))
            usdt = _safe_float(row.get("equity_usdt"), config.DEFAULT_PAPER_CASH_USDT)
            series.append(usdt + inr_usd)
    else:
        base_usd = config.DEFAULT_PAPER_CASH_USDT + amount_to_usd("NSE", config.DEFAULT_PAPER_CASH_INR)
        cur = base_usd
        series.append(cur)
        for pnl in pnls:
            cur += pnl
            series.append(cur)

    if not series:
        return 0.0
    peak = series[0]
    max_dd = 0.0
    for eq in series:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = ((peak - eq) / peak) * 100.0
            if dd > max_dd:
                max_dd = dd
    return round(max_dd, 2)


def _trade_pnl_usd(trade: dict[str, Any]) -> float:
    """Normalize a trade log P&L to USD (converting legacy INR exit rows safely)."""
    if trade.get("pnl_usd") is not None:
        return _safe_float(trade.get("pnl_usd"), 0.0)
    raw_pnl = _safe_float(trade.get("pnl"), 0.0)
    mkt = str(trade.get("market", "CRYPTO")).upper()
    idem = str(trade.get("idempotency_key", ""))
    reason = str(trade.get("agent_reasoning", ""))
    is_legacy_native_exit = bool(
        trade.get("is_exit") is True
        or idem.startswith("EXIT-")
        or reason.startswith(("[SL_HIT]", "[TP_HIT]", "[INTRADAY_SQUAREOFF]"))
    )
    if is_legacy_native_exit and mkt == "NSE":
        return amount_to_usd("NSE", raw_pnl)
    return raw_pnl


def compute_quant_scorecard(db: DatabaseClient) -> dict[str, Any]:
    """Compute portfolio Quant Scorecard & Per-Agent Hit Rate with zero NaN guarantees."""
    trades = db.get_recent_trade_logs(limit=200)
    executed_trades = [t for t in trades if str(t.get("action", "")).upper() in ("BUY", "SELL")]
    snapshots = db.get_daily_snapshots(limit=90)
    roi_summary = get_guardrail_roi_summary(db)

    pnls = [_trade_pnl_usd(t) for t in executed_trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    trade_count = len(executed_trades)
    win_rate_pct = round((len(wins) / trade_count) * 100.0, 2) if trade_count > 0 else 0.0

    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        profit_factor = round(gross_profit / gross_loss, 2)
    else:
        profit_factor = round(gross_profit, 2) if gross_profit > 0 else 0.0

    sharpe_ratio: float | str
    if len(pnls) >= 2:
        mean_r = sum(pnls) / len(pnls)
        var = sum((p - mean_r) ** 2 for p in pnls) / max(1, len(pnls) - 1)
        std = math.sqrt(var)
        sharpe_ratio = round((mean_r / std) * math.sqrt(252.0), 2) if std > 1e-9 else 0.0
    else:
        sharpe_ratio = 0.0

    total_fees_usd = sum(
        amount_to_usd(str(t.get("market", "CRYPTO")), _safe_float(t.get("fee"), 0.0))
        for t in executed_trades
    )
    total_notional_usd = sum(
        amount_to_usd(
            str(t.get("market", "CRYPTO")),
            _safe_float(t.get("price"), 0.0) * _safe_float(t.get("quantity"), 0.0),
        )
        for t in executed_trades
    )
    fee_drag_pct = round((total_fees_usd / total_notional_usd) * 100.0, 3) if total_notional_usd > 0 else 0.0
    max_drawdown_pct = _compute_max_drawdown_pct(snapshots, pnls)

    # Per-agent hit rate inferred from checked 24h signal_outcomes agent_votes
    outcomes = [o for o in db.get_signal_outcomes(limit=200) if o.get("checked_24h")]
    agent_hits: dict[str, list[bool]] = {}
    for row in outcomes:
        votes = row.get("agent_votes") or {}
        if not isinstance(votes, dict):
            continue
        side = str(row.get("proposed_side", "BUY")).upper()
        avoided = _safe_float(row.get("avoided_pnl_with_fees"), 0.0)
        # If avoided_pnl > 0, the proposed side lost money; so agents voting AGAINST were right
        proposed_was_profitable = avoided < 0
        for agent_name, vote_action in votes.items():
            v_str = str(vote_action).upper()
            if v_str not in ("BUY", "SELL"):
                continue
            voted_same_side = v_str == side
            hit = voted_same_side if proposed_was_profitable else (not voted_same_side)
            agent_hits.setdefault(str(agent_name), []).append(hit)

    per_agent_hit_rate = {
        name: round((sum(1 for h in hits if h) / len(hits)) * 100.0, 1)
        for name, hits in agent_hits.items()
        if hits
    }

    return {
        "trade_count": trade_count,
        "win_rate_pct": win_rate_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "profit_factor": profit_factor,
        "sharpe_ratio": sharpe_ratio,
        "fee_drag_pct": fee_drag_pct,
        "per_agent_hit_rate": per_agent_hit_rate,
        "guardrail_roi_inr": roi_summary["avoided_inr"],
        "guardrail_roi_usdt": roi_summary["avoided_usdt"],
        "guardrail_roi_usd_equiv": roi_summary["avoided_usd_equiv"],
        "checked_rejections": roi_summary["checked_count"],
    }


def render_equity_chart_png(snapshots: list[dict[str, Any]] | None = None) -> bytes:
    """
    Render a dark-themed portfolio equity curve vs Nifty 50 / BTC buy-and-hold PNG
    directly into an in-memory io.BytesIO buffer. Handles 0, 1, and N snapshot rows cleanly.
    """
    rows = list(snapshots or [])
    fig, ax = plt.subplots(figsize=(9, 4.5), dpi=130)
    fig.patch.set_facecolor("#0e1117")
    ax.set_facecolor("#161b22")
    ax.tick_params(colors="#c9d1d9", labelsize=8.5)
    for spine in ax.spines.values():
        spine.set_color("#30363d")

    if not rows:
        ax.plot([0, 1], [100.0, 100.0], color="#58a6ff", linewidth=2.2, label="Portfolio Index (Base 100)")
        ax.set_title("Weekly Equity Curve vs Benchmarks (Awaiting Daily Snapshots)", color="#f0f6fc", fontsize=11)
        ax.set_xlabel("Session", color="#8b949e")
        ax.set_ylabel("Indexed Value (100 = Start)", color="#8b949e")
    else:
        dates = [str(r.get("snapshot_date", idx + 1)) for idx, r in enumerate(rows)]
        port_vals = [
            _safe_float(r.get("equity_usdt"), config.DEFAULT_PAPER_CASH_USDT)
            + amount_to_usd("NSE", _safe_float(r.get("equity_inr"), config.DEFAULT_PAPER_CASH_INR))
            for r in rows
        ]
        p0 = port_vals[0] if port_vals[0] > 0 else 1.0
        port_idx = [(v / p0) * 100.0 for v in port_vals]

        x_vals = list(range(len(dates)))
        marker = "o" if len(dates) == 1 else None
        ax.plot(
            x_vals,
            port_idx,
            color="#3fb950",
            linewidth=2.3,
            marker=marker,
            label="Trading Engine Equity",
        )

        nifty_vals = [r.get("nifty_close") for r in rows]
        if all(_safe_float(v, 0.0) > 0 for v in nifty_vals):
            n0 = _safe_float(nifty_vals[0], 1.0)
            nifty_idx = [(_safe_float(v, n0) / n0) * 100.0 for v in nifty_vals]
            ax.plot(x_vals, nifty_idx, color="#58a6ff", linestyle="--", linewidth=1.6, marker=marker, label="Nifty 50")

        btc_vals = [r.get("btc_close") for r in rows]
        if all(_safe_float(v, 0.0) > 0 for v in btc_vals):
            b0 = _safe_float(btc_vals[0], 1.0)
            btc_idx = [(_safe_float(v, b0) / b0) * 100.0 for v in btc_vals]
            ax.plot(x_vals, btc_idx, color="#f0883e", linestyle=":", linewidth=1.8, marker=marker, label="BTC/USDT")

        ax.set_xticks(x_vals)
        ax.set_xticklabels(dates, rotation=25, ha="right")
        ax.set_title("Portfolio Equity Curve vs Nifty 50 & BTC Buy-and-Hold", color="#f0f6fc", fontsize=11)
        ax.set_ylabel("Indexed Return (Base 100)", color="#8b949e")

    ax.grid(color="#30363d", linestyle="--", linewidth=0.5, alpha=0.6)
    ax.legend(facecolor="#0e1117", edgecolor="#30363d", labelcolor="#c9d1d9", fontsize=8.5)
    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def record_daily_equity_snapshot(db: DatabaseClient) -> dict[str, Any] | None:
    """Capture end-of-day INR/USDT equity and benchmark closes in daily_snapshots."""
    try:
        state = db.get_bot_state()
        if not state.get("db_healthy", False):
            return None
        today_str = datetime.now(IST).strftime("%Y-%m-%d")

        nifty_close = None
        btc_close = None
        try:
            nifty_close = float(indian_market.get_current_price("^NSEI"))
        except Exception:
            pass
        try:
            btc_close = float(crypto_market.get_current_price("BTC/USDT"))
        except Exception:
            pass

        trades = db.get_recent_trade_logs(limit=100)
        today_fees = sum(
            amount_to_usd(str(t.get("market", "CRYPTO")), _safe_float(t.get("fee"), 0.0))
            for t in trades
            if str(t.get("created_at", "")).startswith(today_str)
        )

        open_positions = db.get_open_positions()
        deployed_inr = sum(
            _safe_float(p.get("entry_price"), 0.0) * _safe_float(p.get("quantity"), 0.0)
            for p in open_positions
            if str(p.get("market", "")).upper() == "NSE"
        )
        deployed_usdt = sum(
            _safe_float(p.get("entry_price"), 0.0) * _safe_float(p.get("quantity"), 0.0)
            for p in open_positions
            if str(p.get("market", "")).upper() == "CRYPTO"
        )

        snapshot = {
            "snapshot_date": today_str,
            "equity_inr": round(
                _safe_float(state.get("cash_balance_inr"), config.DEFAULT_PAPER_CASH_INR) + deployed_inr,
                2,
            ),
            "equity_usdt": round(
                _safe_float(state.get("cash_balance_usdt"), config.DEFAULT_PAPER_CASH_USDT) + deployed_usdt,
                4,
            ),
            "nifty_close": nifty_close,
            "btc_close": btc_close,
            "realized_pnl": _safe_float(state.get("daily_pnl"), 0.0),
            "total_fees": round(today_fees, 4),
        }
        return db.upsert_daily_snapshot(snapshot)
    except Exception as exc:
        logger.warning("Daily snapshot capture skipped: %s", redact_secrets(str(exc)))
        return None


def format_scorecard_caption(scorecard: dict[str, Any]) -> str:
    """Format concise Quant Scorecard caption for Telegram /report and weekly PNG."""
    hits = scorecard.get("per_agent_hit_rate") or {}
    hits_text = ", ".join(f"{k}: {v:.0f}%" for k, v in hits.items()) if hits else "Insufficient 24h sample"
    return (
        "[WEEKLY QUANT SCORECARD]\n"
        f"Trades: {scorecard['trade_count']} | Win Rate: {scorecard['win_rate_pct']:.1f}%\n"
        f"Max Drawdown: {scorecard['max_drawdown_pct']:.2f}% | Profit Factor: {scorecard['profit_factor']}\n"
        f"Sharpe: {scorecard['sharpe_ratio']} | Fee Drag: {scorecard['fee_drag_pct']:.3f}%\n"
        f"Guardrail ROI: ₹{scorecard['guardrail_roi_inr']:+,.2f} / "
        f"${scorecard['guardrail_roi_usdt']:+,.2f}\n"
        f"Agent Hit Rates: {hits_text}"
    )


def generate_and_send_weekly_report(
    db: DatabaseClient,
    notifier: Any = None,
) -> dict[str, Any]:
    """Generate Sunday weekly equity PNG + Quant Scorecard and send to Telegram."""
    scorecard = compute_quant_scorecard(db)
    snapshots = db.get_daily_snapshots(limit=90)
    png_bytes = render_equity_chart_png(snapshots)
    caption = format_scorecard_caption(scorecard)
    sent = bool(notifier.send_photo(png_bytes, caption)) if notifier is not None else False
    return {"scorecard": scorecard, "png_bytes": png_bytes, "caption": caption, "sent": sent}
