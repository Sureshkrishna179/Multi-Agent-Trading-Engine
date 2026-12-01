"""
Filtered Telegram Notification Service
======================================
Sends structured, secret-sanitized alerts to Telegram ONLY for:
  1. Executed trades ([PAPER] / [LIVE], symbol, action, price, qty, fee, SL, 2-line reasoning)
  2. HIGH risk alerts or flagged momentum-shift opportunities
  3. Circuit-breaker auto-halts, malfunction guard rejections, or critical API errors
  4. Daily 15:45 IST summary report
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from src import config
from src.security_audit import redact_secrets

logger = logging.getLogger(__name__)


def truncate_on_word_boundary(text: str, max_len: int = 220) -> str:
    """Trim rationale summaries cleanly at a word boundary without splitting words."""
    normalized = " | ".join(line.strip() for line in str(text).splitlines() if line.strip())
    if len(normalized) <= max_len:
        return normalized
    clipped = normalized[:max_len]
    if not normalized[max_len].isspace() and " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    cleaned = clipped.rstrip(" ,;:|")
    return f"{cleaned}..." if cleaned else f"{clipped}..."


class TelegramNotifier:
    """Telegram Bot HTTP API sender with retries, explicit timeouts, and secret redaction."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        timeout: float = 8.0,
        max_retries: int = 3,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self.timeout = timeout
        self.max_retries = max_retries

    @property
    def bot_token(self) -> str:
        return self._bot_token if self._bot_token is not None else config.TELEGRAM_BOT_TOKEN

    @property
    def chat_id(self) -> str:
        return self._chat_id if self._chat_id is not None else config.TELEGRAM_CHAT_ID

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send_raw(self, message: str) -> bool:
        """Send a secret-sanitized text message to Telegram with bounded retries."""
        safe_text = redact_secrets(message)[:3900]
        if not self.is_configured():
            logger.info("Telegram not configured; suppressed alert: %s", safe_text[:120])
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": safe_text}

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = requests.post(url, json=payload, timeout=self.timeout)
                if resp.status_code == 200:
                    return True
                logger.warning("Telegram HTTP %s on attempt %s", resp.status_code, attempt)
            except requests.RequestException as exc:
                logger.warning("Telegram request error on attempt %s: %s", attempt, redact_secrets(str(exc)))
            if attempt < self.max_retries:
                time.sleep(0.5 * attempt)
        return False

    def send_photo(self, photo_bytes: bytes, caption: str = "") -> bool:
        """Send an in-memory PNG image with secret-sanitized caption via Telegram sendPhoto."""
        safe_caption = redact_secrets(caption)[:1024]
        if not self.is_configured():
            logger.info("Telegram not configured; suppressed photo alert: %s", safe_caption[:120])
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendPhoto"
        data = {"chat_id": self.chat_id, "caption": safe_caption}

        for attempt in range(1, self.max_retries + 1):
            try:
                files = {"photo": ("weekly_equity.png", photo_bytes, "image/png")}
                resp = requests.post(url, data=data, files=files, timeout=max(self.timeout, 15.0))
                if resp.status_code == 200:
                    return True
                logger.warning("Telegram sendPhoto HTTP %s on attempt %s", resp.status_code, attempt)
            except requests.RequestException as exc:
                logger.warning(
                    "Telegram sendPhoto error on attempt %s: %s",
                    attempt,
                    redact_secrets(str(exc)),
                )
            if attempt < self.max_retries:
                time.sleep(0.5 * attempt)
        return False

    def notify_trade_executed(
        self,
        mode: str,
        symbol: str,
        action: str,
        price: float,
        quantity: float,
        fee: float,
        stop_loss: float,
        reasoning: str,
        risk_level: str = "LOW",
        take_profit: float | None = None,
        round_trip_cost: float | None = None,
        expected_rr: float | None = None,
        market: str = "",
    ) -> bool:
        """Send instant notification for an executed PAPER or LIVE trade."""
        short_reason = truncate_on_word_boundary(str(reasoning), max_len=220)
        tag = f"[{mode.upper()}]"
        risk_banner = " | HIGH RISK" if risk_level == "HIGH" else ""
        is_nse = market.upper() == "NSE" or symbol.upper().endswith(".NS")
        cur = "₹" if is_nse else "$"

        rr_val = expected_rr
        if rr_val is None and take_profit is not None:
            risk_dist = abs(float(price) - float(stop_loss))
            if risk_dist > 0:
                rr_val = abs(float(take_profit) - float(price)) / risk_dist
        rr_text = f"{rr_val:.2f}x" if rr_val and rr_val > 0 else "N/A"
        cost_val = round_trip_cost if round_trip_cost is not None else (float(fee) * 2.0)
        cost_text = f"{cur}{cost_val:.2f}" if is_nse else f"{cur}{cost_val:.4f}"

        msg = (
            f"{tag} TRADE EXECUTED{risk_banner}\n"
            f"Asset: {symbol} | Side: {action}\n"
            f"Price: {cur}{price} | Qty: {quantity} | SL: {cur}{stop_loss}\n"
            f"Expected R:R: {rr_text} | Est. Round-Trip Cost: {cost_text}\n"
            f"Rationale: {short_reason}"
        )
        return self.send_raw(msg)

    def notify_high_risk_or_switch(
        self,
        symbol: str,
        action: str,
        details: str,
    ) -> bool:
        """Notify on HIGH risk alerts or flagged momentum-shift switches."""
        msg = (
            f"[HIGH RISK ALERT] {symbol} ({action})\n"
            f"{details}"
        )
        return self.send_raw(msg)

    def notify_critical_alert(
        self,
        title: str,
        symbol: str | None,
        details: str,
    ) -> bool:
        """Notify on circuit-breaker halts, malfunction guard rejections, or API errors."""
        target = f" | Symbol: {symbol}" if symbol else ""
        msg = f"[CRITICAL]{target} {title}\n{details}"
        return self.send_raw(msg)

    def send_daily_summary(
        self,
        open_positions: list[dict[str, Any]],
        daily_pnl: float,
        rejected_count: int,
        audit_status: str,
        cash_balance_inr: float | None = None,
        cash_balance_usdt: float | None = None,
        near_misses: list[dict[str, Any]] | None = None,
        guardrail_roi: dict[str, Any] | None = None,
    ) -> bool:
        """Send once-daily 15:45 IST portfolio, Near-Miss radar & Guardrail ROI summary."""
        pos_lines = ", ".join(f"{p.get('symbol')}({p.get('side')})" for p in open_positions[:10]) or "None"
        lines = [
            "[DAILY SUMMARY - 15:45 IST]",
            f"Open Positions ({len(open_positions)}): {pos_lines}",
        ]
        if cash_balance_inr is not None or cash_balance_usdt is not None:
            inr_txt = f"₹{float(cash_balance_inr or 0.0):,.2f}"
            usdt_txt = f"${float(cash_balance_usdt or 0.0):,.2f}"
            lines.append(f"Wallets: INR {inr_txt} | USDT {usdt_txt}")
        lines.append(f"Daily PnL: {daily_pnl:+.2f}")
        lines.append(f"Rejected Trades Today: {rejected_count}")

        if near_misses:
            nm_parts = [
                f"{m.get('symbol')} ({float(m.get('conviction_score', 0.0)):.2f})"
                for m in near_misses[:2]
            ]
            lines.append(f"Top Near-Miss Setups: {', '.join(nm_parts)}")

        if guardrail_roi:
            avoided_inr = float(guardrail_roi.get("avoided_inr", 0.0))
            avoided_usdt = float(guardrail_roi.get("avoided_usdt", 0.0))
            checked = int(guardrail_roi.get("checked_count", 0))
            lines.append(
                f"Guardrail ROI ({checked} checked): "
                f"₹{avoided_inr:+,.2f} / ${avoided_usdt:+,.2f} Losses & Fees Avoided"
            )

        lines.append(f"Security Audit Status: {audit_status}")
        return self.send_raw("\n".join(lines))


_DEFAULT_NOTIFIER = TelegramNotifier()


def get_notifier() -> TelegramNotifier:
    """Return shared TelegramNotifier instance."""
    return _DEFAULT_NOTIFIER
