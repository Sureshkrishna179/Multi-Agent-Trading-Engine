"""
Agent 7: Machine Learning Brain (XGBoost — Hybrid Inference)
=============================================================
Production-grade ML agent with two operating modes:

  Mode A (Fast): Loads a pre-trained .joblib model and runs inference
                 in ~5ms per ticker. Zero training overhead.

  Mode B (Fallback): If no pre-trained model exists, trains XGBoost
                     on-the-fly from the supplied DataFrame (backward
                     compatible with v1 behavior).

Pre-train models offline via: python scripts/train_models.py
"""

import json
import os
import time

import numpy as np
import pandas as pd

try:
    import ta.momentum
    import ta.trend
    import ta.volatility
    import xgboost as xgb
    ML_AVAILABLE = True
except ImportError:
    ta = None
    xgb = None
    ML_AVAILABLE = False

try:
    import joblib
    JOBLIB_AVAILABLE = True
except ImportError:
    joblib = None
    JOBLIB_AVAILABLE = False

CACHE_DIR = ".cache/ml"
MODEL_DIR = ".models"
CACHE_TTL = 1800  # Cache prediction for 30 minutes per symbol
CONFIDENCE_THRESHOLD = 0.70  # 70% minimum for BUY/SELL signal

# Scale-invariant feature columns used identically in training and inference (zero train-serve skew)
FEATURE_COLS = [
    "rsi_14",
    "macd_pct",
    "macd_sig_pct",
    "macd_hist_pct",
    "bb_width_pct",
    "bb_pctb",
    "atr_pct",
    "atr_ratio",
    "price_vs_sma20_pct",
    "price_vs_sma50_pct",
    "sma20_vs_sma50_pct",
    "vol_delta_pct",
    "vol_sma_ratio",
    "close_pct_1d",
    "close_pct_5d",
]


def _get_cache_file(symbol: str) -> str:
    clean_sym = symbol.replace(":", "_").replace("/", "_").replace(".", "_")
    return os.path.join(CACHE_DIR, f"{clean_sym}.json")


def _get_model_file(symbol: str) -> str:
    clean_sym = symbol.replace(":", "_").replace("/", "_").replace(".", "_")
    return os.path.join(MODEL_DIR, f"{clean_sym}.joblib")


def _get_universal_model_file() -> str:
    return os.path.join(MODEL_DIR, "universal_model.joblib")


def _load_cache(symbol: str) -> dict | None:
    filepath = _get_cache_file(symbol)
    if os.path.exists(filepath):
        try:
            with open(filepath, "r") as f:
                data = json.load(f)
            if data.get("schema_v") == 2 and time.time() - data.get("timestamp", 0) < CACHE_TTL:
                return data.get("result")
        except Exception:
            pass
    return None


def _save_cache(symbol: str, result: dict):
    os.makedirs(CACHE_DIR, exist_ok=True)
    filepath = _get_cache_file(symbol)
    try:
        with open(filepath, "w") as f:
            json.dump({"schema_v": 2, "timestamp": time.time(), "result": result}, f, indent=2)
    except Exception as e:
        print(f"   ⚠️ Could not save ML cache for {symbol}: {e}")


