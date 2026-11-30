"""
Security & Startup Capability Audit
===================================
- Redacts API keys, tokens, and secrets from all logs, tracebacks, and alerts.
- Audits environment readiness, .gitignore coverage, strict agent isolation,
  live-execution reachability, and Binance API key permission scopes.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import logging
import os
import re
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

from src import config

_SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z\-_]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]*"),
    re.compile(r"bot\d{6,}:[A-Za-z0-9\-_]{20,}"),
    re.compile(r"(?i)(api[_-]?key|secret|token|password|pin)\s*[:=]\s*['\"]?([^\s'\",;&]+)"),
    re.compile(r"(?i)Bearer\s+[A-Za-z0-9\-_.=]+"),
]

_SECRET_ENV_NAMES = (
    "GEMINI_API_KEY",
    "SUPABASE_KEY",
    "TELEGRAM_BOT_TOKEN",
    "BINANCE_API_KEY",
    "BINANCE_SECRET",
    "BINANCE_API_SECRET",
    "DASHBOARD_PIN",
    "REDDIT_CLIENT_SECRET",
    "TWITTER_BEARER_TOKEN",
)

_FORBIDDEN_AGENT_IMPORTS = {
    "ccxt",
    "supabase",
    "database",
    "src.database",
    "execution_engine",
    "src.execution_engine",
    "risk_executor_agent",
    "src.agents.risk_executor_agent",
    "binance",
}

_LAST_AUDIT_REPORT: dict[str, Any] | None = None


def _collect_configured_secrets() -> list[str]:
    """Collect active secret values from config & environment without logging them."""
    values: set[str] = set()
    for name in _SECRET_ENV_NAMES:
        for candidate in (getattr(config, name, ""), os.getenv(name, "")):
            if candidate and len(candidate.strip()) >= 4:
                values.add(candidate.strip())
    return sorted(values, key=len, reverse=True)


def redact_secrets(text: str | None) -> str:
    """Scrub all configured secret values and common credential patterns from text."""
    if not text:
        return ""
    sanitized = str(text)
    for secret in _collect_configured_secrets():
        sanitized = sanitized.replace(secret, "[REDACTED]")
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx == 4:  # key=value pattern
            sanitized = pattern.sub(lambda m: f"{m.group(1)}=[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def sanitize_exception(exc: BaseException) -> str:
    """Format an exception (with traceback if active) and strip any leaked secrets."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return redact_secrets(tb or repr(exc))


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips secrets from log messages and exception info."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact_secrets(rendered)
            record.args = ()
            if record.exc_info:
                formatted_exc = logging.Formatter().formatException(record.exc_info)
                record.exc_text = redact_secrets(formatted_exc)
                record.exc_info = None
        except Exception:
            record.msg = "[REDACTED LOG RECORD]"
            record.args = ()
        return True


def install_log_sanitizer() -> None:
    """Attach SecretRedactingFilter to the root logger (idempotent)."""
    root_logger = logging.getLogger()
    if not any(isinstance(f, SecretRedactingFilter) for f in root_logger.filters):
        root_logger.addFilter(SecretRedactingFilter())


def is_live_execution_reachable() -> bool:
    """Verify whether live broker execution is armed under the Double-Lock rule."""
    return config.is_live_trading_enabled()


