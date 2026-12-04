"""
Agent 6: Bull vs Bear Debate
============================
Simulates two analysts arguing for and against a trade based on all compiled data.
A Judge then weighs the arguments to finalize the trade decision.
Uses Google Gemini API with multi-model fallback and direct REST backup.
"""

from collections import OrderedDict
import json
import re
import threading
import time
import urllib.error
import urllib.request

from src import config

try:
    from google import genai
    from google.genai import types as genai_types
    GENAI_SDK_AVAILABLE = True
except ImportError:
    genai = None
    genai_types = None
    GENAI_SDK_AVAILABLE = False

# Verified active free-tier Gemini models (no 404/deprecated aliases)
GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

_DEBATE_CACHE_LOCK = threading.Lock()
_DEBATE_CACHE: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_DEBATE_CACHE_TTL_SEC = 900  # 15-min per-symbol cache avoids burning quota on rapid re-scans
_DEBATE_CACHE_MAX_SIZE = 128


def _format_context(tech_data, sent_data, strat_data, fund_data, ml_data=None, opt_data=None):
    """Formats all agent data into a readable string for the LLM."""
    tech_data = tech_data or {}
    sent_data = sent_data or {}
    strat_data = strat_data or {}
    fund_data = fund_data or {}
    ml_data = ml_data or {}
    opt_data = opt_data or {}
    indicators = tech_data.get('indicators', {}) if isinstance(tech_data, dict) else {}
    rsi_val = indicators.get('rsi_14', 'N/A')
    macd_val = indicators.get('macd_histogram', 'N/A')
    strat_conf = float(strat_data.get('confidence') or 0)
    ml_conf = float(ml_data.get('confidence') or 0)

    return f"""
    --- Technicals (Agent 1) ---
    Trend: {tech_data.get('trend', 'N/A')} | Signal: {tech_data.get('signal', 'N/A')}
    RSI: {rsi_val}
    MACD Hist: {macd_val}

    --- Fundamentals (Agent 5) ---
    Label: {fund_data.get('label', 'N/A')} ({fund_data.get('recommendation', 'N/A')})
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

    --- ML Forecast (Agent 7) & Optimizer (Agent 8) ---
    ML Prediction: {ml_data.get('action', 'N/A')} (Conf: {ml_conf:.0%}, Bull: {ml_data.get('prob_bull', 'N/A')}, Bear: {ml_data.get('prob_bear', 'N/A')})
    Optimizer: Tested={opt_data.get('total_tested', 'N/A')}, Pruned={opt_data.get('pruned', 'N/A')}, Active={opt_data.get('active_alpha_strategies', 'N/A')}
    """


def _retry_delay(err: Exception, attempt: int) -> float:
    headers = getattr(err, "headers", None)
    if headers is not None:
        raw_ra = headers.get("Retry-After")
        if raw_ra:
            try:
                return max(0.2, min(3.0, float(raw_ra)))
            except ValueError:
                pass
    return min(3.0, 0.8 * (2 ** attempt))


def _call_gemini_rest(prompt: str, api_key: str) -> tuple[str, str]:
    """Direct HTTP fallback to Google Generative Language REST API."""
    last_err = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }).encode("utf-8")
        for attempt in range(2):
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=12.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts and "text" in parts[0]:
                            return parts[0]["text"], model
                    break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")
                last_err = f"{model} HTTP {e.code}: {err_body[:120]}"
                if e.code in (429, 503) and attempt == 0:
                    time.sleep(_retry_delay(e, attempt))
                    continue
                break
            except Exception as e:
                last_err = f"{model} error: {e}"
                break

    raise RuntimeError(f"All Gemini models failed via REST. Last error: {last_err}")


def _call_gemini(prompt: str, api_key: str) -> tuple[str, str]:
    """Call Gemini via SDK with HTTP timeout, JSON output config, and bounded backoff."""
    if GENAI_SDK_AVAILABLE and genai is not None:
        client_kwargs = {"api_key": api_key}
        if genai_types is not None and hasattr(genai_types, "HttpOptions"):
            try:
                client_kwargs["http_options"] = genai_types.HttpOptions(timeout=15000)
            except Exception:
                pass
        try:
            client = genai.Client(**client_kwargs)
        except TypeError:
            client = genai.Client(api_key=api_key)

        gen_config = None
        if genai_types is not None and hasattr(genai_types, "GenerateContentConfig"):
            try:
                gen_config = genai_types.GenerateContentConfig(response_mime_type="application/json")
            except Exception:
                gen_config = None

        last_err: Exception | None = None
        for model_name in GEMINI_MODELS:
            for attempt in range(2):
                try:
                    call_kwargs = {"model": model_name, "contents": prompt}
                    if gen_config is not None:
                        call_kwargs["config"] = gen_config
                    try:
                        response = client.models.generate_content(**call_kwargs)
                    except TypeError:
                        response = client.models.generate_content(model=model_name, contents=prompt)
                    text = getattr(response, "text", None) if response else None
                    if text:
                        return str(text), model_name
                    break
                except Exception as exc:
                    last_err = exc
                    err_msg = str(exc).upper()
                    if ("429" in err_msg or "503" in err_msg or "RESOURCE_EXHAUSTED" in err_msg or "UNAVAILABLE" in err_msg) and attempt == 0:
                        time.sleep(_retry_delay(exc, attempt))
                        continue
                    break
        raise RuntimeError(f"Gemini SDK failed across models: {last_err}")

    return _call_gemini_rest(prompt, api_key)


def _strip_md(text: str) -> str:
    text = re.sub(r"[*`]+", "", text)
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)
    return text.strip()