def extract_features(df: pd.DataFrame, for_training: bool = False) -> pd.DataFrame:
    """
    Scale-invariant feature engineering with 15 normalized indicators.
    Shared by both offline training (`scripts/train_models.py`) and live inference.
    When `for_training=True`, future target rows lacking the next candle are dropped.
    """
    if df is None or len(df) < 50 or ta is None:
        return df

    df_feat = df.copy()

    try:
        close = df_feat["close"].astype(float)
        safe_close = np.where(close > 0, close, np.nan)

        # ── Core Oscillators & Normalized MACD ──
        df_feat["rsi_14"] = ta.momentum.rsi(close, window=14)
        macd_val = ta.trend.macd(close)
        macd_sig = ta.trend.macd_signal(close)
        macd_hist = ta.trend.macd_diff(close)
        df_feat["macd_pct"] = (macd_val / safe_close) * 100.0
        df_feat["macd_sig_pct"] = (macd_sig / safe_close) * 100.0
        df_feat["macd_hist_pct"] = (macd_hist / safe_close) * 100.0

        # ── Bollinger Bands Width & %B ──
        bb_high = ta.volatility.bollinger_hband(close)
        bb_low = ta.volatility.bollinger_lband(close)
        bb_range = bb_high - bb_low
        df_feat["bb_width_pct"] = (bb_range / safe_close) * 100.0
        df_feat["bb_pctb"] = np.where(
            bb_range > 0,
            (close - bb_low) / bb_range,
            0.5,
        )

        # ── Volatility Ratios ──
        atr_val = ta.volatility.average_true_range(
            df_feat["high"].astype(float),
            df_feat["low"].astype(float),
            close,
        )
        df_feat["atr_pct"] = (atr_val / safe_close) * 100.0
        atr_mean = atr_val.rolling(20).mean()
        df_feat["atr_ratio"] = np.where(atr_mean > 0, atr_val / atr_mean, 1.0)

        # ── Scale-Free Moving Average Spreads ──
        sma_20 = ta.trend.sma_indicator(close, window=20)
        sma_50 = ta.trend.sma_indicator(close, window=50)
        df_feat["price_vs_sma20_pct"] = np.where(sma_20 > 0, ((close - sma_20) / sma_20) * 100.0, 0.0)
        df_feat["price_vs_sma50_pct"] = np.where(sma_50 > 0, ((close - sma_50) / sma_50) * 100.0, 0.0)
        df_feat["sma20_vs_sma50_pct"] = np.where(sma_50 > 0, ((sma_20 - sma_50) / sma_50) * 100.0, 0.0)

        # ── Normalized Volume Features ──
        volume = df_feat["volume"].astype(float)
        vol_sma = volume.rolling(20).mean()
        df_feat["vol_delta_pct"] = np.where(vol_sma > 0, (volume.diff() / vol_sma) * 100.0, 0.0)
        df_feat["vol_sma_ratio"] = np.where(vol_sma > 0, volume / vol_sma, 1.0)

        # ── Price Momentum ──
        df_feat["close_pct_1d"] = close.pct_change(1) * 100.0
        df_feat["close_pct_5d"] = close.pct_change(5) * 100.0

    except Exception as e:
        print(f"   ⚠️ Feature calculation warning: {e}")

    next_close = df_feat["close"].shift(-1)
    df_feat["target"] = np.where(next_close.notna(), (next_close > df_feat["close"]).astype(float), np.nan)

    present_cols = [c for c in FEATURE_COLS if c in df_feat.columns]
    if present_cols:
        df_feat.dropna(subset=present_cols, inplace=True)
    if for_training and "target" in df_feat.columns:
        df_feat.dropna(subset=["target"], inplace=True)
        df_feat["target"] = df_feat["target"].astype(int)
    return df_feat


def _load_pretrained_model(symbol: str):
    """
    Attempts to load a pre-trained model in this priority:
    1. Symbol-specific model (.models/RELIANCE_NS.joblib)
    2. Universal fallback model (.models/universal_model.joblib)
    Returns (model, model_name) or (None, None) if not found.
    """
    if not JOBLIB_AVAILABLE or joblib is None:
        return None, None

    # Try symbol-specific model first
    sym_model_path = _get_model_file(symbol)
    if os.path.exists(sym_model_path):
        try:
            model = joblib.load(sym_model_path)
            return model, f"Pre-trained ({symbol})"
        except Exception:
            pass

    # Try universal fallback
    uni_model_path = _get_universal_model_file()
    if os.path.exists(uni_model_path):
        try:
            model = joblib.load(uni_model_path)
            return model, "Pre-trained (Universal)"
        except Exception:
            pass

    return None, None


