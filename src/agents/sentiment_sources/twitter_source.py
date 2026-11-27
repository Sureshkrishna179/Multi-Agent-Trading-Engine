"""
Twitter/X Sentiment Source (Free Scraper)
=========================================
Fetches recent tweets containing the symbol/cashtag using Nitter.
Requires no API keys and is 100% free.
"""

try:
    from ntscraper import Nitter
except ImportError:
    Nitter = None

from src.agents.sentiment_sources import BaseSentimentSource, SentimentSourceRegistry


class TwitterSource(BaseSentimentSource):
    name = "Twitter/X Cashtags"
    category = "twitter"

    def __init__(self):
        # Lazy-initialize so server startup never stalls probing Nitter instances
        self.scraper = None
        self._init_attempted = False

    def _ensure_scraper(self):
        if self._init_attempted:
            return self.scraper
        self._init_attempted = True
        if Nitter is None:
            return None
        try:
            self.scraper = Nitter(log_level=0, skip_instance_check=True)
        except Exception as e:
            print(f"Failed to initialize Nitter scraper: {e}")
            self.scraper = None
        return self.scraper

    def fetch_data(self, symbol: str, market_type: str = "indian") -> dict:
        scraper = self._ensure_scraper()
        if not scraper:
            return {"items": [], "count": 0}

        clean_symbol = symbol.replace(".NS", "").replace("/USDT", "")
        query = f"${clean_symbol}"

        tweets = []
        try:
            result = scraper.get_tweets(query, mode="term", number=15)
            if result and "tweets" in result:
                for tweet in result["tweets"]:
                    if "text" in tweet:
                        tweets.append(tweet["text"])
        except Exception as e:
            print(f"Twitter Scraper Error: {e}")

        return {"items": tweets, "count": len(tweets)}
        
    def analyze_sentiment(self, data: dict) -> float:
        tweets = data.get("items", [])
        if not tweets:
            # Return None so the aggregator knows this source had NO data,
            # rather than silently injecting a neutral 50.0 that skews the score.
            return None
            
        # Basic lexical scoring similar to NewsRSS
        # A production bot would pass these through an LLM for precise intent.
        from src.agents.sentiment_sources.news_rss import POSITIVE_WORDS, NEGATIVE_WORDS
        
        pos_score = 0
        neg_score = 0
        
        for text in tweets:
            words = set(text.lower().split())
            if words.intersection(POSITIVE_WORDS):
                pos_score += 1
            if words.intersection(NEGATIVE_WORDS):
                neg_score += 1
                
        total = pos_score + neg_score
        if total == 0:
            return 50.0
            
        return (pos_score / total) * 100.0

SentimentSourceRegistry.register(TwitterSource())
