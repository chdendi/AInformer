from __future__ import annotations

import asyncio
import logging
import os
from types import SimpleNamespace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx

from ..config import tz
from . import official

log = logging.getLogger(__name__)


RSS_FEEDS: dict[str, dict[str, Any]] = {
    "langchain_blog": {"url": "https://www.langchain.com/blog/rss.xml", "category": "tips"},
    "github_ai": {"url": "https://github.blog/ai-and-ml/feed/", "category": "tips"},
    # 厂商官方
    "openai": {"url": "https://openai.com/news/rss.xml", "category": "industry"},
    "anthropic": {"url": "https://www.anthropic.com/news", "category": "industry", "parse": official.anthropic},
    "deepseek_updates": {"url": "https://api-docs.deepseek.com/updates/", "category": "chinese", "parse": official.deepseek},
    "cursor": {"url": "https://cursor.com/changelog/rss.xml", "category": "industry"},
    "google_ai": {"url": "https://blog.google/technology/ai/rss/", "category": "industry"},
    **{
        f"release/{repo}": {
            "url": f"https://api.github.com/repos/{repo}/releases?per_page=30",
            "alternate": f"https://github.com/{repo}/releases/latest",
            "alternate_parse": official.latest_release,
            "category": "industry", "parse": official.releases, "source": "github_release",
        } for repo in official.REPOSITORIES
    },
    "deepmind": {"url": "https://deepmind.google/blog/rss.xml", "category": "industry"},
    "huggingface_blog": {"url": "https://huggingface.co/blog/feed.xml", "category": "industry"},
    # ai.meta.com 已下线 RSS，改用 Meta 工程博客 AI Research 分类
    "meta_eng_ai": {"url": "https://engineering.fb.com/category/ai-research/feed/", "category": "industry"},
    "google_research": {"url": "https://research.google/blog/rss/", "category": "industry"},
    "nvidia_blog": {"url": "https://blogs.nvidia.com/feed/", "category": "industry"},
    "aws_ml": {"url": "https://aws.amazon.com/blogs/machine-learning/feed/", "category": "industry"},
    # 英文媒体
    "verge_ai": {"url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "category": "industry"},
    "techcrunch_ai": {"url": "https://techcrunch.com/category/artificial-intelligence/feed/", "category": "industry"},
    "venturebeat_ai": {"url": "https://venturebeat.com/category/ai/feed/", "category": "industry"},
    "arstechnica_ai": {"url": "https://feeds.arstechnica.com/arstechnica/index", "category": "industry"},
    "techreview": {"url": "https://www.technologyreview.com/feed/", "category": "industry"},
    "marktechpost": {"url": "https://www.marktechpost.com/feed/", "category": "industry"},
    # 社区 / 聚合
    "hn_ai": {
        "url": "https://hnrss.org/frontpage?points=150&q=AI+OR+LLM+OR+Claude+OR+OpenAI+OR+GPT+OR+Anthropic+OR+DeepSeek",
        "category": "industry",
    },
    # AI 专业媒体（内容密度高，每日必有新稿）
    "the_decoder": {"url": "https://the-decoder.com/feed/", "category": "industry"},
    "wired_ai": {"url": "https://www.wired.com/feed/tag/ai/latest/rss", "category": "industry"},
    # 实践派评论 / 长文
    "latent_space": {"url": "https://www.latent.space/feed", "category": "opinion"},
    "simon_willison": {"url": "https://simonwillison.net/atom/everything/", "category": "opinion"},
    "huyenchip": {"url": "https://huyenchip.com/feed.xml", "category": "opinion"},
    # 观点 / 评论
    "sam_altman": {"url": "https://blog.samaltman.com/posts.atom", "category": "opinion"},
    "import_ai": {"url": "https://importai.substack.com/feed", "category": "opinion"},
    "lesswrong": {"url": "https://www.lesswrong.com/feed.xml?view=curated", "category": "opinion"},
    "thegradient": {"url": "https://thegradient.pub/feed/", "category": "opinion"},
    "interconnects": {"url": "https://www.interconnects.ai/feed", "category": "opinion"},
    "aisnakeoil": {"url": "https://www.aisnakeoil.com/feed.xml", "category": "opinion"},
    "karpathy_blog": {"url": "https://karpathy.github.io/feed.xml", "category": "opinion"},
    "oneusefulthing": {"url": "https://www.oneusefulthing.org/feed", "category": "opinion"},
    # 高产观点写手 — 为 opinion 栏目提供稳定的一手素材
    "gary_marcus": {"url": "https://garymarcus.substack.com/feed", "category": "opinion"},
    "raschka": {"url": "https://magazine.sebastianraschka.com/feed", "category": "opinion"},
    "lilian_weng": {"url": "https://lilianweng.github.io/index.xml", "category": "opinion"},
    # 社区影响力 / 工程实践观点
    "eugene_yan": {"url": "https://eugeneyan.com/rss/", "category": "opinion"},
    "hamel_husain": {"url": "https://hamel.dev/index.xml", "category": "opinion"},
    "jay_alammar": {"url": "https://jalammar.github.io/feed.xml", "category": "opinion"},
    "semianalysis": {"url": "https://www.semianalysis.com/feed/", "category": "opinion"},
    "hn_ai_discussions": {
        "url": "https://hnrss.org/frontpage?points=75&q=AI+OR+LLM+OR+agents+OR+alignment+OR+OpenAI+OR+Anthropic",
        "category": "opinion",
    },
    "lobsters_ai": {"url": "https://lobste.rs/t/ai.rss", "category": "opinion"},
    # Dwarkesh 暂无可用公开 RSS（dwarkesh.com /feed 超时、Substack ID 未公开）
    # 学术
    "hf_papers": {"url": "https://huggingface.co/api/daily_papers", "category": "academic", "parse": official.papers},
    **{
        f"arxiv_{subject.lower()}": {
            "url": f"https://rss.arxiv.org/rss/cs.{subject}",
            "alternate": f"https://export.arxiv.org/rss/cs.{subject}", "category": "academic",
        } for subject in ("AI", "CL", "LG")
    },
    "bair": {"url": "https://bair.berkeley.edu/blog/feed.xml", "category": "academic"},
    # 中文
    # 机器之心已下线 RSS（站点全部返回 HTML 而非 RSS），暂依赖 qbitai/36kr/direct scrape
    "qbitai": {"url": "https://www.qbitai.com/feed", "category": "chinese"},
    "qwen_blog": {"url": "https://qwenlm.github.io/blog/index.xml", "category": "chinese"},
    "leiphone": {"url": "https://www.leiphone.com/feed", "category": "chinese"},
    "sspai": {"url": "https://sspai.com/feed", "category": "chinese"},
    "geekpark": {"url": "https://www.geekpark.net/rss", "category": "chinese"},
    # 游戏 / 科技媒体（可能含 AI 交叉内容，由 LLM 筛选）
    "steam_news": {"url": "https://store.steampowered.com/feeds/news.xml", "category": "industry"},
    "ign": {"url": "https://feeds.feedburner.com/ign/all", "category": "industry"},
    "pcgamer": {"url": "https://www.pcgamer.com/uk/rss/", "category": "industry"},
}

RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}


