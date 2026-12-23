import asyncio
from unittest.mock import AsyncMock

from src.agents import tips
from src.agents.definitions import build_agent_specs
from src.agents.runner import run_agent
from src.main_daily import dedupe_across_sections
from src.render.daily import render_daily
from src.report_health import build_health


ROW = dict(url="https://github.blog/example", title="Tests", source="github_ai",
           published_at="2026-12-23", snippet="Generate small, independent tests and verify each case locally before changes.")
TIP = dict(id=0, title="让助手先写测试", scenario="修改解析器前", steps=["列出边界条件", "生成并运行测试"],
           example="为 <script> 标签写一个测试", url="https://invented.example")


def test_agent_filters_and_renders(monkeypatch):
    model = AsyncMock(return_value={"items": [dict(TIP, id=-1), dict(TIP, steps=[]), TIP, TIP]})
    monkeypatch.setattr(tips, "chat_json", model)
    spec = next(s for s in build_agent_specs("2026-12") if s.key == "tips")
    result = asyncio.run(run_agent(spec, [ROW], {}, "2026-12-23", None, None, rss_only=True))
    item, = result["items"]
    assert item["url"] == ROW["url"]
    assert item["published_at"] == ROW["published_at"]
    sections = dedupe_across_sections({"industry": [ROW], "tips": [item]})
    assert not sections["industry"]
    html = render_daily({"date": "2026-12-23", "sections": sections})
    assert 'id="tips"' in html and "今日精选" in html and "&lt;script&gt;" in html
    assert "invented.example" not in html


def test_old_issues_and_empty_days():
    old = {"date": "2026-12-22"}
    assert 'id="tips"' not in render_daily(old)
    assert build_health([old, {"sections": {"tips": []}}])["sections"]["tips"]["days"] == 1
    assert not tips.candidates([dict(ROW, published_at=""), dict(ROW, url="javascript:0")])
    assert not tips.validate({"items": [dict(TIP, steps=["x", "x"]), dict(TIP, id=True)]}, [ROW])


def test_model_failure_does_not_publish_raw_news(monkeypatch):
    monkeypatch.setattr(tips, "chat_json", AsyncMock(side_effect=ValueError()))
    meta = {}
    assert asyncio.run(tips.select_tips([ROW], [], None, None, meta)) == []
    assert meta["empty_reason"] == "tips_model_error"
