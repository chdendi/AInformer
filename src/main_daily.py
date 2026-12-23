from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from datetime import date, datetime, time, timedelta

from .agents.definitions import build_agent_specs
from .agents.runner import run_all_agents
from .agents.trending_filter import filter_trending_with_llm
from .build_api import build_api
from .config import DAILY_DATA_DIR, DAILY_HTML_DIR, LLMConfig, ensure_dirs, tz
from .dedupe import collect_excluded, dedupe_within, filter_new, load_recent_reports, normalize_title
from .llm.client import get_usage_summary, make_client, reset_usage
from .render.daily import write_daily_html, write_daily_json
from .render.index_page import write_index
from .search.github_trending import fetch_trending
from .search.rss import collect_rss
from .synthesize import synthesize_overview

log = logging.getLogger("ainformer.daily")


# Cross-section dedup priority: smaller number wins.
# Rationale: specialty sections (opinion/community voices, academic papers, benchmark
# numbers) are intrinsically tied to their column's core attribute, so they
# should keep the item. `industry` is the broadest catch-all and is most
# likely to absorb stories that genuinely belong elsewhere, so it goes last.
SECTION_PRIORITY = {
    "tips": 0,
    "opinion": 1,    # view/quote-driven, most exclusive
    "academic": 2,   # paper + benchmark driven
    "chinese": 3,    # regional bucket
    "industry": 4,   # broadest, fallback bucket
}

# Per-section visible card cap. Agents are instructed to return 5-6 candidates
# so cross-section dedup has 1-2 buffer items to absorb before this cap kicks
# in. Lowering this further is safe; raising it requires loosening the prompt.
SECTION_CARD_CAP = 4
TRENDING_FETCH_LIMIT = 20
TRENDING_KEEP = 4
EDITION_TIME = time(9)


class InsufficientDailyMaterial(RuntimeError):
    """The report has no publishable material for its target date."""


def dedupe_across_sections(
    sections: dict[str, list[dict]],
    *,
    return_drops: bool = False,
) -> dict[str, list[dict]] | tuple[dict[str, list[dict]], dict[str, int]]:
    """Drop items that appear in more than one section, keeping the highest-priority section.

    Item identity key is `url` when present, otherwise `normalize_title(title)`.
    Sections are visited in `SECTION_PRIORITY` order (ascending = higher priority);
    the first section to claim a key keeps the item, later sections drop it.

    The output preserves all original section keys (even if a section becomes empty)
    and does not mutate item dicts. Sections not listed in `SECTION_PRIORITY` are
    processed last in their original order, so unknown sections also lose ties to
    known specialty columns.
    """
    seen: set[str] = set()
    result: dict[str, list[dict]] = {k: [] for k in sections}
    drops_by_section: dict[str, int] = {k: 0 for k in sections}

    ordered_keys = sorted(
        sections.keys(),
        key=lambda k: (SECTION_PRIORITY.get(k, 999), k),
    )

    removed = 0
    for key in ordered_keys:
        kept: list[dict] = []
        for item in sections[key]:
            url = (item.get("url") or "").strip()
            if url:
                ident = f"url:{url}"
            else:
                title = item.get("title") or ""
                norm = normalize_title(title)
                if not norm:
                    continue
                ident = f"title:{norm}"
            if ident in seen:
                removed += 1
                drops_by_section[key] += 1
                continue
            seen.add(ident)
            kept.append(item)
        result[key] = kept

    msg = f"Cross-section dedup: removed {removed} duplicates"
    log.info(msg)
    print(msg)
    if return_drops:
        return result, drops_by_section
    return result


