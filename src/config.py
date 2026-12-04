"""
Global Configuration & Double-Lock Live Safety — Multi-Agent Trading Bot
========================================================================
All credentials, risk limits, and feature flags are loaded strictly from
environment variables via ``os.getenv()``.
"""

import json
import os
from typing import Any

from dotenv import load_dotenv

load_dotenv()


def round_price(value: float | None) -> float:
    """Round an asset price adaptively to preserve sub-cent crypto precision."""
    if value is None:
        return 0.0
    val = float(value)
    abs_val = abs(val)
    if abs_val >= 10:
        return round(val, 2)
    if abs_val >= 0.1:
        return round(val, 4)
    if abs_val >= 0.001:
        return round(val, 6)
    return round(val, 8)


def _env_str(name: str, default: str = "") -> str:
    val = os.getenv(name)
    return default if val is None else val.strip()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    cleaned = raw.strip()
    if cleaned.startswith("["):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in cleaned.split(",") if part.strip()]


DEFAULT_NSE_HOLIDAYS: list[str] = [
    "2026-01-26",
    "2026-03-03",
    "2026-03-26",
    "2026-03-31",
    "2026-04-03",
    "2026-04-14",
    "2026-05-01",
    "2026-05-28",
    "2026-06-26",
    "2026-09-14",
    "2026-10-02",
    "2026-10-20",
    "2026-11-10",
    "2026-11-24",
    "2026-12-25",
]


def _parse_holiday_set(value: Any) -> set[str]:
    if isinstance(value, (set, list, tuple)):
        return {str(item).strip() for item in value if str(item).strip()}
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return set()
        if cleaned.startswith("["):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, list):
                    return {str(item).strip() for item in parsed if str(item).strip()}
            except json.JSONDecodeError:
                pass
        return {part.strip() for part in cleaned.split(",") if part.strip()}
    return set()


