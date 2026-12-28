from __future__ import annotations

import logging
from calendar import monthrange
from collections import Counter
from datetime import date
from typing import Any

from ..archive import read_reports
from ..config import DAILY_DATA_DIR, MONTHLY_DATA_DIR
from ..links import is_web_url

log = logging.getLogger(__name__)

# Publication started mid-month. Only a genuinely absent issue may be waived.
FIRST_ISSUE = date(2026, 5, 8)
KNOWN_GAPS = {"2026-12-01"}


def _has_publishable_items(report: dict[str, Any]) -> bool:
    sections = report.get("sections", {})
    return any(sections.values()) and all(
        (item.get("title") or "").strip() and is_web_url(item.get("url"))
        and isinstance(item.get("source_name") or "", str)
        for items in sections.values() for item in items
    )


def load_daily_in_range(year: int, month: int | None) -> list[dict[str, Any]]:
    prefix = f"{year:04d}" + (f"{month:02d}" if month is not None else "")
    reports = read_reports(DAILY_DATA_DIR, daily=True, pattern=f"{prefix}*.json")
    expected = {
        issue.isoformat()
        for m in ([month] if month is not None else range(1, 13))
        for day in range(1, monthrange(year, m)[1] + 1)
        if (issue := date(year, m, day)) >= FIRST_ISSUE
    }
    present = {report["date"] for report in reports if _has_publishable_items(report)}
    missing = expected - present
    waived = {
        day for day in missing & KNOWN_GAPS
        if not (DAILY_DATA_DIR / f"{day.replace('-', '')}.json").exists()
    }
    if waived:
        log.warning("Known missing issues: %s. Using %d daily reports", sorted(waived), len(present))
    if missing - waived:
        raise ValueError(f"Missing or invalid daily reports: {sorted(missing - waived)}, refusing to overwrite report")
    return [report for report in reversed(reports) if report["date"] in present]


def load_monthly_in_year(year: int) -> list[dict[str, Any]]:
    reports = []
    for month in range(1, 13):
        slug = f"{year:04d}{month:02d}"
        for report in read_reports(MONTHLY_DATA_DIR, pattern=f"{slug}.json"):
            if report["label"] != f"{year:04d}-{month:02d}" or report.get("slug") != slug:
                raise ValueError(f"Monthly report does not match filename: {slug}")
            reports.append(report)
    return reports


def flatten_items(daily_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for d in daily_reports:
        date_str = d.get("date", "")
        headlines = {
            h["url"] for h in d.get("headlines") or []
            if isinstance(h, dict) and is_web_url(h.get("url"))
        }
        for cat, items in (d.get("sections") or {}).items():
            for it in items or []:
                row = dict(it)
                row.setdefault("category", cat)
                row["report_date"] = date_str
                if row.get("url") in headlines:
                    row["importance"] = "hot"
                out.append(row)
    return out


def top_sources(items: list[dict[str, Any]], n: int = 10) -> list[tuple[str, int]]:
    c = Counter()
    for it in items:
        s = it.get("source_name", "")
        if s:
            c[s] += 1
    return c.most_common(n)


def balanced_sample(
    groups: dict[str, list[dict[str, Any]]], limit: int,
) -> list[dict[str, Any]]:
    """Take one item per period per round, spreading the last round across the range."""
    selected = []
    periods = [groups[key] for key in sorted(groups) if groups[key]]
    depth = 0
    while periods and len(selected) < limit:
        remaining = limit - len(selected)
        if remaining < len(periods):
            periods = [
                periods[round(i * (len(periods) - 1) / (remaining - 1))]
                for i in range(remaining)
            ] if remaining > 1 else [periods[-1]]
        selected.extend(group[depth] for group in periods)
        depth += 1
        periods = [group for group in periods if len(group) > depth]
    return selected


def validate_summary(result: dict[str, Any], urls: set[str], *, yearly: bool = False) -> dict[str, Any]:
    overview = result.get("overview") if isinstance(result, dict) else None
    if not isinstance(overview, str) or not overview.strip() or overview.strip() == "暂无内容。":
        raise ValueError("Missing summary overview, refusing to overwrite report")

    def has_text(row: dict, *fields: str) -> bool:
        return all(isinstance(row.get(key), str) and row[key].strip() for key in fields)

    def verified(rows: Any, *fields: str) -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            return []
        return [
            row for row in rows
            if isinstance(row, dict) and has_text(row, *fields)
            and is_web_url(row.get("url")) and row["url"] in urls
        ]

    themes = []
    raw_themes = result.get("themes")
    for theme in raw_themes if isinstance(raw_themes, list) else []:
        if isinstance(theme, dict) and has_text(theme, "title", "summary"):
            references = verified(theme.get("references"), "label")
            if references:
                themes.append({**theme, "references": references})
    if not themes:
        raise ValueError("No cited themes, refusing to overwrite report")

    milestones = verified(result.get("milestones"), "title", "summary")
    if not milestones:
        raise ValueError("No verified milestones, refusing to overwrite report")
    if yearly:
        titles = {row["title"].strip().casefold() for row in milestones}
        sources = {row["url"] for row in milestones}
        if len(milestones) != 10 or len(titles) != 10 or len(sources) != 10:
            raise ValueError("Expected 10 distinct verified milestones, refusing to overwrite report")
    return {**result, "themes": themes, "milestones": milestones}
