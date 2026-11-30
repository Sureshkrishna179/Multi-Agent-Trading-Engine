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
    ) -> bool:
        """Send instant notification for an executed PAPER or LIVE trade."""
        short_reason = " | ".join(line.strip() for line in str(reasoning).splitlines() if line.strip())[:220]
        tag = f"[{mode.upper()}]"
        risk_banner = " | HIGH RISK" if risk_level == "HIGH" else ""
        msg = (
            f"{tag} TRADE EXECUTED{risk_banner}\n"
            f"Asset: {symbol} | Side: {action}\n"
            f"Price: {price} | Qty: {quantity} | Fee: {fee:.4f} | SL: {stop_loss}\n"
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
    ) -> bool:
        """Send once-daily 15:45 IST portfolio & health summary."""
        pos_lines = ", ".join(f"{p.get('symbol')}({p.get('side')})" for p in open_positions[:10]) or "None"
        msg = (
            "[DAILY SUMMARY - 15:45 IST]\n"
            f"Open Positions ({len(open_positions)}): {pos_lines}\n"
            f"Daily PnL: {daily_pnl:+.2f}\n"
            f"Rejected Trades Today: {rejected_count}\n"
            f"Security Audit Status: {audit_status}"
        )
        return self.send_raw(msg)


_DEFAULT_NOTIFIER = TelegramNotifier()


def get_notifier() -> TelegramNotifier:
    """Return shared TelegramNotifier instance."""
    return _DEFAULT_NOTIFIER
