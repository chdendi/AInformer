"""Section-aware search. Never fill research or commentary with general news."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx

from .duckduckgo import ddg_batch_search
from .news_direct import fetch_direct_sources
from .rss import _entry_dt

log = logging.getLogger(__name__)

_DIRECT = {"industry": ["techcrunch", "verge"], "chinese": ["36kr", "jiqizhixin"]}


def _research_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    prefixes = {
        "arxiv.org": ("/abs/", "/pdf/"), "openreview.net": ("/forum?",),
        "huggingface.co": ("/papers/",), "proceedings.mlr.press": ("/v",),
    }
    path = parsed.path + ("?" + parsed.query if parsed.query else "")
    return parsed.scheme in ("https", "http") and path.startswith(prefixes.get(parsed.hostname, ()))


async def _news_search(section: str, queries: list[str], days: int, limit: int) -> list[dict]:
    chinese = section == "chinese"
    terms = [re.sub(r" \d{4}-\d{2}$", "", q) for q in queries[:4]]
    params = {
        "q": "(" + " OR ".join(terms) + f") when:{days}d",
        "hl": "zh-CN" if chinese else "en-US", "gl": "CN" if chinese else "US",
        "ceid": "CN:zh-Hans" if chinese else "US:en",
    }
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.get("https://news.google.com/rss/search", params=params)
            response.raise_for_status()
        entries = feedparser.parse(response.content).entries
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("[%s] Google News failed: %s", section, exc)
        return []
    now = datetime.now(timezone.utc)
    items = {}
    for entry in entries:
        published = _entry_dt(entry, published_only=True)
        url = entry.get("link", "")
        if not published or not now - timedelta(days=days) <= published <= now:
            continue
        if not entry.get("title") or not url.startswith("https://"):
            continue
        items[url] = dict(url=url, title=entry.title, snippet=entry.get("source", {}).get("title", ""),
                          published_at=published.isoformat(), source="google_news", category_hint=section)
        if len(items) >= limit:
            break
    return list(items.values())


async def unified_search(
    queries: list[str], *, section: str | None = None, max_results: int = 6, days: int = 2,
) -> list[dict[str, Any]]:
    results = await ddg_batch_search(queries, max_results=max_results)
    if section == "academic":
        results = [item for item in results if _research_url(item["url"])]
    if results:
        return results
    log.warning("[%s] no usable DuckDuckGo results", section)
    if section is None:
        return await fetch_direct_sources()
    if section not in _DIRECT:
        # These sections have dedicated feeds, including HF Daily Papers.
        return []
    news = await _news_search(section, queries, days, max_results)
    if news:
        return news
    return await fetch_direct_sources(_DIRECT[section])
