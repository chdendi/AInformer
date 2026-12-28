from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime
from typing import Any

from openai import AsyncOpenAI

from ..config import LLMConfig, tz
from ..llm.client import chat_json, make_client, reset_usage
from ..render.summary_pages import write_yearly
from ..links import is_web_url
from .aggregator import balanced_sample, validate_summary, flatten_items, load_daily_in_range, load_monthly_in_year, top_sources

log = logging.getLogger(__name__)


SYSTEM = (
    "你是一份高质量中文 AI 年报的总编辑。基于过去一年的日报与月报数据，"
    "提炼全年主线脉络与十大事件，撰写一份结构化年报。\n"
    "严格要求：只输出 JSON。所有内容用中文。不允许编造素材外的事件或链接。"
)


def _format_for_prompt(items: list[dict[str, Any]], monthly: list[dict[str, Any]], *, urls: set[str] | None = None) -> str:
    monthly_block = []
    for m in monthly:
        milestones = []
        for event in m.get("milestones") or []:
            if isinstance(event, dict) and is_web_url(event.get("url")):
                milestones.append(f"{event.get('date', '')} {event.get('title', '')} | {event['url']}")
                if urls is not None:
                    urls.add(event["url"])
        monthly_block.append(
            f"### {m.get('label')}\n"
            f"主题: {m.get('tagline','')}\n"
            f"综述: {m.get('overview','')[:400]}\n"
            "里程碑:\n" + "\n".join(milestones)
        )
    monthly_text = "\n\n".join(monthly_block) if monthly_block else "（无月报）"

    months = {}
    for item in items:
        months.setdefault(item.get("report_date", "")[:7], []).append(item)
    for key, group in months.items():
        priority = [it for it in group if it.get("importance") in ("hot", "star")]
        months[key] = priority or group
    # First divide the budget across months, then spread each month's
    # allowance across days so a busy first week cannot consume it all.
    quotas = Counter(it.get("report_date", "")[:7] for it in balanced_sample(months, 200))
    headline_items = []
    for month, count in quotas.items():
        days = {}
        for item in sorted(months[month], key=lambda it: it.get("importance") != "hot"):
            days.setdefault(item.get("report_date", ""), []).append(item)
        headline_items.extend(balanced_sample(days, count))
    headline_items.sort(key=lambda it: it.get("report_date", ""))
    if urls is not None:
        urls.update(it["url"] for it in headline_items if is_web_url(it.get("url")))
    items_block = "\n".join(
        f"- [{it.get('report_date','')}] [{it.get('importance','pin')}] {it.get('title','')} | {it.get('source_name','')} | {it.get('url','')}"
        for it in headline_items
    )

    return f"## 月报概览\n{monthly_text}\n\n## 全年高优资讯（节选 {len(headline_items)} 条）\n{items_block}"


async def synthesize_yearly(
    client: AsyncOpenAI,
    cfg: LLMConfig,
    year: int,
    items: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
) -> dict[str, Any]:
    urls: set[str] = set()
    user = f"""
年份：{year}
全年共有 {len(items)} 条日报资讯，{len(monthly)} 个月报。

数据：

{_format_for_prompt(items, monthly, urls=urls)}

请输出如下 JSON：
{{
  "tagline": "一句话本年主题（< 30 字）",
  "overview": "年度综述：用一段连贯的中文（350-550 字），梳理全年 AI 行业的主线、转折、关键变化",
  "themes": [
    {{"title": "主线主题", "summary": "3-5 句深度描述", "references": [{{"label":"事件简述","url":"URL"}}]}}
  ],
  "milestones": [
    {{"title":"事件标题","summary":"1-2 句描述","date":"YYYY-MM-DD","url":"URL"}}
  ]
}}

要求：
- themes 输出 5-8 条全年主线（如：开源闭源拉锯、Agent 能力突破、训练范式演进、成本与算力变化、监管与版权…）。
- milestones 严格输出年度十大事件（10 条），按时间顺序，每条标题和引用 URL 均不得重复。
- 引用 URL 必须来自素材。
""".strip()
    result = await chat_json(client, cfg, SYSTEM, user, temperature=0.4, max_tokens=5000)
    return validate_summary(result, urls, yearly=True)


def _check_december(year: int, daily: list[dict], monthly: list[dict]) -> None:
    """A late backfill must be included in December before the year is closed."""
    label = f"{year:04d}-12"
    report = next((m for m in monthly if m.get("label") == label), None)
    if not report:
        raise ValueError(f"Missing valid {label} monthly report, refusing to overwrite yearly report")
    december = [d for d in daily if d["date"].startswith(label + "-")]
    expected = [(d["date"], sum(len(rows) for rows in d["sections"].values())) for d in december]
    links = report.get("daily_links")
    if (
        not expected or not isinstance(links, list)
        or not all(isinstance(row, dict) for row in links)
        or [(row.get("date"), row.get("total")) for row in links] != expected
        or report.get("day_count") != len(expected)
        or report.get("total_items") != sum(total for _, total in expected)
    ):
        raise ValueError(f"Stale or incomplete {label} monthly report, regenerate it before the yearly report")

    urls = {item["url"] for item in flatten_items(december) if is_web_url(item.get("url"))}
    try:
        validated = validate_summary(report, urls)
    except ValueError as exc:
        raise ValueError(f"Invalid {label} monthly report: {exc}") from exc
    if validated != report:
        raise ValueError(f"Unverified citations in {label} monthly report, regenerate it before the yearly report")


async def build_yearly(year: int, cfg: LLMConfig) -> dict[str, Any]:
    await reset_usage()
    daily = load_daily_in_range(year, None)
    items = flatten_items(daily)
    archived_months = load_monthly_in_year(year)
    log.info("Yearly %d: %d daily reports, %d items, %d monthly", year, len(daily), len(items), len(archived_months))

    monthly = [
        m for m in archived_months
        if isinstance(m, dict) and isinstance(m.get("overview"), str)
        and m["overview"].strip() not in ("", "暂无内容。")
    ]
    if not items:
        raise ValueError("No daily items, refusing to overwrite yearly report")
    _check_december(year, daily, monthly)
    async with make_client(cfg) as client:
        synth = await synthesize_yearly(client, cfg, year, items, monthly)

    # Historical monthly totals included headlines twice. Recompute from daily rows.
    totals = Counter(item["report_date"][:7] for item in items)
    monthly_links = [
        {
            "label": m.get("label", ""),
            "slug": m.get("slug", ""),
            "tagline": m.get("tagline", ""),
            "total_items": totals[m["label"]],
        }
        for m in archived_months if m.get("label") in totals
    ]

    summary = {
        "year": year,
        "label": str(year),
        "slug": str(year),
        "title": f"{year} 年度 AI 回顾",
        "tagline": synth.get("tagline", ""),
        "overview": synth.get("overview", ""),
        "themes": synth.get("themes", []),
        "milestones": synth.get("milestones", []),
        "monthly_links": monthly_links,
        "month_count": len(totals),
        "total_items": len(items),
        "top_sources": top_sources(items, 15),
        "generated_at": datetime.now(tz()).isoformat(),
    }
    return summary


async def run_yearly(year: int, cfg: LLMConfig) -> None:
    summary = await build_yearly(year, cfg)
    out = write_yearly(summary)
    log.info("Wrote %s", out)
