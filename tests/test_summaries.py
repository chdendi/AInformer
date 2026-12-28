import asyncio
import json
import sys
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import build_api, config, main_monthly, main_yearly
from src.render import index_page, summary_pages
from src.summarize import aggregator, monthly, yearly
from src.summarize.aggregator import flatten_items


def item(day, index=0, rank="star"):
    return {"report_date": day, "title": "Story", "importance": rank,
            "url": f"https://example.org/{day}/{index}"}


def test_headlines_only_promote_same_day_section_items():
    story = item("2026-01-01")
    rows = flatten_items([
        {"date": "2026-01-01", "sections": {"industry": [story]},
         "headlines": [story, item("2026-01-01", 1)]},
        {"date": "2026-01-02", "sections": {"industry": [story]}},
    ])
    assert [row["importance"] for row in rows] == ["hot", "star"]
    assert rows[0]["category"] == "industry"


def test_monthly_priority_then_spread_across_days():
    items = [item(f"2026-01-{day:02d}", n) for day in range(1, 32) for n in range(5)]
    hot = item("2026-01-02", 10, "hot")
    urls = set()
    monthly._format_items_for_prompt(items + [hot], 4, urls=urls)
    assert urls == {hot["url"], *(item(f"2026-01-{day:02d}")["url"] for day in (1, 16, 31))}


def test_yearly_balances_months_and_includes_monthly_links():
    items = [item("2026-01-01", n) for n in range(220)] + [item("2026-12-31")]
    milestone = item("2026-08-01")
    urls = set()
    prompt = yearly._format_for_prompt(items, [{"milestones": [milestone]}], urls=urls)
    assert len(urls) == 201
    assert milestone["url"] in urls and milestone["url"] in prompt
    assert items[-1]["url"] in urls


@pytest.mark.parametrize("module,args", [(monthly, (2026, 1)), (yearly, (2026,))])
def test_only_visible_web_sources_are_citable(module, args, monkeypatch):
    items = [item("2026-01-01", n) for n in range(210)]
    invalid = {"url": "javascript:void(0)", "importance": "hot"}
    result = summary_for(items[:10])
    bad = [items[-1], invalid, item("2026-03-03")]
    result["themes"][0]["references"].extend({"url": row["url"], "label": "Invalid"} for row in bad)
    result["milestones"].extend({**row, "summary": "Invalid", "title": "Invalid"} for row in bad)
    chat = AsyncMock(return_value=result)
    monkeypatch.setattr(module, "chat_json", chat)
    if module is monthly:
        result = asyncio.run(monthly.synthesize_monthly(None, None, *args, [invalid, *items]))
    else:
        result = asyncio.run(yearly.synthesize_yearly(None, None, *args, [invalid, *items], []))
    assert items[-1]["url"] not in chat.await_args.args[3]
    assert result == summary_for(items[:10])


def summary_for(rows):
    return {
        "overview": "综述",
        "themes": [{"title": "主题", "summary": "说明",
                    "references": [{"label": "来源", "url": rows[0]["url"]}]}],
        "milestones": [{"title": f"事件 {n}", "summary": "描述", "url": row["url"]}
                       for n, row in enumerate(rows)],
    }


@pytest.mark.parametrize("module,run,write,args", [
    (monthly, monthly.run_monthly, "write_monthly", (2026, 12)),
    (yearly, yearly.run_yearly, "write_yearly", (2026,)),
])
@pytest.mark.parametrize("empty", [True, False])
def test_refuse_overwrite(module, run, write, args, empty, monkeypatch):
    day = "2026-12-02"
    daily = [] if empty else [{"date": day, "sections": {"industry": [item(day)]}}]
    monkeypatch.setattr(module, "load_daily_in_range", lambda *_: daily)
    if module is yearly:
        december = {**summary_for([item(day)]), "label": "2026-12", "day_count": 1, "total_items": 1,
                    "daily_links": [{"date": day, "total": 1}]}
        monkeypatch.setattr(module, "load_monthly_in_year", lambda *_: [december])
    writer, factory = MagicMock(), MagicMock()
    monkeypatch.setattr(module, write, writer)
    monkeypatch.setattr(module, "make_client", factory)
    monkeypatch.setattr(module, "chat_json", AsyncMock(return_value={"overview": "  "}))
    with pytest.raises(ValueError, match="refusing to overwrite"):
        asyncio.run(run(*args, None))
    writer.assert_not_called()
    if empty:
        factory.assert_not_called()
    else:
        factory.return_value.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("module,argv", [
    (main_monthly, "--year 2026"), (main_monthly, "--month 1"),
    (main_monthly, "--year 2026 --month 13"), (main_monthly, "--year 0 --month 1"),
    (main_yearly, "--year 0"), (main_yearly, "--year 10000"),
])
def test_invalid_period_rejected(module, argv, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["report", *argv.split()])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2