# ── Credentials & Platform Secrets (Env-Only) ──────────────────
GEMINI_API_KEY = _env_str("GEMINI_API_KEY", "")
SUPABASE_URL = _env_str("SUPABASE_URL", "")
SUPABASE_KEY = _env_str("SUPABASE_KEY", "")
TELEGRAM_BOT_TOKEN = _env_str("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = _env_str("TELEGRAM_CHAT_ID", "")
BINANCE_API_KEY = _env_str("BINANCE_API_KEY", "")
BINANCE_SECRET = _env_str("BINANCE_SECRET", "") or _env_str("BINANCE_API_SECRET", "")
BINANCE_API_SECRET = BINANCE_SECRET  # Legacy alias for backward compatibility
DASHBOARD_PIN = _env_str("DASHBOARD_PIN", "")
API_AUTH_TOKEN = _env_str("API_AUTH_TOKEN", "")
CORS_ALLOWED_ORIGINS = _env_list("CORS_ALLOWED_ORIGINS", ["*"])
ENABLE_EMBEDDED_SCHEDULER = _env_str("ENABLE_EMBEDDED_SCHEDULER", "YES").upper()

# Optional legacy/data provider keys
REDDIT_CLIENT_ID = _env_str("REDDIT_CLIENT_ID", "")
REDDIT_CLIENT_SECRET = _env_str("REDDIT_CLIENT_SECRET", "")
REDDIT_USER_AGENT = _env_str("REDDIT_USER_AGENT", "TradingBot/2.0")
TWITTER_BEARER_TOKEN = _env_str("TWITTER_BEARER_TOKEN", "")

# ── Double-Lock Live Trading Guard ─────────────────────────────
TRADING_MODE = (_env_str("TRADING_MODE", "") or _env_str("EXECUTION_MODE", "PAPER")).upper()
CONFIRM_LIVE_TRADING = _env_str("CONFIRM_LIVE_TRADING", "NO").upper()
EXECUTION_MODE = TRADING_MODE  # Backward-compatible alias

_INITIAL_TRADING_MODE_ENV = os.getenv("TRADING_MODE")
_INITIAL_CONFIRM_LIVE_ENV = os.getenv("CONFIRM_LIVE_TRADING")


def reload_config() -> None:
    """Refresh configuration globals from current environment variables."""
    global GEMINI_API_KEY, SUPABASE_URL, SUPABASE_KEY
    global TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    global BINANCE_API_KEY, BINANCE_SECRET, BINANCE_API_SECRET, DASHBOARD_PIN, API_AUTH_TOKEN
    global CORS_ALLOWED_ORIGINS, ENABLE_EMBEDDED_SCHEDULER
    global TRADING_MODE, CONFIRM_LIVE_TRADING, EXECUTION_MODE
    global MAX_OPEN_POSITIONS, MAX_POSITION_SIZE_PCT, MAX_DAILY_LOSS_PCT
    global MAX_TRADES_PER_DAY, MAX_TRADES_PER_HOUR
    global MOMENTUM_SWITCH_THRESHOLD, MAX_PRICE_STALENESS_SEC
    global CRYPTO_SCAN_INTERVAL_MIN, SYMBOL_COOLDOWN_SEC, MAX_PRICE_DEVIATION_PCT
    global MIN_CONVICTION_SCORE, MIN_RISK_REWARD_RATIO, MIN_RISK_REWARD
    global MIN_REWARD_TO_FEE_RATIO, MIN_NSE_ORDER_VALUE_INR
    global ALLOW_CRYPTO_SHORT, ALLOW_NSE_SHORT, USD_INR_RATE, NSE_DP_CHARGE_INR, BINANCE_SLIPPAGE_PCT
    global NSE_TRADING_STYLE, NSE_INTRADAY_INTERVAL, NSE_INTRADAY_SQUAREOFF_IST
    global MAX_PRICE_DRIFT_PCT, NSE_CLOSE_CUTOFF_IST, NEAR_MISS_CONVICTION_BAND
    global DEFAULT_PAPER_CASH_INR, DEFAULT_PAPER_CASH_USDT
    global NSE_HOLIDAYS
    global DEFAULT_CAPITAL_INR, DEFAULT_CAPITAL_USD, MAX_RISK_PER_TRADE, MAX_DAILY_DRAWDOWN

    GEMINI_API_KEY = _env_str("GEMINI_API_KEY", "")
    SUPABASE_URL = _env_str("SUPABASE_URL", "")
    SUPABASE_KEY = _env_str("SUPABASE_KEY", "")
    TELEGRAM_BOT_TOKEN = _env_str("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID = _env_str("TELEGRAM_CHAT_ID", "")
    BINANCE_API_KEY = _env_str("BINANCE_API_KEY", "")
    BINANCE_SECRET = _env_str("BINANCE_SECRET", "") or _env_str("BINANCE_API_SECRET", "")
    BINANCE_API_SECRET = BINANCE_SECRET
    DASHBOARD_PIN = _env_str("DASHBOARD_PIN", "")
    API_AUTH_TOKEN = _env_str("API_AUTH_TOKEN", "")
    CORS_ALLOWED_ORIGINS = _env_list("CORS_ALLOWED_ORIGINS", ["*"])
    ENABLE_EMBEDDED_SCHEDULER = _env_str("ENABLE_EMBEDDED_SCHEDULER", "YES").upper()

    TRADING_MODE = (_env_str("TRADING_MODE", "") or _env_str("EXECUTION_MODE", "PAPER")).upper()
    CONFIRM_LIVE_TRADING = _env_str("CONFIRM_LIVE_TRADING", "NO").upper()
    EXECUTION_MODE = TRADING_MODE

    MAX_OPEN_POSITIONS = _env_int("MAX_OPEN_POSITIONS", 5)
    MAX_POSITION_SIZE_PCT = _env_float("MAX_POSITION_SIZE_PCT", 0.15)
    MAX_DAILY_LOSS_PCT = _env_float("MAX_DAILY_LOSS_PCT", 0.03)
    MAX_TRADES_PER_DAY = _env_int("MAX_TRADES_PER_DAY", 6)
    MAX_TRADES_PER_HOUR = _env_int("MAX_TRADES_PER_HOUR", 2)
    MOMENTUM_SWITCH_THRESHOLD = _env_float("MOMENTUM_SWITCH_THRESHOLD", 0.25)
    MAX_PRICE_STALENESS_SEC = _env_int("MAX_PRICE_STALENESS_SEC", 120)
    CRYPTO_SCAN_INTERVAL_MIN = _env_int("CRYPTO_SCAN_INTERVAL_MIN", 45)
    SYMBOL_COOLDOWN_SEC = _env_int("SYMBOL_COOLDOWN_SEC", 7200)
    MAX_PRICE_DEVIATION_PCT = _env_float("MAX_PRICE_DEVIATION_PCT", 0.35)
    MIN_CONVICTION_SCORE = _env_float("MIN_CONVICTION_SCORE", 0.30)
    MIN_RISK_REWARD_RATIO = _env_float("MIN_RISK_REWARD_RATIO", 2.0)
    MIN_RISK_REWARD = MIN_RISK_REWARD_RATIO
    MIN_REWARD_TO_FEE_RATIO = _env_float("MIN_REWARD_TO_FEE_RATIO", 5.0)
    MIN_NSE_ORDER_VALUE_INR = _env_float("MIN_NSE_ORDER_VALUE_INR", 5000.0)
    ALLOW_CRYPTO_SHORT = _env_str("ALLOW_CRYPTO_SHORT", "NO").upper()
    ALLOW_NSE_SHORT = _env_str("ALLOW_NSE_SHORT", "NO").upper()
    NSE_TRADING_STYLE = _env_str("NSE_TRADING_STYLE", "SWING").upper()
    NSE_INTRADAY_INTERVAL = _env_str("NSE_INTRADAY_INTERVAL", "15m")
    NSE_INTRADAY_SQUAREOFF_IST = _env_str("NSE_INTRADAY_SQUAREOFF_IST", "15:08")
    USD_INR_RATE = _env_float("USD_INR_RATE", 85.0)
    NSE_DP_CHARGE_INR = _env_float("NSE_DP_CHARGE_INR", 18.0)
    BINANCE_SLIPPAGE_PCT = _env_float("BINANCE_SLIPPAGE_PCT", 0.001)
    MAX_PRICE_DRIFT_PCT = _env_float("MAX_PRICE_DRIFT_PCT", 0.01)
    NSE_CLOSE_CUTOFF_IST = _env_str("NSE_CLOSE_CUTOFF_IST", "15:10")
    NEAR_MISS_CONVICTION_BAND = _env_float("NEAR_MISS_CONVICTION_BAND", 0.05)
    DEFAULT_PAPER_CASH_INR = _env_float("DEFAULT_PAPER_CASH_INR", 100_000.0)
    DEFAULT_PAPER_CASH_USDT = _env_float("DEFAULT_PAPER_CASH_USDT", 10_000.0)
    NSE_HOLIDAYS = set(DEFAULT_NSE_HOLIDAYS) | set(_env_list("NSE_HOLIDAYS", []))

    DEFAULT_CAPITAL_INR = _env_float("DEFAULT_CAPITAL_INR", 100_000.0)
    DEFAULT_CAPITAL_USD = _env_float("DEFAULT_CAPITAL_USD", 10_000.0)
    MAX_RISK_PER_TRADE = _env_float("MAX_RISK_PER_TRADE", 0.02)
    MAX_DAILY_DRAWDOWN = MAX_DAILY_LOSS_PCT


def get_trading_mode() -> str:
    """Return active trading mode ('PAPER' or 'LIVE'), respecting env overrides."""
    env_mode = os.getenv("TRADING_MODE")
    if env_mode is not None and env_mode != _INITIAL_TRADING_MODE_ENV:
        return env_mode.strip().upper()
    return TRADING_MODE.strip().upper()


def is_live_trading_enabled() -> bool:
    """
    Double-Lock Live Guard.
    Live execution is strictly blocked unless BOTH:
      1. TRADING_MODE == 'LIVE'
      2. CONFIRM_LIVE_TRADING == 'YES'
    """
    env_mode = os.getenv("TRADING_MODE")
    env_confirm = os.getenv("CONFIRM_LIVE_TRADING")

    mode = (
        env_mode.strip().upper()
        if (env_mode is not None and env_mode != _INITIAL_TRADING_MODE_ENV)
        else TRADING_MODE.strip().upper()
    )
    confirm = (
        env_confirm.strip().upper()
        if (env_confirm is not None and env_confirm != _INITIAL_CONFIRM_LIVE_ENV)
        else CONFIRM_LIVE_TRADING.strip().upper()
    )
    return mode == "LIVE" and confirm == "YES"


# ── Deterministic Risk & Guard Limits ──────────────────────────
MAX_OPEN_POSITIONS = _env_int("MAX_OPEN_POSITIONS", 5)
MAX_POSITION_SIZE_PCT = _env_float("MAX_POSITION_SIZE_PCT", 0.15)
MAX_DAILY_LOSS_PCT = _env_float("MAX_DAILY_LOSS_PCT", 0.03)
MAX_TRADES_PER_DAY = _env_int("MAX_TRADES_PER_DAY", 6)
MAX_TRADES_PER_HOUR = _env_int("MAX_TRADES_PER_HOUR", 2)
MOMENTUM_SWITCH_THRESHOLD = _env_float("MOMENTUM_SWITCH_THRESHOLD", 0.25)
MAX_PRICE_STALENESS_SEC = _env_int("MAX_PRICE_STALENESS_SEC", 120)
CRYPTO_SCAN_INTERVAL_MIN = _env_int("CRYPTO_SCAN_INTERVAL_MIN", 45)
SYMBOL_COOLDOWN_SEC = _env_int("SYMBOL_COOLDOWN_SEC", 7200)
MAX_PRICE_DEVIATION_PCT = _env_float("MAX_PRICE_DEVIATION_PCT", 0.35)
CONSECUTIVE_ERROR_LIMIT = 3

# ── Institutional Conviction, Fee & Market-Hours Gates ─────────
MIN_CONVICTION_SCORE = _env_float("MIN_CONVICTION_SCORE", 0.30)
MIN_RISK_REWARD_RATIO = _env_float("MIN_RISK_REWARD_RATIO", 2.0)
MIN_REWARD_TO_FEE_RATIO = _env_float("MIN_REWARD_TO_FEE_RATIO", 5.0)
MIN_NSE_ORDER_VALUE_INR = _env_float("MIN_NSE_ORDER_VALUE_INR", 5000.0)
ALLOW_CRYPTO_SHORT = _env_str("ALLOW_CRYPTO_SHORT", "NO").upper()
ALLOW_NSE_SHORT = _env_str("ALLOW_NSE_SHORT", "NO").upper()
NSE_TRADING_STYLE = _env_str("NSE_TRADING_STYLE", "SWING").upper()
NSE_INTRADAY_INTERVAL = _env_str("NSE_INTRADAY_INTERVAL", "15m")
NSE_INTRADAY_SQUAREOFF_IST = _env_str("NSE_INTRADAY_SQUAREOFF_IST", "15:08")
USD_INR_RATE = _env_float("USD_INR_RATE", 85.0)
MAX_PRICE_DRIFT_PCT = _env_float("MAX_PRICE_DRIFT_PCT", 0.01)
NSE_CLOSE_CUTOFF_IST = _env_str("NSE_CLOSE_CUTOFF_IST", "15:10")
NEAR_MISS_CONVICTION_BAND = _env_float("NEAR_MISS_CONVICTION_BAND", 0.05)
DEFAULT_PAPER_CASH_INR = _env_float("DEFAULT_PAPER_CASH_INR", 100_000.0)
DEFAULT_PAPER_CASH_USDT = _env_float("DEFAULT_PAPER_CASH_USDT", 10_000.0)
NSE_HOLIDAYS: set[str] = set(DEFAULT_NSE_HOLIDAYS) | set(_env_list("NSE_HOLIDAYS", []))


def is_crypto_short_enabled() -> bool:
    """Return True only when spot-shorting / futures shorting is explicitly enabled."""
    val: Any = ALLOW_CRYPTO_SHORT
    if isinstance(val, bool):
        return val
    return str(val).strip().upper() in ("YES", "TRUE", "1")


def is_nse_short_enabled() -> bool:
    """Return True only when NSE intraday short-selling is explicitly enabled."""
    if NSE_TRADING_STYLE != "INTRADAY":
        return False
    val: Any = ALLOW_NSE_SHORT
    if isinstance(val, bool):
        return val
    return str(val).strip().upper() in ("YES", "TRUE", "1")


def is_nse_intraday_enabled() -> bool:
    """Return True when NSE equities run in Intraday MIS mode (5m/15m + auto-square-off)."""
    return str(NSE_TRADING_STYLE).strip().upper() == "INTRADAY"


def get_nse_holidays() -> set[str]:
    """Return merged set of YYYY-MM-DD NSE holiday dates from defaults and env/config."""
    configured = _parse_holiday_set(NSE_HOLIDAYS)
    env_extra = _parse_holiday_set(os.getenv("NSE_HOLIDAYS", ""))
    return configured | env_extra


# ── Capital & Legacy Risk Parameters ───────────────────────────
DEFAULT_CAPITAL_INR = _env_float("DEFAULT_CAPITAL_INR", 100_000.0)
DEFAULT_CAPITAL_USD = _env_float("DEFAULT_CAPITAL_USD", 10_000.0)
DEFAULT_PAPER_CASH = _env_float("DEFAULT_PAPER_CASH", 10_000.0)
MAX_RISK_PER_TRADE = _env_float("MAX_RISK_PER_TRADE", 0.02)
MIN_RISK_REWARD = MIN_RISK_REWARD_RATIO
MAX_DAILY_DRAWDOWN = MAX_DAILY_LOSS_PCT

# ── Paper Fee Schedules ────────────────────────────────────────
BINANCE_SPOT_FEE_PCT = 0.001  # 0.1% per side
BINANCE_SLIPPAGE_PCT = _env_float("BINANCE_SLIPPAGE_PCT", 0.001)  # 0.1% slippage buffer
NSE_DP_CHARGE_INR = _env_float("NSE_DP_CHARGE_INR", 18.0)  # Flat DP sell charge in INR

# ── Technical Indicator Periods (Agent 1) ──────────────────────
RSI_PERIOD = 14
SMA_SHORT = 20
SMA_MEDIUM = 50
SMA_LONG = 200
ATR_PERIOD = 14
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
BOLLINGER_PERIOD = 20
BOLLINGER_STD = 2

# ── Sentiment Thresholds (Agent 2) ─────────────────────────────
SENTIMENT_BULLISH_THRESHOLD = 60
SENTIMENT_BEARISH_THRESHOLD = 40

SENTIMENT_WEIGHTS = {
    "news": 0.30,
    "reddit": 0.20,
    "twitter": 0.15,
    "stocktwits": 0.10,
    "tradingview": 0.10,
    "fear_greed": 0.10,
    "community": 0.05,
}

# ── Fundamental Analysis Thresholds (Agent 5) ──────────────────
FUNDAMENTAL_PE_MAX = 30.0
FUNDAMENTAL_DEBT_EQUITY_MAX = 1.5
FUNDAMENTAL_REVENUE_GROWTH_MIN = 0.05

# ── Strategy Playbook Thresholds (Agent 3) ─────────────────────
MOMENTUM_RSI_CEILING = 70
REVERSION_RSI_FLOOR = 30
DEFAULT_SL_PERCENT = 0.05
DEFAULT_TP_PERCENT = 0.10

# ── Screener Settings ──────────────────────────────────────────
SCREENER_TOP_N = 5
SCREENER_MIN_VOLUME_RATIO = 1.2
SCREENER_MIN_MOVE_PCT = 0.5

# ── Default Watchlists (50 Indian Stocks + 50 Crypto Coins) ────
INDIAN_WATCHLIST = [
    "RELIANCE.NS",
    "TCS.NS",
    "HDFCBANK.NS",
    "INFY.NS",
    "ICICIBANK.NS",
    "SBIN.NS",
    "BHARTIARTL.NS",
    "ITC.NS",
    "LT.NS",
    "KOTAKBANK.NS",
    "AXISBANK.NS",
    "MARUTI.NS",
    "HINDUNILVR.NS",
    "ASIANPAINT.NS",
    "BAJFINANCE.NS",
    "TATAMOTORS.NS",
    "SUNPHARMA.NS",
    "TITAN.NS",
    "ULTRACEMCO.NS",
    "WIPRO.NS",
    "HCLTECH.NS",
    "NTPC.NS",
    "POWERGRID.NS",
    "ONGC.NS",
    "COALINDIA.NS",
    "BAJAJFINSV.NS",
    "INDUSINDBK.NS",
    "BANKBARODA.NS",
    "PNB.NS",
    "SBILIFE.NS",
    "TATASTEEL.NS",
    "JSWSTEEL.NS",
    "HINDALCO.NS",
    "M&M.NS",
    "HEROMOTOCO.NS",
    "TECHM.NS",
    "LTIM.NS",
    "PERSISTENT.NS",
    "COFORGE.NS",
    "MPHASIS.NS",
    "DRREDDY.NS",
    "CIPLA.NS",
    "DIVISLAB.NS",
    "APOLLOHOSP.NS",
    "MAXHEALTH.NS",
    "NESTLEIND.NS",
    "BRITANNIA.NS",
    "DABUR.NS",
    "GODREJCP.NS",
    "TATACONSUM.NS",
]

CRYPTO_WATCHLIST = [
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "XRP/USDT",
    "BNB/USDT",
    "ADA/USDT",
    "AVAX/USDT",
    "DOGE/USDT",
    "LINK/USDT",
    "DOT/USDT",
    "MATIC/USDT",
    "NEAR/USDT",
    "ATOM/USDT",
    "SUI/USDT",
    "APT/USDT",
    "SEI/USDT",
    "TIA/USDT",
    "INJ/USDT",
    "FTM/USDT",
    "ALGO/USDT",
    "UNI/USDT",
    "AAVE/USDT",
    "MKR/USDT",
    "CRV/USDT",
    "SUSHI/USDT",
    "COMP/USDT",
    "SNX/USDT",
    "DYDX/USDT",
    "1INCH/USDT",
    "LDO/USDT",
    "FET/USDT",
    "RENDER/USDT",
    "TAO/USDT",
    "ARKM/USDT",
    "AKT/USDT",
    "IMX/USDT",
    "GALA/USDT",
    "AXS/USDT",
    "SAND/USDT",
    "MANA/USDT",
    "SHIB/USDT",
    "PEPE/USDT",
    "WIF/USDT",
    "BONK/USDT",
    "FLOKI/USDT",
    "FIL/USDT",
    "AR/USDT",
    "GRT/USDT",
    "PYTH/USDT",
    "TRX/USDT",
]

# ── News Sources for Sentiment (Agent 2) ──────────────────────
NEWS_RSS_FEEDS = {
    "moneycontrol": "https://www.moneycontrol.com/rss/latestnews.xml",
    "economic_times_markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "livemint_markets": "https://www.livemint.com/rss/markets",
    "cryptopanic": "https://cryptopanic.com/news/rss/",
}
