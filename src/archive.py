"""Archive readers shared by report generation, health checks and indexes."""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SECTION_KEYS = ("industry", "opinion", "chinese", "academic", "tips")


def validate_daily(report: Any, slug: str, *, allow_legacy: bool = False) -> None:
    if not isinstance(report, dict) or not isinstance(report.get("date"), str):
        raise ValueError("missing report date")
    issue = date.fromisoformat(report["date"])
    if report["date"] != issue.isoformat() or slug != issue.strftime("%Y%m%d"):
        raise ValueError("date does not match filename")

    meta = report.get("section_meta", {})
    if not isinstance(meta, dict):
        raise ValueError("invalid section_meta")
    for key, row in meta.items():
        if not isinstance(row, dict) or not isinstance(row.get("empty_reason") or "", str):
            raise ValueError(f"invalid section_meta.{key}")
        if row.get("empty_reason") == "dry_run":
            raise ValueError("dry_run placeholder")
    if report.get("lede") == "（dry-run）" or report.get("dry_run") is True:
        raise ValueError("dry_run placeholder")

    if allow_legacy and "sections" not in report:
        return
    sections = report.get("sections")
    if not isinstance(sections, dict) or not any(key in sections for key in SECTION_KEYS):
        raise ValueError("missing daily sections")
    collections = {**sections, "headlines": report.get("headlines") or [], "trending": report.get("trending") or []}
    for key, items in collections.items():
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError(f"invalid items in {key}")
        for item in items:
            if any(item.get(k) is not None and not isinstance(item[k], str) for k in ("url", "title", "importance", "category")):
                raise ValueError(f"invalid field in {key}")


def read_reports(directory: Path, *, daily: bool = False, pattern: str = "*.json") -> list[dict]:
    """Return newest first. Invalid files stay visible in logs and report_health."""
    reports = []
    for path in sorted(directory.glob(pattern), reverse=True):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if daily:
                validate_daily(report, path.stem, allow_legacy=True)
            elif not isinstance(report, dict) or not isinstance(report.get("label"), str):
                raise ValueError("missing summary label")
        except (ValueError, RecursionError) as exc:
            log.warning("Skipping invalid report %s: %s", path, exc)
            continue
        reports.append(report)
    return reports