def test_yearly_includes_late_month_events_in_busy_months():
    items = [item(f"2026-{month:02d}-{day:02d}", i)
             for month in range(1, 13) for day in range(1, 29) for i in range(4)]
    urls = set()
    yearly._format_for_prompt(items, [], urls=urls)
    assert len(urls) == 200
    for month in range(1, 13):
        for day in (1, 28):
            assert item(f"2026-{month:02d}-{day:02d}")["url"] in urls


@pytest.mark.parametrize("broken", ["themes", "references", "title", "summary", "milestones", "url"])
def test_invalid_summary_is_not_published(broken):
    story = item("2026-12-02")
    report = summary_for([story])
    if broken in ("themes", "milestones"):
        report[broken] = []
    elif broken == "url":
        report["milestones"][0]["url"] = "https://not-supplied.example"
    elif broken == "references":
        report["themes"][0]["references"][0]["url"] = "https://not-supplied.example"
    else:
        report["themes"][0][broken] = " "
    with pytest.raises(ValueError, match="refusing to overwrite"):
        aggregator.validate_summary(report, {story["url"]})


@pytest.mark.parametrize("broken", ["too few", "too many", "url", "title", "unknown"])
def test_year_needs_ten_verified_events(broken):
    rows = [item("2026-12-02", i) for i in range(11)]
    report = summary_for(rows[:10])
    events = report["milestones"]
    if broken == "too few":
        events.pop()
    elif broken == "too many":
        events.append(summary_for(rows)["milestones"][-1])
    elif broken == "unknown":
        events[-1]["url"] = "https://unknown.example"
    else:
        events[-1][broken] = events[0][broken]
    with pytest.raises(ValueError, match="10 distinct"):
        aggregator.validate_summary(report, {r["url"] for r in rows}, yearly=True)


def write_day(directory, day):
    data = {"date": day, "sections": {"industry": [item(day)]}}
    (directory / (day.replace("-", "") + ".json")).write_text(json.dumps(data), encoding="utf-8")


