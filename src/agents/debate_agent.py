"""
Agent 6: Bull vs Bear Debate
============================
Simulates two analysts arguing for and against a trade based on all compiled data.
A Judge then weighs the arguments to finalize the trade decision.
Uses Google Gemini API with multi-model fallback and direct REST backup.
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request

from src import config

try:
    from google import genai
    GENAI_SDK_AVAILABLE = True
except ImportError:
    genai = None
    GENAI_SDK_AVAILABLE = False

# Verified active free-tier Gemini models (no 404/deprecated aliases)
GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

_DEBATE_CACHE_LOCK = threading.Lock()
_DEBATE_CACHE: dict[str, tuple[float, dict]] = {}
_DEBATE_CACHE_TTL_SEC = 900  # 15-min per-symbol cache avoids burning quota on rapid re-scans


def _format_context(tech_data, sent_data, strat_data, fund_data):
    """Formats all agent data into a readable string for the LLM."""
    tech_data = tech_data or {}
    sent_data = sent_data or {}
    strat_data = strat_data or {}
    fund_data = fund_data or {}
    indicators = tech_data.get('indicators', {}) if isinstance(tech_data, dict) else {}
    rsi_val = indicators.get('rsi_14', 'N/A')
    macd_val = indicators.get('macd_histogram', 'N/A')
    strat_conf = float(strat_data.get('confidence') or 0)

    return f"""
    --- Technicals (Agent 1) ---
    Trend: {tech_data.get('trend', 'N/A')}
    RSI: {rsi_val}
    MACD Hist: {macd_val}

    --- Fundamentals (Agent 5) ---
    Label: {fund_data.get('label', 'N/A')}
    Score: {fund_data.get('score', 'N/A')}
    Reasoning: {fund_data.get('reasoning', 'N/A')}

    --- Sentiment (Agent 2) ---
    Label: {sent_data.get('sentiment_label', 'N/A')}
    Score: {sent_data.get('sentiment_score', 'N/A')}/100
    Summary: {sent_data.get('narrative_summary', 'N/A')}

    --- Strategy Confluence (Agent 3) ---
    Action Proposed: {strat_data.get('action', 'N/A')} (Confidence: {strat_conf:.0%})
    Confluence: BUY={strat_data.get('confluence_buy', 0)} | SELL={strat_data.get('confluence_sell', 0)}
    Reasoning: {strat_data.get('reasoning', 'N/A')}
    """


def _call_gemini_rest(prompt: str, api_key: str) -> tuple[str, str]:
    """Direct HTTP fallback to Google Generative Language REST API."""
    last_err = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and "text" in parts[0]:
                        return parts[0]["text"], model
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            last_err = f"{model} HTTP {e.code}: {err_body[:120]}"
            continue
        except Exception as e:
            last_err = f"{model} error: {e}"
            continue

    raise RuntimeError(f"All Gemini models failed via REST. Last error: {last_err}")


def _call_gemini(prompt: str, api_key: str) -> tuple[str, str]:
    """Call Gemini via SDK with single-pass fallback (never double-hammers on 429)."""
    if GENAI_SDK_AVAILABLE and genai is not None:
        client = genai.Client(api_key=api_key)
        last_err: Exception | None = None
        for model_name in GEMINI_MODELS:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                text = getattr(response, "text", None) if response else None
                if text:
                    return str(text), model_name
            except Exception as exc:
                last_err = exc
                err_msg = str(exc)
                if "503" in err_msg or "UNAVAILABLE" in err_msg:
                    time.sleep(1.0)
                continue
        raise RuntimeError(f"Gemini SDK failed across models: {last_err}")

    return _call_gemini_rest(prompt, api_key)


def _strip_md(text: str) -> str:
    text = re.sub(r"[*`]+", "", text)
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)
    return text.strip()


def debate(symbol: str, tech_data: dict, sent_data: dict, strat_data: dict, fund_data: dict) -> dict:
    """
    Runs the Bull vs Bear debate with quota-saving filters and 15-min symbol cache.
    """
    print(f"\n⚖️ Agent 6: Commencing Bull vs Bear Debate for {symbol}...")
    strat_data = strat_data or {}

    if not config.GEMINI_API_KEY:
        print("   ⚠️ Gemini API key not found. Skipping debate.")
        return {
            "bull_case": "N/A (Missing GEMINI_API_KEY)",
            "bear_case": "N/A (Missing GEMINI_API_KEY)",
            "judge_decision": strat_data.get("action", "HOLD"),
            "judge_reasoning": "Debate skipped due to missing API key.",
            "final_action": strat_data.get("action", "HOLD"),
            "final_confidence": float(strat_data.get("confidence") or 0),
            "model_used": "Fallback",
        }

    # Skip burning free-tier Gemini quota on flat zero-confluence HOLD setups
    strat_action = str(strat_data.get("action", "HOLD")).upper()
    strat_conf = float(strat_data.get("confidence") or 0.0)
    buy_cnt = int(strat_data.get("confluence_buy", 0) or 0)
    sell_cnt = int(strat_data.get("confluence_sell", 0) or 0)
    if strat_action == "HOLD" and strat_conf < 0.15 and max(buy_cnt, sell_cnt) < 2:
        reason_txt = str(strat_data.get("reasoning", "No strategy confluence."))
        return {
            "bull_case": "Insufficient bullish strategy confluence to justify capital allocation.",
            "bear_case": "Insufficient bearish conviction; market lacks clear directional breakout.",
            "judge_decision": f"Standing down (HOLD): {reason_txt}",
            "judge_reasoning": reason_txt,
            "final_action": "HOLD",
            "final_confidence": 0.0,
            "model_used": "QuotaGuard-Skip",
        }

    cache_key = f"{symbol}:{strat_action}:{buy_cnt}:{sell_cnt}"
    now_mono = time.monotonic()
    with _DEBATE_CACHE_LOCK:
        cached = _DEBATE_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _DEBATE_CACHE_TTL_SEC:
            return dict(cached[1])

    context = _format_context(tech_data, sent_data, strat_data, fund_data)

    prompt = f"""
    You are an elite, gritty Wall Street trading desk evaluating a potential trade for {symbol}.
    Forget the robotic corporate speak — talk like real, battle-tested traders who have skin in the game.
    Use trading floor slang (e.g., "catching a falling knife", "bull trap",
    "fading the retail crowd", "smart money", "liquidity grab", "bagholder").

    Data context for {symbol}:
    {context}

    Generate your response EXACTLY in this format:

    BULL CASE:
    (Write 2-3 sentences from the perspective of an aggressive, hyper-bullish trader
    arguing WHY we must buy this immediately. Sound incredibly convicted and use slang.)

    BEAR CASE:
    (Write 2-3 sentences from the perspective of a cynical, heavily-short bear
    arguing WHY this is a terrible idea and will crash. Sound ruthless and skeptical.)

    JUDGE:
    (Write 2-3 sentences as the veteran Desk Manager breaking up the argument.
    Weigh the risks, cut the BS, and make a final call to BUY, SELL, or HOLD
    based purely on the data. Sound authoritative, experienced, and decisive.)

    FINAL_ACTION: (BUY, SELL, or HOLD)
    FINAL_CONFIDENCE: (0.0 to 1.0)
    """

    try:
        raw_text, model_used = _call_gemini(prompt, config.GEMINI_API_KEY)
        clean_text = _strip_md(raw_text)

        bull_m = re.search(r"BULL\s+CASE:\s*(.*?)(?=BEAR\s+CASE:|$)", clean_text, re.DOTALL | re.IGNORECASE)
        bear_m = re.search(r"BEAR\s+CASE:\s*(.*?)(?=JUDGE:|$)", clean_text, re.DOTALL | re.IGNORECASE)
        judge_m = re.search(r"JUDGE:\s*(.*?)(?=FINAL[\s_]*ACTION:|$)", clean_text, re.DOTALL | re.IGNORECASE)
        action_m = re.search(r"FINAL[\s_]*ACTION:\s*(BUY|SELL|HOLD)", clean_text, re.IGNORECASE)
        conf_m = re.search(r"FINAL[\s_]*CONFIDENCE:\s*([0-9]+(?:\.[0-9]+)?)", clean_text, re.IGNORECASE)

        bull = bull_m.group(1).strip() if bull_m else "N/A"
        bear = bear_m.group(1).strip() if bear_m else "N/A"
        judge = judge_m.group(1).strip() if judge_m else "N/A"
        final_action = action_m.group(1).upper() if action_m else strat_data.get("action", "HOLD")

        try:
            final_conf = float(conf_m.group(1)) if conf_m else float(strat_data.get("confidence") or 0)
            final_conf = max(0.0, min(1.0, final_conf))
        except Exception:
            final_conf = float(strat_data.get("confidence") or 0)

        print(f"   🐂 Bull: {bull[:80]}...")
        print(f"   🐻 Bear: {bear[:80]}...")
        print(f"   🏛️ Judge: {judge[:80]}...")
        print(f"   ✅ Final Action: {final_action} (Conf: {final_conf}, Model: {model_used})")

        result = {
            "bull_case": bull,
            "bear_case": bear,
            "judge_decision": judge,
            "judge_reasoning": judge,
            "final_action": final_action,
            "final_confidence": final_conf,
            "model_used": model_used,
        }
        with _DEBATE_CACHE_LOCK:
            _DEBATE_CACHE[cache_key] = (time.monotonic(), dict(result))
        return result

    except Exception as e:
        print(f"   ❌ Debate Error: {e}")
        return {
            "bull_case": "Error",
            "bear_case": "Error",
            "judge_decision": "Error",
            "judge_reasoning": str(e),
            "final_action": strat_data.get("action", "HOLD"),
            "final_confidence": float(strat_data.get("confidence") or 0),
            "model_used": "Fallback",
        }