def cap_sections(
    sections: dict[str, list[dict]],
    cap: int = SECTION_CARD_CAP,
    *,
    return_drops: bool = False,
) -> dict[str, list[dict]] | tuple[dict[str, list[dict]], dict[str, int]]:
    """Trim each section to at most `cap` items. Order is preserved.

    Items kept are sorted by importance (hot → star → pin) within their
    original ordering so the visible cards skew toward higher-signal entries
    when the agent returns more than `cap` candidates.
    """
    importance_rank = {"hot": 0, "star": 1, "pin": 2}
    capped: dict[str, list[dict]] = {}
    drops_by_section: dict[str, int] = {k: 0 for k in sections}
    dropped_total = 0
    for key, items in sections.items():
        if len(items) <= cap:
            capped[key] = list(items)
            continue
        ranked = sorted(
            enumerate(items),
            key=lambda pair: (importance_rank.get(pair[1].get("importance", "pin"), 2), pair[0]),
        )
        kept = sorted(ranked[:cap], key=lambda pair: pair[0])
        capped[key] = [it for _, it in kept]
        dropped = len(items) - cap
        dropped_total += dropped
        drops_by_section[key] = dropped

    if dropped_total:
        msg = f"Section cap={cap}: dropped {dropped_total} surplus items"
        log.info(msg)
        print(msg)
    if return_drops:
        return capped, drops_by_section
    return capped


def _mark_empty_reason(meta: dict, reason: str) -> None:
    if not meta.get("empty_reason"):
        meta["empty_reason"] = reason
    meta["selection_mode"] = "empty"


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--date", type=date.fromisoformat, help="Target issue date (YYYY-MM-DD)")
    p.add_argument(
        "--check-missing",
        action="store_true",
        help="Fill missing issues only. With no --date, check the last two due issues.",
    )
    p.add_argument("--dedupe-days", type=int, default=7)
    p.add_argument("--dry-run", action="store_true", help="Skip LLM call, write empty placeholder")
    return p.parse_args()


def _record_issue_status(target: date, status: str) -> None:
    log.info("Daily issue %s: %s", target, status)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"- Daily issue **{target}**: {status}\n")


