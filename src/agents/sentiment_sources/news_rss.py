"""
News RSS Sentiment Source
=========================
Fetches headlines from standard RSS feeds.
"""

import re
import xml.etree.ElementTree as ET
from urllib.request import Request, urlopen

try:
    import httpx
except ImportError:
    httpx = None

try:
    import feedparser
except ImportError:
    feedparser = None

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

from src import config
from src.agents.sentiment_sources import BaseSentimentSource, SentimentSourceRegistry

POSITIVE_WORDS = {
    "surge",
    "jump",
    "rally",
    "buy",
    "growth",
    "profit",
    "bull",
    "high",
    "upgrade",
    "outperform",
}
NEGATIVE_WORDS = {
    "crash",
    "plunge",
    "sell",
    "loss",
    "bear",
    "low",
    "downgrade",
    "underperform",
    "scam",
    "hack",
}


def _fetch_rss_body(url: str, timeout: float = 4.0) -> str | None:
    if httpx is not None:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(url, headers={"User-Agent": "TradingBot/2.0"})
            return resp.text if resp.status_code == 200 else None
    req = Request(url, headers={"User-Agent": "TradingBot/2.0"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


class NewsRSSSource(BaseSentimentSource):
    name = "News RSS"
    category = "news"

    def fetch_data(self, symbol: str, market_type: str = "indian") -> dict:
        clean_symbol = symbol.replace(".NS", "").replace("/USDT", "").strip().lower()
        token_re = re.compile(rf"\b{re.escape(clean_symbol)}\b")
        headlines = []

        if market_type == "indian":
            feeds = [
                config.NEWS_RSS_FEEDS.get("moneycontrol"),
                config.NEWS_RSS_FEEDS.get("economic_times_markets"),
                config.NEWS_RSS_FEEDS.get("livemint_markets"),
            ]
        else:
            feeds = [config.NEWS_RSS_FEEDS.get("cryptopanic")]

        for url in [f for f in feeds if f]:
            try:
                body = _fetch_rss_body(url, timeout=4.0)
                if not body:
                    continue
                titles = []
                if feedparser is not None:
                    feed = feedparser.parse(body)
                    for entry in feed.entries[:15]:
                        raw_title = getattr(entry, "title", "")
                        title = (
                            BeautifulSoup(raw_title, "html.parser").get_text().lower()
                            if BeautifulSoup is not None
                            else raw_title.lower()
                        )
                        titles.append(title)
                else:
                    root = ET.fromstring(body)
                    for title_el in root.findall(".//item/title")[:15]:
                        if title_el.text:
                            titles.append(title_el.text.lower())

                for title in titles:
                    if token_re.search(title):
                        headlines.append(title)
            except Exception:
                pass

        return {"items": headlines, "count": len(headlines)}

    def analyze_sentiment(self, data: dict) -> float:
        headlines = data.get("items", [])
        if not headlines:
            return 50.0

        pos_score = 0
        neg_score = 0

        for hl in headlines:
            words = set(re.findall(r"[a-z]+", hl.lower()))
            if words.intersection(POSITIVE_WORDS):
                pos_score += 1
            if words.intersection(NEGATIVE_WORDS):
                neg_score += 1

        total = pos_score + neg_score
        if total == 0:
            return 50.0

        # Convert to 0-100 scale
        ratio = pos_score / total
        return ratio * 100.0


SentimentSourceRegistry.register(NewsRSSSource())