def audit_agent_capability_isolation(agents_dir: Path | None = None) -> list[str]:
    """
    Inspect all Python files under src/agents/ using AST to confirm that no agent
    imports broker clients, execution engines, or database write credentials.
    """
    base_dir = agents_dir or (Path(__file__).resolve().parent / "agents")
    violations: list[str] = []
    if not base_dir.exists():
        return violations

    for py_file in base_dir.rglob("*.py"):
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        except SyntaxError as exc:
            violations.append(f"{py_file.name}: SyntaxError ({exc})")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in _FORBIDDEN_AGENT_IMPORTS or any(
                        alias.name.startswith(f"{mod}.") for mod in _FORBIDDEN_AGENT_IMPORTS
                    ):
                        violations.append(f"{py_file.name}: forbidden import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom):
                mod_name = node.module or ""
                for alias in node.names:
                    full_name = f"{mod_name}.{alias.name}" if mod_name else alias.name
                    if (
                        mod_name in _FORBIDDEN_AGENT_IMPORTS
                        or full_name in _FORBIDDEN_AGENT_IMPORTS
                        or any(mod_name.startswith(f"{m}.") for m in _FORBIDDEN_AGENT_IMPORTS)
                    ):
                        violations.append(f"{py_file.name}: forbidden import '{full_name}'")
    return violations


def check_gitignore_coverage(repo_root: Path | None = None) -> list[str]:
    """Verify .gitignore covers .env, *.key, and local log/cache artifacts."""
    root = repo_root or Path(__file__).resolve().parent.parent
    gitignore_path = root / ".gitignore"
    if not gitignore_path.exists():
        return [".gitignore missing"]
    lines = {line.strip() for line in gitignore_path.read_text(encoding="utf-8").splitlines()}
    required_patterns = [".env", "*.key", "logs/", "*.log", ".cache/"]
    return [pat for pat in required_patterns if pat not in lines]


def check_binance_key_permissions(
    api_key: str,
    api_secret: str,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """
    Query Binance API restrictions endpoint in LIVE mode to confirm the key is
    trading-only and does NOT allow withdrawals.
    """
    if not api_key or not api_secret:
        return {"checked": False, "safe": False, "reason": "Missing Binance keys in LIVE mode"}

    timestamp_ms = int(time.time() * 1000)
    query = urlencode({"timestamp": timestamp_ms, "recvWindow": 5000})
    signature = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    url = f"https://api.binance.com/sapi/v1/account/apiRestrictions?{query}&signature={signature}"

    try:
        resp = requests.get(
            url,
            headers={"X-MBX-APIKEY": api_key},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {
                "checked": True,
                "safe": False,
                "reason": redact_secrets(f"Binance restrictions HTTP {resp.status_code}"),
            }
        data = resp.json()
        withdraw_enabled = bool(data.get("enableWithdrawals", False))
        spot_enabled = bool(data.get("enableSpotAndMarginTrading", False))
        if withdraw_enabled:
            return {
                "checked": True,
                "safe": False,
                "enableWithdrawals": True,
                "enableSpotAndMarginTrading": spot_enabled,
                "reason": "CRITICAL: Binance API key has withdrawal permissions enabled!",
            }
        return {
            "checked": True,
            "safe": True,
            "enableWithdrawals": False,
            "enableSpotAndMarginTrading": spot_enabled,
            "reason": "Trading-only scope verified (withdrawals disabled).",
        }
    except requests.RequestException as exc:
        return {
            "checked": True,
            "safe": False,
            "reason": f"Binance permission check failed: {redact_secrets(str(exc))}",
        }


def run_startup_audit(db: Any = None, notifier: Any = None) -> dict[str, Any]:
    """
    Execute startup security & capability checks before scheduler activation.
    Logs results to Supabase audit_logs without exposing secret values.
    """
    global _LAST_AUDIT_REPORT
    install_log_sanitizer()

    required_vars = [
        "GEMINI_API_KEY",
        "SUPABASE_URL",
        "SUPABASE_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "DASHBOARD_PIN",
    ]
    missing_env = [name for name in required_vars if not getattr(config, name, "") and not os.getenv(name, "")]
    configured_env = [name for name in required_vars if name not in missing_env]

    gitignore_gaps = check_gitignore_coverage()
    isolation_violations = audit_agent_capability_isolation()
    live_enabled = is_live_execution_reachable()

    binance_scope: dict[str, Any] = {"checked": False, "safe": True, "reason": "Skipped (PAPER mode)"}
    if live_enabled:
        api_key = config.BINANCE_API_KEY or os.getenv("BINANCE_API_KEY", "")
        api_secret = config.BINANCE_SECRET or os.getenv("BINANCE_SECRET", "")
        binance_scope = check_binance_key_permissions(api_key, api_secret)

    severity = "INFO"
    status = "SECURE"
    issues: list[str] = []

    if missing_env:
        issues.append(f"Missing env vars: {', '.join(missing_env)}")
        severity = "WARNING"
        status = "WARNING"
    if gitignore_gaps:
        issues.append(f".gitignore missing entries: {', '.join(gitignore_gaps)}")
        severity = "WARNING"
        status = "WARNING"
    if isolation_violations:
        issues.append(f"Agent capability violations: {'; '.join(isolation_violations)}")
        severity = "CRITICAL"
        status = "CRITICAL"
    if live_enabled and not binance_scope.get("safe", False):
        issues.append(str(binance_scope.get("reason", "Unsafe Binance key scope")))
        severity = "CRITICAL"
        status = "CRITICAL"

    report: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "severity": severity,
        "trading_mode": config.get_trading_mode(),
        "live_execution_reachable": live_enabled,
        "configured_env_count": len(configured_env),
        "missing_env": missing_env,
        "gitignore_gaps": gitignore_gaps,
        "isolation_violations": isolation_violations,
        "binance_scope": binance_scope,
        "issues": issues,
    }
    _LAST_AUDIT_REPORT = report

    if db is not None:
        try:
            db.insert_audit_log(
                event_type="STARTUP_AUDIT",
                severity=severity,
                symbol=None,
                details=report,
            )
            if severity == "CRITICAL":
                db.set_paused(True, f"Startup security audit CRITICAL: {'; '.join(issues)}")
        except Exception as exc:
            logging.warning("Audit log write failed: %s", redact_secrets(str(exc)))

    if severity == "CRITICAL" and notifier is not None:
        notifier.notify_critical_alert(
            "Startup Security Audit CRITICAL",
            None,
            "; ".join(issues),
        )

    return report


def get_last_audit_report() -> dict[str, Any]:
    """Return the most recent startup audit report, running one if absent."""
    if _LAST_AUDIT_REPORT is None:
        return run_startup_audit()
    return _LAST_AUDIT_REPORT
