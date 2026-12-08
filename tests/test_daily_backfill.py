from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src import main_daily
from src.agents import runner
from src.config import tz
from src.render import daily
from src.search import rss


@pytest.fixture
def archive(monkeypatch, tmp_path):
    data_dir = tmp_path / "docs" / "data" / "daily"
    html_dir = tmp_path / "docs" / "daily"
    for module in (main_daily, daily):
        monkeypatch.setattr(module, "DAILY_DATA_DIR", data_dir)
        monkeypatch.setattr(module, "DAILY_HTML_DIR", html_dir)
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(main_daily, "ensure_dirs", Mock())
    monkeypatch.setattr(main_daily, "write_index", Mock())
    monkeypatch.setattr(main_daily, "build_api", Mock())
    return data_dir, html_dir


@pytest.mark.parametrize(
    ("instant", "already_archived", "expected"),
    [
        ("2026-12-02T00:54:00+08:00", None, ("2026-11-30", "2026-12-01")),
        ("2026-12-02T09:00:00+08:00", None, ("2026-12-01", "2026-12-02")),
        ("2026-12-02T12:17:00+08:00", "2026-12-02", ("2026-12-01",)),
    ],
)
def test_scheduled_check_generates_only_missing_due_issues(monkeypatch, archive, instant, already_archived, expected):
    def archive_issue(day):
        report = {"date": day.isoformat()}
        daily.write_daily_json(report)
        daily.write_daily_html(report)

    async def generate(day, dedupe_days, dry):
        archive_issue(day)

    if already_archived:
        archive_issue(date.fromisoformat(already_archived))
    generate_mock = AsyncMock(side_effect=generate)
    monkeypatch.setattr(main_daily, "main_async", generate_mock)
    now = datetime.fromisoformat(instant)

    asyncio.run(main_daily.check_missing_reports(now, None, dedupe_days=7))
    asyncio.run(main_daily.check_missing_reports(now, None, dedupe_days=7))

    assert [call.args[0].isoformat() for call in generate_mock.await_args_list] == list(expected)


def test_scheduled_check_records_unfilled_gap_and_continues(monkeypatch, archive, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    generate = AsyncMock(side_effect=[main_daily.InsufficientDailyMaterial("No dated material"), None])
    monkeypatch.setattr(main_daily, "main_async", generate)
    now = datetime.fromisoformat("2026-12-02T12:17:00+08:00")

    asyncio.run(main_daily.check_missing_reports(now, None, dedupe_days=7))

    assert [call.args[0] for call in generate.await_args_list] == [date(2026, 12, 1), date(2026, 12, 2)]
    assert "2026-12-01**: missing" in summary.read_text()
    assert "2026-12-02**: generated" in summary.read_text()


def test_check_renders_missing_html_from_the_existing_report(monkeypatch, archive):
    _, html_dir = archive
    day = date(2026, 12, 1)
    daily.write_daily_json({"date": day.isoformat(), "today_theme": "已归档主题"})
    generate = AsyncMock()
    monkeypatch.setattr(main_daily, "main_async", generate)
    now = datetime.fromisoformat("2026-12-02T12:17:00+08:00")

    asyncio.run(main_daily.check_missing_reports(now, day, dedupe_days=7))

    assert "已归档主题" in (html_dir / "20261201.html").read_text(encoding="utf-8")
    generate.assert_not_awaited()


def test_backfill_rss_uses_local_issue_dates_and_original_publication(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.setattr(rss, "RSS_FEEDS", {"test": {"category": "industry"}})

    def entry(name, stamp, key="published_parsed"):
        return {
            "title": name,
            "link": f"https://example.test/{name}",
            key: datetime.fromisoformat(stamp).utctimetuple(),
        }

    entries = [entry(f"later-{i}", "2026-12-01T16:00:00+00:00") for i in range(25)]
    entries.extend([
        entry("too-early", "2026-11-29T15:59:59+00:00"),
        entry("start", "2026-11-29T16:00:00+00:00"),
        entry("end", "2026-12-01T15:59:59+00:00"),
        entry("updated-only", "2026-12-01T10:00:00+00:00", "updated_parsed"),
    ])
    monkeypatch.setattr(rss, "_fetch", AsyncMock(return_value=("test", SimpleNamespace(entries=entries))))

    materials = asyncio.run(rss.collect_rss(date(2026, 12, 1), published_only=True))

    assert [(item["title"], item["published_at"]) for item in materials] == [
        ("start", "2026-11-30T00:00:00+08:00"),
        ("end", "2026-12-01T23:59:59+08:00"),
    ]


def test_backfill_uses_rss_dates_and_skips_live_sources(monkeypatch, archive):
    data_dir, _ = archive
    day = date(2026, 12, 1)
    now = datetime(2026, 12, 2, 10, tzinfo=tz())
    monkeypatch.setattr(main_daily, "datetime", SimpleNamespace(now=lambda tz: now))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setenv("DEEPSEEK_THINKING_MODE", "disabled")
    monkeypatch.setattr(main_daily, "make_client", Mock())
    monkeypatch.setattr(main_daily, "load_recent_reports", Mock(return_value=[]))
    article = {
        "title": "原始素材",
        "url": "https://example.test/article",
        "category_hint": "industry",
        "published_at": "2026-12-01T08:00:00+08:00",
    }
    collect_rss = AsyncMock(return_value=[article])
    monkeypatch.setattr(main_daily, "collect_rss", collect_rss)
    search = AsyncMock()
    trending = AsyncMock()
    monkeypatch.setattr(runner, "unified_search", search)
    monkeypatch.setattr(main_daily, "fetch_trending", trending)
    headline = {"title": "资讯", "url": article["url"]}
    monkeypatch.setattr(runner, "chat_json", AsyncMock(return_value={
        "items": [
            {**headline, "published_at": "2026-12-05"},
            {"title": "无来源"},
        ],
    }))
    monkeypatch.setattr(main_daily, "synthesize_overview", AsyncMock(return_value={
        "headlines": [headline, {"title": "陌生链接", "url": "https://elsewhere.test/article"}],
    }))

    asyncio.run(main_daily.main_async(day, dedupe_days=7, dry=False))

    report = json.loads((data_dir / "20261201.json").read_text(encoding="utf-8"))
    assert report["date"] == day.isoformat()
    assert [item["published_at"] for item in report["sections"]["industry"]] == [article["published_at"]]
    assert report["headlines"] == [headline]
    assert report["trending"] == []
    collect_rss.assert_awaited_once_with(day, published_only=True)
    search.assert_not_awaited()
    trending.assert_not_awaited()
