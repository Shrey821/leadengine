"""Stage 1 inputs: funding news from TechCrunch, Google News RSS and (optionally) Dealroom."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from . import config
from .fetch import get

TECHCRUNCH_FEEDS = [
    "https://techcrunch.com/category/venture/feed/",
    "https://techcrunch.com/category/enterprise/feed/",
    "https://techcrunch.com/category/startups/feed/",
    "https://techcrunch.com/category/security/feed/",
]

GOOGLE_NEWS_QUERIES = [
    '"Series A" SaaS raises',
    '"Series A" B2B software funding',
    '"Series B" SaaS raises',
    '"Series B" B2B startup funding',
    '"Series C" SaaS raises',
    '"Series A" enterprise AI startup raises',
    # Added in D108: more of the B/C rounds and the regulated verticals Sprinto sells into, plus plain "raises".
    '"Series C" B2B software funding',
    '"Series B" enterprise AI startup raises',
    '"Series A" fintech raises',
    '"Series B" fintech raises',
    '"Series A" healthtech raises',
    '"Series B" healthtech raises',
    '"Series A" cybersecurity startup raises',
    'software startup raises Series A',
    'software startup raises Series B',
]

FUNDING_WORDS = re.compile(
    r"\b(raises?|raised|funding|series [a-h]|secures?|lands|bags|closes|nabs|snags|investment|round)\b", re.I)


@dataclass
class NewsItem:
    source: str
    title: str
    url: str
    published: datetime | None
    summary: str = ""


def google_news_url(query: str) -> str:
    q = f"{query} when:{config.NEWS_LOOKBACK_DAYS}d"
    return f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"


def parse_feed(source: str, xml: str) -> list[NewsItem]:
    soup = BeautifulSoup(xml, "xml")
    items = []
    for it in soup.find_all("item"):
        title = (it.title.get_text(strip=True) if it.title else "").strip()
        link = (it.link.get_text(strip=True) if it.link else "").strip()
        published = None
        if it.pubDate:
            try:
                published = parsedate_to_datetime(it.pubDate.get_text(strip=True))
            except (TypeError, ValueError):
                pass
        desc = it.description.get_text(" ", strip=True) if it.description else ""
        desc = BeautifulSoup(desc, "lxml").get_text(" ", strip=True)[:400] if "<" in desc else desc[:400]
        src = source
        if source == "Google News":
            # titles look like "Acme raises $20M Series A - Publisher"
            pub = it.find("source")
            if pub:
                src = f"Google News · {pub.get_text(strip=True)}"
                title = re.sub(r"\s+-\s+[^-]+$", "", title)
        if title and link:
            items.append(NewsItem(src, title, link, published, desc))
    return items


def collect(log=print) -> list[NewsItem]:
    feeds = [("TechCrunch", u) for u in TECHCRUNCH_FEEDS]
    feeds += [("Google News", google_news_url(q)) for q in GOOGLE_NEWS_QUERIES]
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.NEWS_LOOKBACK_DAYS)
    items: list[NewsItem] = []
    for source, url in feeds:
        r = get(url, retries=1)
        if r is None or r.status_code != 200:
            log(f"  ! {source} feed unavailable ({'network error' if r is None else r.status_code}): {url}")
            continue
        got = parse_feed(source, r.text)
        log(f"  {source}: {len(got)} items from {url[:90]}")
        items.extend(got)

    items.extend(dealroom_items(log))

    seen, out = set(), []
    for it in items:
        key = re.sub(r"[^a-z0-9]", "", it.title.lower())[:80]
        if key in seen:
            continue
        seen.add(key)
        if it.published and it.published < cutoff:
            continue
        if not FUNDING_WORDS.search(it.title + " " + it.summary[:200]):
            continue
        out.append(it)
    out.sort(key=lambda i: i.published or cutoff, reverse=True)
    log(f"  {len(out)} unique funding-related items in the last {config.NEWS_LOOKBACK_DAYS} days")
    return out


def dealroom_items(log=print) -> list[NewsItem]:
    """Dealroom has no public feed; it needs a paid API key.

    Add the integration here once Sprinto's Dealroom API access is confirmed
    (filter: last funding round Series A-C, industry = SaaS / enterprise software,
    announced in the last NEWS_LOOKBACK_DAYS days) and return NewsItem objects.
    """
    if config.DEALROOM_API_KEY:
        log("  ! DEALROOM_API_KEY is set but the Dealroom integration is not built yet; skipping")
    else:
        log("  Dealroom: skipped (needs DEALROOM_API_KEY and API access)")
    return []
