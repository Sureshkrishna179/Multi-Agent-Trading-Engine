"""
CoinGecko Sentiment Source
==========================
Fetches crypto community metrics and developer activity.
"""

from pycoingecko import CoinGeckoAPI

from src.agents.sentiment_sources import BaseSentimentSource, SentimentSourceRegistry


class CoinGeckoSource(BaseSentimentSource):
    name = "CoinGecko Community"
    category = "community"

    def __init__(self):
        try:
            self.cg = CoinGeckoAPI()
        except Exception:
            self.cg = None

    def fetch_data(self, symbol: str, market_type: str = "indian") -> dict:
        # Only works for Crypto
        if market_type != "crypto" or not self.cg:
            return {"items": [], "count": 0}

        mapping = {
            "BTC/USDT": "bitcoin",
            "ETH/USDT": "ethereum",
            "SOL/USDT": "solana",
            "XRP/USDT": "ripple",
            "BNB/USDT": "binancecoin",
            "ADA/USDT": "cardano",
            "AVAX/USDT": "avalanche-2",
            "DOGE/USDT": "dogecoin",
            "LINK/USDT": "chainlink",
            "DOT/USDT": "polkadot",
            "MATIC/USDT": "matic-network",
            "NEAR/USDT": "near",
            "ATOM/USDT": "cosmos",
            "SUI/USDT": "sui",
            "APT/USDT": "aptos",
            "SEI/USDT": "sei-network",
            "TIA/USDT": "celestia",
            "INJ/USDT": "injective-protocol",
            "FTM/USDT": "fantom",
            "ALGO/USDT": "algorand",
            "UNI/USDT": "uniswap",
            "AAVE/USDT": "aave",
            "MKR/USDT": "maker",
            "CRV/USDT": "curve-dao-token",
            "SUSHI/USDT": "sushi",
            "COMP/USDT": "compound-governance-token",
            "SNX/USDT": "havven",
            "DYDX/USDT": "dydx-chain",
            "1INCH/USDT": "1inch",
            "LDO/USDT": "lido-dao",
            "FET/USDT": "fetch-ai",
            "RENDER/USDT": "render-token",
            "TAO/USDT": "bittensor",
            "ARKM/USDT": "arkham",
            "AKT/USDT": "akash-network",
            "IMX/USDT": "immutable-x",
            "GALA/USDT": "gala",
            "AXS/USDT": "axie-infinity",
            "SAND/USDT": "the-sandbox",
            "MANA/USDT": "decentraland",
            "SHIB/USDT": "shiba-inu",
            "PEPE/USDT": "pepe",
            "WIF/USDT": "dogwifcoin",
            "BONK/USDT": "bonk",
            "FLOKI/USDT": "floki",
            "FIL/USDT": "filecoin",
            "AR/USDT": "arweave",
            "GRT/USDT": "the-graph",
            "PYTH/USDT": "pyth-network",
            "TRX/USDT": "tron",
        }

        cg_id = mapping.get(symbol.upper())
        if not cg_id:
            return {"items": [], "count": 0}

        try:
            data = self.cg.get_coin_by_id(
                id=cg_id,
                localization=False,
                tickers=False,
                market_data=False,
                sparkline=False,
            )

            upvotes_raw = data.get("sentiment_votes_up_percentage")
            community_raw = data.get("community_score")
            liquidity_raw = data.get("liquidity_score")
            if upvotes_raw is None and community_raw is None:
                return {"items": [], "count": 0}

            upvotes = float(upvotes_raw) if upvotes_raw is not None else 50.0
            community = float(community_raw) if community_raw is not None else 50.0
            liquidity = float(liquidity_raw) if liquidity_raw is not None else 50.0
            return {
                "community_score": community,
                "liquidity_score": liquidity,
                "upvotes_percentage": upvotes,
                "count": 1,
            }
        except Exception as e:
            print(f"CoinGecko API Error: {e}")
            return {"items": [], "count": 0}

    def analyze_sentiment(self, data: dict) -> float:
        if data.get("count", 0) == 0:
            return 50.0

        raw_up = data.get("upvotes_percentage")
        raw_comm = data.get("community_score")
        upvotes = float(raw_up) if raw_up is not None else 50.0
        community = float(raw_comm) if raw_comm is not None else 50.0
        return (upvotes * 0.7) + (community * 0.3)


SentimentSourceRegistry.register(CoinGeckoSource())