async def check_missing_reports(now: datetime, target: date | None, dedupe_days: int) -> None:
    last_due = now.date()
    if now.time() < EDITION_TIME:
        last_due -= timedelta(days=1)
    dates = (target,) if target else (last_due - timedelta(days=1), last_due)

    if target is None:
        due = datetime.combine(last_due, EDITION_TIME, tzinfo=now.tzinfo)
        minutes = int((now - due).total_seconds() // 60)
        log.info("Checking %s at %s (%d min after issue time)", last_due, now, minutes)

    for issue_date in dates:
        slug = issue_date.strftime("%Y%m%d")
        json_path = DAILY_DATA_DIR / f"{slug}.json"
        html_path = DAILY_HTML_DIR / f"{slug}.html"
        try:
            report = json.loads(json_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            report = None
        if isinstance(report, dict) and report.get("date") == issue_date.isoformat():
            if html_path.is_file() and html_path.stat().st_size:
                _record_issue_status(issue_date, "already archived")
            else:
                write_daily_html(report)
                write_index()
                build_api()
                _record_issue_status(issue_date, "restored HTML from archived JSON")
            continue

        if target is None and issue_date == last_due and minutes >= 30:
            _record_issue_status(issue_date, f"late start by {minutes} minutes")
            if os.getenv("GITHUB_ACTIONS"):
                print(f"::warning::Missing {issue_date} at {now.isoformat()} ({minutes} min late)")
        try:
            await main_async(issue_date, dedupe_days, dry=False)
        except InsufficientDailyMaterial:
            _record_issue_status(issue_date, "missing, no publishable material found")
            if target is not None or issue_date == now.date():
                raise
        else:
            _record_issue_status(issue_date, "generated")


async def main_async(target_date: date, dedupe_days: int, dry: bool) -> None:
    await reset_usage()
    ensure_dirs()

    today_str = target_date.isoformat()
    backfill = target_date < datetime.now(tz()).date()
    log.info("=== Building daily report for %s ===", today_str)

    log.info("Loading last %d daily reports for dedupe...", dedupe_days)
    recent = load_recent_reports(dedupe_days, today=target_date)
    excluded_urls, excluded_titles, excluded_by_cat = collect_excluded(recent)
    log.info(
        "Excluded: %d urls, %d titles (per-cat: %s)",
        len(excluded_urls),
        len(excluded_titles),
        {k: len(v) for k, v in excluded_by_cat.items()},
    )

    month_token = target_date.strftime("%Y-%m")
    specs = build_agent_specs(month_token)

    trending: list[dict] = []
    section_meta: dict[str, dict] = {}

    if dry:
        sections = {s.key: [] for s in specs}
        section_meta = {
            s.key: {
                "section": s.key,
                "selection_mode": "empty",
                "empty_reason": "dry_run",
                "final_count": 0,
            }
            for s in specs
        }
        synth = {"lede": "（dry-run）", "today_theme": "占位", "headlines": []}
    else:
        cfg = LLMConfig.from_env()
        log.info("Collecting RSS pool for %s...", today_str)
        rss_pool = await collect_rss(target_date, published_only=backfill)
        rss_pool = filter_new(rss_pool, excluded_urls, excluded_titles)
        log.info("RSS pool after dedup: %d items", len(rss_pool))
        if backfill and not rss_pool:
            raise InsufficientDailyMaterial(f"No dated RSS material for {today_str}")

        client = make_client(cfg)
        agents = run_all_agents(specs, rss_pool, excluded_by_cat, today_str, client, cfg, rss_only=backfill)
        if backfill:
            agent_results = await agents
            trending_raw = []
        else:
            log.info("Running %d agents + GitHub trending in parallel...", len(specs))
            agent_results, trending_raw = await asyncio.gather(agents, fetch_trending(limit=TRENDING_FETCH_LIMIT))

        source_dates = {item["url"]: item["published_at"] for item in rss_pool if item.get("published_at")}

        sections: dict[str, list] = {}
        for r in agent_results:
            meta = dict(r.get("diagnostics") or {"section": r["key"]})
            items = r["items"]
            if backfill:
                items = [
                    {**item, "published_at": source_dates[url]}
                    for item in items
                    if isinstance(url := item.get("url"), str) and url in source_dates
                ]
            agent_n = len(items)
            items = filter_new(items, excluded_urls, excluded_titles)
            after_hist = len(items)
            items = dedupe_within(items)
            after_within = len(items)
            meta["agent_count"] = agent_n
            meta["after_historical_dedupe_count"] = after_hist
            meta["historical_dedupe_drops"] = agent_n - after_hist
            meta["after_within_dedupe_count"] = after_within
            meta["within_dedupe_drops"] = after_hist - after_within
            if agent_n and not after_hist:
                _mark_empty_reason(meta, "historical_dedupe_dropped_all")
            elif after_hist and not after_within:
                _mark_empty_reason(meta, "within_dedupe_dropped_all")
            log.info(
                "[section:%s] agent=%d → after-historical-dedup=%d (-%d) → after-within-dedup=%d (-%d)",
                r["key"], agent_n, after_hist, agent_n - after_hist,
                after_within, after_hist - after_within,
            )
            sections[r["key"]] = items
            section_meta[r["key"]] = meta

        pre_cross_counts = {key: len(items) for key, items in sections.items()}
        sections, cross_drops = dedupe_across_sections(sections, return_drops=True)
        for key, drops in cross_drops.items():
            meta = section_meta.setdefault(key, {"section": key})
            meta["cross_section_dedupe_drops"] = drops
            meta["after_cross_section_dedupe_count"] = len(sections.get(key, []))
            if pre_cross_counts.get(key, 0) and not sections.get(key):
                _mark_empty_reason(meta, "cross_section_dedupe_dropped_all")

        pre_cap_counts = {key: len(items) for key, items in sections.items()}
        sections, cap_drops = cap_sections(sections, cap=SECTION_CARD_CAP, return_drops=True)
        for key, drops in cap_drops.items():
            meta = section_meta.setdefault(key, {"section": key})
            meta["cap_drops"] = drops
            meta["final_count"] = len(sections.get(key, []))
            if sections.get(key):
                meta["empty_reason"] = ""
            elif not meta.get("empty_reason"):
                if pre_cap_counts.get(key, 0):
                    _mark_empty_reason(meta, "section_cap_dropped_all")
                else:
                    _mark_empty_reason(meta, "no_publishable_items")

        for key, items in sections.items():
            if not items:
                reason = section_meta.get(key, {}).get("empty_reason") or "unknown"
                log.warning("[section:%s] FINAL empty (%s) — investigate section_meta", key, reason)

        if trending_raw:
            log.info("Filtering %d trending repos via LLM...", len(trending_raw))
            trending = await filter_trending_with_llm(client, cfg, trending_raw, keep=TRENDING_KEEP)
            if not trending:
                log.warning("Trending LLM filter returned 0 even though fetch had %d repos", len(trending_raw))
        elif not backfill:
            log.warning("Trending fetch returned empty — skipping trending section (check github_trending logs above)")

        if not any(sections.values()) and not trending:
            raise InsufficientDailyMaterial(f"No publishable items for {today_str}")

        log.info("Synthesizing overview...")
        synth = await synthesize_overview(client, cfg, today_str, sections)
        if backfill:
            included_urls = {item["url"] for items in sections.values() for item in items}
            synth["headlines"] = [
                headline for headline in synth.get("headlines") or []
                if isinstance(headline, dict)
                and isinstance(url := headline.get("url"), str)
                and url in included_urls
            ]

    report = {
        "date": today_str,
        "generated_at": datetime.now(tz()).isoformat(),
        "today_theme": synth.get("today_theme", ""),
        "lede": synth.get("lede", ""),
        "headlines": synth.get("headlines", []),

        "featured_tip": next(iter(sections.get("tips", [])), None),
        "sections": sections,
        "section_meta": section_meta,
        "trending": trending,
    }

    json_path = write_daily_json(report)
    html_path = write_daily_html(report)
    write_index()
    build_api()

    total = sum(len(v) for v in sections.values())
    print(f"\n✅ Daily report generated for {today_str}")
    print(f"   JSON: {json_path.relative_to(json_path.parents[3])}")
    print(f"   HTML: {html_path.relative_to(html_path.parents[3])}")
    print(f"   Total: {total} items + {len(trending)} trending repos")
    for k, v in sections.items():
        hot = sum(1 for it in v if it.get("importance") == "hot")
        print(f"   - {k:>10}: {len(v):>2} items ({hot} hot)")
    if trending:
        print(f"   - {'trending':>10}: {len(trending):>2} repos")

    usage = get_usage_summary()
    print(
        f"   💰 LLM usage: {usage['calls']} calls · "
        f"prompt={usage['prompt_tokens']:,} · completion={usage['completion_tokens']:,}"
    )


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parse_args()
    now = datetime.now(tz())
    # Only the early scheduled run can arrive before today's publication window.
    if args.check_missing and not args.date and os.getenv("DAILY_CRON") == "57 0 * * *":
        wait = (datetime.combine(now.date(), EDITION_TIME, tzinfo=now.tzinfo) - now).total_seconds()
        if 0 < wait <= 180:
            log.info("Waiting %.1fs for the 09:00 issue", wait)
            asyncio.run(asyncio.sleep(wait))
            now = datetime.now(tz())
    target = args.date
    if target is not None and target > now.date():
        raise SystemExit(f"Cannot generate a future issue: {target}")
    if args.check_missing and args.dry_run:
        raise SystemExit("--check-missing and --dry-run cannot be combined")
    try:
        if args.check_missing:
            asyncio.run(check_missing_reports(now, target, args.dedupe_days))
        else:
            asyncio.run(main_async(target or now.date(), args.dedupe_days, args.dry_run))
    except InsufficientDailyMaterial as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