def _parse_debate_response(raw_text: str) -> tuple[str, str, str, str, float] | None:
    """Parse structured JSON Gemini output first; fall back to labeled plain text."""
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            bull = _strip_md(str(obj.get("bull_case") or "")).strip()
            bear = _strip_md(str(obj.get("bear_case") or "")).strip()
            judge = _strip_md(str(obj.get("judge_decision") or obj.get("judge") or "")).strip()
            act = str(obj.get("final_action", "")).strip().upper()
            if bull and bear and judge and act in ("BUY", "SELL", "HOLD"):
                conf_val = float(obj.get("final_confidence", 0.5))
                return bull, bear, judge, act, max(0.0, min(1.0, conf_val))
    except Exception:
        pass

    clean_text = _strip_md(raw_text)
    bull_m = re.search(r"BULL\s+CASE:\s*(.*?)(?=BEAR\s+CASE:|$)", clean_text, re.DOTALL | re.IGNORECASE)
    bear_m = re.search(r"BEAR\s+CASE:\s*(.*?)(?=JUDGE:|$)", clean_text, re.DOTALL | re.IGNORECASE)
    judge_m = re.search(r"JUDGE:\s*(.*?)(?=FINAL[\s_]*ACTION:|$)", clean_text, re.DOTALL | re.IGNORECASE)
    action_m = re.search(r"FINAL[\s_]*ACTION:\s*(BUY|SELL|HOLD)", clean_text, re.IGNORECASE)
    conf_m = re.search(r"FINAL[\s_]*CONFIDENCE:\s*([0-9]+(?:\.[0-9]+)?)", clean_text, re.IGNORECASE)

    if not (bull_m and bear_m and judge_m and action_m):
        return None
    try:
        final_conf = max(0.0, min(1.0, float(conf_m.group(1)) if conf_m else 0.5))
    except Exception:
        final_conf = 0.5
    return (
        bull_m.group(1).strip(),
        bear_m.group(1).strip(),
        judge_m.group(1).strip(),
        action_m.group(1).upper(),
        final_conf,
    )


def debate(
    symbol: str,
    tech_data: dict,
    sent_data: dict,
    strat_data: dict,
    fund_data: dict,
    ml_data: dict | None = None,
    opt_data: dict | None = None,
) -> dict:
    """
    Runs the Bull vs Bear debate with quota-saving filters and bounded 15-min cache.
    Abstains on missing API key / errors instead of duplicating Strategy votes.
    """
    print(f"\n⚖️ Agent 6: Commencing Bull vs Bear Debate for {symbol}...")
    strat_data = strat_data or {}

    if not config.GEMINI_API_KEY:
        print("   ⚠️ Gemini API key not found. Abstaining.")
        return {
            "bull_case": "N/A (Missing GEMINI_API_KEY)",
            "bear_case": "N/A (Missing GEMINI_API_KEY)",
            "judge_decision": "ABSTAIN",
            "judge_reasoning": "Debate skipped due to missing API key.",
            "final_action": "ABSTAIN",
            "final_confidence": 0.0,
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

    indicators = (tech_data or {}).get("indicators", {}) if isinstance(tech_data, dict) else {}
    rsi_bucket = int(round(float(indicators.get("rsi_14") or 50.0) / 5.0) * 5)
    sent_label = str((sent_data or {}).get("sentiment_label", "NEUTRAL"))
    ml_action = str((ml_data or {}).get("action", "HOLD"))
    cache_key = f"{symbol}:{strat_action}:{buy_cnt}:{sell_cnt}:rsi{rsi_bucket}:{sent_label}:{ml_action}"
    now_mono = time.monotonic()
    with _DEBATE_CACHE_LOCK:
        expired = [k for k, (ts, _) in _DEBATE_CACHE.items() if (now_mono - ts) >= _DEBATE_CACHE_TTL_SEC]
        for k in expired:
            del _DEBATE_CACHE[k]
        cached = _DEBATE_CACHE.get(cache_key)
        if cached:
            _DEBATE_CACHE.move_to_end(cache_key)
            return dict(cached[1])

    context = _format_context(tech_data, sent_data, strat_data, fund_data, ml_data=ml_data, opt_data=opt_data)

    prompt = f"""
    You are an elite, gritty Wall Street trading desk evaluating a potential trade for {symbol}.
    Forget robotic corporate speak — talk like battle-tested traders using trading floor language.

    Data context for {symbol}:
    {context}

    Respond strictly as valid JSON matching this schema:
    {{
      "bull_case": "2-3 sentences arguing aggressively why to BUY.",
      "bear_case": "2-3 sentences arguing skeptically why this could fail or crash.",
      "judge_decision": "2-3 sentences as Desk Manager weighing the evidence.",
      "final_action": "BUY" | "SELL" | "HOLD",
      "final_confidence": 0.0
    }}
    """

    try:
        raw_text, model_used = _call_gemini(prompt, config.GEMINI_API_KEY)
        parsed = _parse_debate_response(raw_text)
        if parsed is None:
            raise ValueError("Unparseable LLM debate output")
        bull, bear, judge, final_action, final_conf = parsed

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
            _DEBATE_CACHE.move_to_end(cache_key)
            while len(_DEBATE_CACHE) > _DEBATE_CACHE_MAX_SIZE:
                _DEBATE_CACHE.popitem(last=False)
        return result

    except Exception as e:
        print(f"   ❌ Debate Error (abstaining): {e}")
        return {
            "bull_case": "Unavailable (Debate API error)",
            "bear_case": "Unavailable (Debate API error)",
            "judge_decision": "ABSTAIN",
            "judge_reasoning": str(e),
            "final_action": "ABSTAIN",
            "final_confidence": 0.0,
            "model_used": "Fallback",
        }