def test_known_gap_must_be_absent_not_corrupt(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(aggregator, "DAILY_DATA_DIR", tmp_path)
    for n in range(2, 32):
        write_day(tmp_path, f"2026-12-{n:02d}")
    assert len(aggregator.load_daily_in_range(2026, 12)) == 30
    assert "2026-12-01" in caplog.text
    (tmp_path / "20261201.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="2026-12-01"):
        aggregator.load_daily_in_range(2026, 12)
    write_day(tmp_path, "2026-12-01")
    assert len(aggregator.load_daily_in_range(2026, 12)) == 31


def test_calendar_gaps_block_before_model(tmp_path, monkeypatch):
    monkeypatch.setattr(aggregator, "DAILY_DATA_DIR", tmp_path)
    client = MagicMock()
    monkeypatch.setattr(monthly, "make_client", client)
    for n in range(1, 29):
        write_day(tmp_path, f"2028-02-{n:02d}")
    with pytest.raises(ValueError, match="2028-02-29"):
        asyncio.run(monthly.build_monthly(2028, 2, None))
    client.assert_not_called()
    write_day(tmp_path, "2028-02-29")
    assert len(aggregator.load_daily_in_range(2028, 2)) == 29


@pytest.mark.parametrize("changes", [
    {"overview": "暂无内容。"}, {"day_count": 2}, {"total_items": 2}, {"milestones": []},
    {"themes": summary_for([item("2026-11-30")])["themes"]},
    {"daily_links": [{"date": "2026-12-03", "total": 1}]}, {"label": "2026-11"},
])
def test_december_required_and_current_before_model(changes, monkeypatch):
    day = "2026-12-02"
    daily = [{"date": day, "sections": {"industry": [item(day)]}}]
    december = {**summary_for([item(day)]), "label": "2026-12", "day_count": 1, "total_items": 1,
                "daily_links": [{"date": day, "total": 1}], **changes}
    monkeypatch.setattr(yearly, "load_daily_in_range", lambda *_: daily)
    monkeypatch.setattr(yearly, "load_monthly_in_year", lambda *_: [december])
    client = MagicMock()
    monkeypatch.setattr(yearly, "make_client", client)
    with pytest.raises(ValueError, match="2026-12"):
        asyncio.run(yearly.build_yearly(2026, None))
    client.assert_not_called()


def test_mislabelled_monthly_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(aggregator, "MONTHLY_DATA_DIR", tmp_path)
    (tmp_path / "202612.json").write_text('{"label":"2026-11","slug":"202611"}', encoding="utf-8")
    with pytest.raises(ValueError, match="202612"):
        aggregator.load_monthly_in_year(2026)


def test_new_year_publication_and_failed_retry(tmp_path, monkeypatch):
    """Run both scheduled entry points without touching the real site or model."""
    class January(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 1, 10, tzinfo=tz)

    for module in (config, aggregator, index_page, summary_pages, build_api):
        for name, path in vars(module).items():
            if name.endswith("_DIR") and path.is_relative_to(config.REPO_ROOT / "docs"):
                monkeypatch.setattr(module, name, tmp_path / path.relative_to(config.REPO_ROOT / "docs"))
    config.ensure_dirs()
    monkeypatch.setattr(sys, "argv", ["report"])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    for entry in (main_monthly, main_yearly):
        monkeypatch.setattr(entry, "datetime", January)

    stories = [item(f"2026-12-{n:02d}") for n in range(2, 12)]
    reports = [
        {"date": row["report_date"], "sections": {"industry": [row]}, "headlines": [row]}
        for row in stories
    ]
    for module in (monthly, yearly):
        monkeypatch.setattr(module, "load_daily_in_range", lambda *_: reports)
        monkeypatch.setattr(module, "make_client", MagicMock())
        monkeypatch.setattr(module, "chat_json", AsyncMock(return_value=summary_for(stories)))

    main_monthly.main()
    main_yearly.main()
    for kind, slug, label in [("monthly", "202612", "2026-12"), ("yearly", "2026", "2026")]:
        data = json.loads((tmp_path / f"data/{kind}/{slug}.json").read_text())
        assert data["label"] == label and data["total_items"] == 10
        assert "事件 9" in (tmp_path / f"{kind}/{slug}.html").read_text()
        assert f"{kind}/{slug}.html" in (tmp_path / "index.html").read_text()
        latest = json.loads((tmp_path / f"api/v1/{kind}/latest.json").read_text())
        assert latest["label"] == label and latest["total_items"] == 10

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    yearly.chat_json.return_value = summary_for(stories[:9])
    with pytest.raises(ValueError, match="10 distinct"):
        main_yearly.main()
    monthly.chat_json.return_value = {"overview": "暂无内容。"}
    with pytest.raises(ValueError, match="overview"):
        main_monthly.main()
    assert snapshot() == before


@pytest.mark.parametrize("rows", [[], [{}], [{"url": "https://example.org", "title": "  "}],
                                  [{"title": "Bad link", "url": "javascript:void(0)"}]])
def test_unusable_daily_cannot_fill_gap(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(aggregator, "DAILY_DATA_DIR", tmp_path)
    for day in range(8, 31):
        write_day(tmp_path, f"2026-05-{day:02d}")
    last = tmp_path / "20260531.json"
    last.write_text(json.dumps({"date": "2026-05-31", "sections": {"industry": rows}}))
    with pytest.raises(ValueError, match="2026-05-31"):
        aggregator.load_daily_in_range(2026, 5)
    write_day(tmp_path, "2026-05-31")
    assert len(aggregator.load_daily_in_range(2026, 5)) == 24