def analyze(df: pd.DataFrame, symbol: str, force_retrain: bool = False) -> dict:
    """
    Hybrid ML prediction engine.

    Priority:
    1. Return cached prediction if fresh (< 6 hours old)
    2. Load pre-trained model and run instant inference
    3. Fall back to on-the-fly training if no model exists
    """
    print(f"\n🧠 Agent 7: Running Machine Learning (XGBoost) for {symbol}...")

    if not ML_AVAILABLE or xgb is None:
        print("   ⚠️ ML libraries (xgboost, scikit-learn, ta) not installed. Skipping.")
        return {"action": "HOLD", "confidence": 0.0, "error": "Libraries not installed"}

    # ── Step 1: Check Cache ──
    if not force_retrain:
        cached = _load_cache(symbol)
        if cached:
            print(f"   ⚡ Using Cached ML Prediction for {symbol} (0% CPU).")
            return cached

    # ── Step 2: Extract Features ──
    df_ml = extract_features(df)
    if df_ml is None or len(df_ml) < 20:
        print("   ⚠️ Not enough data points for ML analysis.")
        return {"action": "HOLD", "confidence": 0.0, "error": "Insufficient data"}

    # Ensure all feature columns exist
    available_features = [f for f in FEATURE_COLS if f in df_ml.columns]
    if len(available_features) < 5:
        print("   ⚠️ Not enough features computed.")
        return {"action": "HOLD", "confidence": 0.0, "error": "Insufficient features"}

    last_row = df_ml.iloc[-1:]
    X_latest = last_row[available_features]

    # ── Step 3: Try Pre-trained Model (Instant Inference) ──
    model, model_name = _load_pretrained_model(symbol)
    prob_bear = 0.5
    prob_bull = 0.5
    inference_mode = "Unknown"

    if model is not None:
        expected_cols = getattr(model, "feature_names_in_", None)
        if expected_cols is not None and list(expected_cols) != available_features:
            print(f"   ⚠️ Pre-trained model schema mismatch ({model_name}); retraining on-the-fly.")
            model = None

    if model is not None:
        try:
            prob = model.predict_proba(X_latest)[0]
            prob_bear, prob_bull = float(prob[0]), float(prob[1])
            inference_mode = f"⚡ INSTANT ({model_name})"
        except Exception as e:
            print(f"   ⚠️ Pre-trained model inference failed: {e}")
            model = None

    # ── Step 4: Fallback — Train On-The-Fly ──
    if model is None:
        df_train = df_ml.iloc[:-1].dropna(subset=["target"]).copy()
        if len(df_train) < 15 or df_train["target"].nunique() < 2:
            print("   ⚠️ Insufficient class variance for on-the-fly ML training.")
            return {"action": "HOLD", "confidence": 0.0, "error": "Insufficient training target variance"}

        print("   🔧 No compatible pre-trained model found. Training on-the-fly...")
        X = df_train[available_features]
        y = df_train["target"].astype(int)

        model = xgb.XGBClassifier(
            n_estimators=50,
            max_depth=3,
            learning_rate=0.1,
            eval_metric='logloss',
            random_state=42,
        )

        try:
            model.fit(X, y)
            prob = model.predict_proba(X_latest)[0]
            prob_bear, prob_bull = float(prob[0]), float(prob[1])
            inference_mode = "🔧 On-The-Fly Training"
        except Exception as e:
            print(f"   ❌ ML Training Error: {e}")
            return {"action": "HOLD", "confidence": 0.0, "error": str(e)}

    # ── Step 5: Decision with 70% Confidence Threshold ──
    action = "HOLD"
    confidence = 0.0

    if prob_bull >= CONFIDENCE_THRESHOLD:
        action = "BUY"
        confidence = prob_bull
    elif prob_bear >= CONFIDENCE_THRESHOLD:
        action = "SELL"
        confidence = prob_bear

    print(f"   ✅ ML Prediction: {action} (Bull: {prob_bull:.1%}, Bear: {prob_bear:.1%}) [{inference_mode}]")

    # Feature importance (only for tree-based models)
    top_features = []
    try:
        importance = model.feature_importances_
        feature_imp = pd.Series(importance, index=available_features).sort_values(ascending=False)
        top_features = feature_imp.head(3).index.tolist()
    except Exception:
        pass

    result = {
        "action": action,
        "confidence": float(confidence),
        "prob_bull": float(prob_bull),
        "prob_bear": float(prob_bear),
        "top_features": top_features,
        "model": "XGBoost Classifier",
        "inference_mode": inference_mode,
        "threshold": CONFIDENCE_THRESHOLD,
    }

    _save_cache(symbol, result)
    return result
