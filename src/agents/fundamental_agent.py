"""
Agent 5: Fundamental Analyst
============================
Checks P/E, EPS, Revenue, and Market Cap to establish a baseline valuation.
Prevents buying overvalued garbage, and encourages buying undervalued assets.
"""

import yfinance as yf

from src import config


def analyze(symbol: str, market_type: str = "indian") -> dict:
    """
    Fetches fundamental data and scores valuation from -1.0 (overvalued) to 1.0 (undervalued).
    """
    print(f"\n📊 Agent 5: Analyzing Fundamentals for {symbol}...")

    # Crypto tickers have no P/E, Debt-to-Equity, or revenue metrics.
    # Return explicit abstention so the Consensus Engine can zero-out this vote
    # instead of letting a phantom 0.0 score anchor crypto signals toward HOLD.
    if market_type == "crypto":
        return {
            "score": 0.0,
            "label": "NEUTRAL",
            "reasoning": "Crypto fundamentals require on-chain data. Neutral default applied.",
            "recommendation": "ABSTAIN",   # <-- Consensus Engine detects this and skips
            "metrics": {}
        }

    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info or {}
        if not info:
            return {
                "score": 0.0,
                "label": "UNKNOWN",
                "recommendation": "ABSTAIN",
                "reasoning": "Fundamental metadata unavailable from Yahoo Finance.",
                "metrics": {},
            }

        pe_ratio = info.get("trailingPE")
        if pe_ratio is None:
            pe_ratio = info.get("forwardPE")
        revenue_growth = info.get("revenueGrowth")
        debt_to_equity = info.get("debtToEquity")
        eps = info.get("trailingEps")

        score = 0.0
        reasons = []

        # Evaluate P/E (explicit None check preserves 0.0 ratios cleanly)
        if pe_ratio is not None:
            if pe_ratio > 0 and pe_ratio < 15:
                score += 0.4
                reasons.append(f"Undervalued P/E ({pe_ratio:.1f})")
            elif pe_ratio > config.FUNDAMENTAL_PE_MAX or pe_ratio < 0:
                score -= 0.5
                reasons.append(f"Rich/negative P/E ({pe_ratio:.1f})")
        else:
            reasons.append("P/E missing (loss making?)")
            score -= 0.2

        # Evaluate Revenue Growth
        if revenue_growth is not None:
            if revenue_growth > 0.20:
                score += 0.3
                reasons.append(f"High growth (+{revenue_growth:.1%})")
            elif revenue_growth < 0:
                score -= 0.4
                reasons.append(f"Shrinking revenue ({revenue_growth:.1%})")

        # Evaluate Debt
        if debt_to_equity is not None:
            # yfinance reports debt/equity as a percentage sometimes (e.g. 150 = 1.5)
            de_ratio = debt_to_equity / 100 if debt_to_equity > 10 else debt_to_equity
            if de_ratio > config.FUNDAMENTAL_DEBT_EQUITY_MAX:
                score -= 0.3
                reasons.append(f"High Debt/Equity ({de_ratio:.1f})")
            elif de_ratio == 0:
                score += 0.1
                reasons.append("Zero debt balance sheet")

        # Bound score between -1 and +1
        score = max(-1.0, min(1.0, score))

        label = "FAIRLY_VALUED"
        recommendation = "HOLD"
        if score > 0.4:
            label = "UNDERVALUED"
            recommendation = "BUY"
        elif score < -0.4:
            label = "OVERVALUED"
            recommendation = "SELL"

        return {
            "score": score,
            "label": label,
            "recommendation": recommendation,
            "reasoning": "; ".join(reasons) if reasons else "No clear fundamental signals",
            "metrics": {
                "pe_ratio": pe_ratio,
                "revenue_growth": revenue_growth,
                "debt_to_equity": debt_to_equity,
                "eps": eps
            }
        }

    except Exception as e:
        print(f"Error fetching fundamentals: {e}")
        return {
            "score": 0.0,
            "label": "UNKNOWN",
            "recommendation": "ABSTAIN",
            "reasoning": f"Fundamental API error: {e}",
            "metrics": {}
        }
