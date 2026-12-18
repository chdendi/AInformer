import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src import main_daily
from src.search import official, rss, web_search


@pytest.mark.parametrize(("time", "cron", "delay"), [
    ("08:57:30", "57 0 * * *", 150),
    ("09:03:00", "57 0 * * *", 0),
    ("08:59:00", "", 0),
    ("01:00:00", "57 0 * * *", 0),
])
def test_early_schedule(monkeypatch, time, cron, delay):
    monkeypatch.setenv("DAILY_CRON", cron)
    clock = Mock()
    start = datetime.fromisoformat(f"2026-12-01T{time}+08:00")
    due = start.replace(hour=9, minute=0, second=0)
    clock.now.side_effect = [start, due]
    clock.combine = datetime.combine
    monkeypatch.setattr(main_daily, "datetime", clock)
    monkeypatch.setattr(main_daily, "_parse_args", lambda: Mock(check_missing=True, date=None, dry_run=False))
    check = AsyncMock()
    wait = AsyncMock()
    monkeypatch.setattr(main_daily, "check_missing_reports", check)
    monkeypatch.setattr(asyncio, "sleep", wait)
    main_daily.main()
    assert check.await_args.args[0] == (due if delay else start)
    if delay:
        wait.assert_awaited_once_with(delay)
    else:
        wait.assert_not_awaited()


def test_academic_search_excludes_news(monkeypatch):
    paper = {"url": "https://arxiv.org/abs/123"}
    results = [paper, {"url": "https://arxiv.org.example.com/abs/123"}, {"url": "https://theverge.com/ai"}]
    monkeypatch.setattr(web_search, "ddg_batch_search", AsyncMock(return_value=results))
    assert asyncio.run(web_search.unified_search(["AI"], section="academic")) == [paper]


@pytest.mark.parametrize(("section", "sources"), [
    ("industry", ["techcrunch", "verge"]), ("chinese", ["36kr", "jiqizhixin"]),
    ("academic", []), ("opinion", []),
])
def test_no_cross_section_fallback(monkeypatch, section, sources):
    direct = AsyncMock(return_value=[])
    news = AsyncMock(return_value=[])
    monkeypatch.setattr(web_search, "ddg_batch_search", AsyncMock(return_value=[]))
    monkeypatch.setattr(web_search, "_news_search", news)
    monkeypatch.setattr(web_search, "fetch_direct_sources", direct)
    assert asyncio.run(web_search.unified_search(["AI"], section=section)) == []
    if sources:
        news.assert_awaited_once_with(section, ["AI"], 2, 6)
        direct.assert_awaited_once_with(sources)
    else:
        news.assert_not_awaited()
        direct.assert_not_awaited()


def test_arxiv_retry_and_alternate():
    feed = "<rss><channel><item><title>paper</title></item></channel></rss>"
    get = AsyncMock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(403), httpx.Response(200, text=feed),
    ])
    meta = rss.RSS_FEEDS["arxiv_ai"]
    _, result = asyncio.run(rss._fetch(Mock(get=get), "arxiv_ai", meta))
    assert result.entries[0].title == "paper"
    assert [call.args[0] for call in get.await_args_list] == [meta["url"], meta["url"], meta["alternate"]]


def test_release_fallback_does_not_forward_token(monkeypatch):
    monkeypatch.setenv("RELEASES_GITHUB_TOKEN", "example")
    url = "https://github.com/openai/codex/releases/tag/v2"
    html = '<relative-time datetime="2026-12-17T22:00:00Z"></relative-time>'
    get = AsyncMock(side_effect=[httpx.Response(403), httpx.Response(200, request=httpx.Request("GET", url), text=html)])
    name = "release/openai/codex"
    _, result = asyncio.run(rss._fetch(Mock(get=get), name, rss.RSS_FEEDS[name]))
    assert result.entries[0]["link"] == url
    assert get.await_args_list[0].kwargs["headers"]["Authorization"] == "Bearer example"
    assert "Authorization" not in get.await_args_list[1].kwargs["headers"]


def test_stable_releases_only():
    item = dict(tag_name="v1", html_url="https://github.com/a/b/releases/tag/v1", published_at="2026-12-01T17:00:00Z")
    entries = list(official.releases(httpx.Response(200, json=[
        item, dict(item, draft=True), dict(item, prerelease=True), dict(item, published_at=None),
    ])))
    assert [entry["title"] for entry in entries] == ["b v1"]


def test_dated_vendor_pages():
    html = '<article><time>Dec 17, 2026</time><a href="/news/test"><h2>Update</h2></a></article>'
    assert list(official.anthropic(httpx.Response(200, text=html)))[0]["link"] == "https://www.anthropic.com/news/test"
    html = '<article><h2 id="date-2026-12-14"></h2><h3>New model</h3></article>'
    assert list(official.deepseek(httpx.Response(200, text=html)))[0]["published_parsed"][:3] == (2026, 12, 14)


def test_news_search_date_and_deduplication(monkeypatch):
    from datetime import timezone
    from email.utils import format_datetime

    now = format_datetime(datetime.now(timezone.utc))
    item = f"<item><title>New</title><link>https://example.com/item</link><pubDate>{now}</pubDate></item>"
    expired = "<item><title>Old</title><link>https://example.com/old</link><pubDate>Wed, 01 Jan 2020 00:00:00 GMT</pubDate></item>"
    feed = f"<rss><channel>{item}{item}{expired}</channel></rss>"
    get = AsyncMock(return_value=httpx.Response(200, request=httpx.Request("GET", "https://news.google.com"), text=feed))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    results = asyncio.run(web_search._news_search("chinese", ["DeepSeek 2026-12"], 2, 6))
    assert [r["title"] for r in results] == ["New"]
    assert get.await_args.kwargs["params"]["q"] == "(DeepSeek) when:2d"