async def _fetch(client: httpx.AsyncClient, name: str, meta: dict[str, Any]):
    for key in ("url", "alternate"):
        if not (url := meta.get(key)):
            continue
        parser = meta.get("parse" if key == "url" else "alternate_parse")
        headers = RSS_HEADERS if not parser else {}
        if parser is official.releases:
            headers = official.release_headers()
        for attempt in range(2):
            try:
                r = await client.get(url, timeout=12, follow_redirects=True, headers=headers)
                if r.status_code in {429, 500, 502, 503, 504} and attempt == 0:
                    delay = r.headers.get("retry-after", "1")
                    if delay.isdigit() and int(delay) <= 5:
                        await asyncio.sleep(int(delay))
                        continue
                if r.status_code != 200:
                    log.warning("Feed %s -> HTTP %s", name, r.status_code)
                    break
                if parser:
                    parsed = SimpleNamespace(entries=list(parser(r)))
                else:
                    parsed = await asyncio.to_thread(feedparser.parse, r.text)
                if parsed.entries:
                    return name, parsed
                log.warning("Feed %s returned no usable entries", name)
            except httpx.TransportError as exc:
                log.warning("Feed %s transport failure: %s", name, exc)
                if attempt == 0:
                    await asyncio.sleep(1)
                    continue
            except Exception as exc:
                log.warning("Feed %s failed: %r", name, exc)
            break
    return name, None


def _entry_dt(entry: Any, *, published_only: bool) -> datetime | None:
    keys = ("published_parsed",) if published_only else ("published_parsed", "updated_parsed")
    for key in keys:
        val = entry.get(key)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                continue
    return None


async def collect_rss(
    target_date: date,
    *,
    published_only: bool = False,
) -> list[dict[str, Any]]:
    """Collect articles from the issue date and the preceding local calendar day."""
    local_tz = tz()
    first_day = target_date - timedelta(days=1)
    out: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=20) as client:
        results = await asyncio.gather(
            *[_fetch(client, n, m) for n, m in RSS_FEEDS.items()],
            return_exceptions=False,
        )
    failed = [name for name, parsed in results if not parsed]
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"- {target_date} feeds without usable entries: {len(failed)}/{len(results)}"
                         f" ({', '.join(failed) or 'none'})\n")
    for name, parsed in results:
        if not parsed:
            continue
        meta = RSS_FEEDS[name]
        # Newer posts may have pushed the target issue's material past the
        # usual per-feed limit. Check the full feed when filling a gap.
        entries = parsed.entries if published_only else parsed.entries[:25]
        for e in entries:
            dt = _entry_dt(e, published_only=published_only)
            if dt is not None:
                dt = dt.astimezone(local_tz)
                if not first_day <= dt.date() <= target_date:
                    continue
            elif published_only:
                continue
            title = (e.get("title") or "").strip()
            link = (e.get("link") or "").strip()
            if not title or not link.startswith(("http://", "https://")):
                continue
            summary = (e.get("summary") or e.get("description") or "").strip()
            if meta["category"] == "tips" and e.get("content"):
                summary = e["content"][0].get("value") or summary
            out.append({
                "title": title,
                "url": link,
                "snippet": summary[:6000] if meta["category"] == "tips" else summary[:600],
                "source": meta.get("source", name),
                "published_at": dt.isoformat() if dt else "",
                "category_hint": meta["category"],
            })
    log.info("RSS collected %d items", len(out))
    return out
