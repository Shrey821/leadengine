"""Web search. Indeed, G2, Wellfound and LinkedIn block scrapers, but their pages are indexed by
search engines, so the engine reads search-result titles and snippets instead of the pages.

Serper.dev (Google results, 2,500 free queries) is the main backend. DuckDuckGo's HTML page is a
free fallback, used only for finding a company's website, because it rate-limits quickly."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlparse

from . import config
from .fetch import get, post

SERPER_URL = "https://google.serper.dev/search"
_cache: dict[str, list[dict]] = {}
queries_used = 0


def enabled() -> bool:
    return bool(config.SERPER_API_KEY)


def search(query: str, num: int = 10, allow_fallback: bool = False) -> list[dict] | None:
    """Returns [{title, link, snippet}], [] for no results, None if search is unavailable."""
    global queries_used
    if query in _cache:
        return _cache[query]
    results = None
    if enabled():
        r = post(SERPER_URL, {"q": query, "num": num}, headers={"X-API-KEY": config.SERPER_API_KEY}, timeout=20)
        if r is not None and r.status_code == 200:
            queries_used += 1
            from . import costs
            costs.serper_query()
            results = [{"title": o.get("title", ""), "link": o.get("link", ""), "snippet": o.get("snippet", "")}
                       for o in r.json().get("organic", [])]
    if results is None and allow_fallback:
        results = _duckduckgo(query)
    if results is not None:
        _cache[query] = results
    return results


def _duckduckgo(query: str) -> list[dict] | None:
    r = get("https://html.duckduckgo.com/html/", params={"q": query})
    if r is None or r.status_code != 200:
        return None
    out = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
        href = m.group(1).replace("&amp;", "&")
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [""])[0])
        if href.startswith("http"):
            out.append({"title": re.sub(r"<[^>]+>", "", m.group(2)).strip(), "link": href, "snippet": ""})
    return out[:10]


def mentions(result: dict, name: str) -> bool:
    """The result is about this company (name appears as a whole word in title or snippet)."""
    blob = f"{result.get('title', '')} {result.get('snippet', '')}".lower()
    return re.search(rf"(?<![a-z0-9]){re.escape(name.lower())}(?![a-z0-9])", blob) is not None
