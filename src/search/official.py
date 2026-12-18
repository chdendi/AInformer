"""Normalize dated first-party posts and releases to feed entries."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

REPOSITORIES = (
    "anthropics/claude-code", "openai/codex", "anomalyco/opencode",
    "langchain-ai/langgraph", "openai/openai-agents-python",
    "modelcontextprotocol/servers", "vllm-project/vllm",
    "ggml-org/llama.cpp", "ollama/ollama",
)


def _entry(title: str, link: str, published: str, summary: str = "") -> dict:
    dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
    if not dt.tzinfo:
        dt = dt.replace(tzinfo=timezone.utc)
    return dict(title=title, link=link, published_parsed=dt.utctimetuple(), summary=summary)


def anthropic(response: httpx.Response):
    soup = BeautifulSoup(response.text, "html.parser")
    seen = set()
    for stamp in soup.select("article time"):
        article = stamp.find_parent("article")
        heading = article.select_one("a[href] h2, a[href] h3")
        if not heading:
            continue
        anchor = heading.find_parent("a")
        link = urljoin("https://www.anthropic.com/", anchor["href"])
        if link in seen or not link.startswith("https://www.anthropic.com/"):
            continue
        try:
            day = datetime.strptime(stamp.get_text(strip=True), "%b %d, %Y").date()
        except ValueError:
            continue
        seen.add(link)
        yield _entry(heading.get_text(strip=True), link, day.isoformat(), anchor.get_text(" ", strip=True))


def deepseek(response: httpx.Response):
    soup = BeautifulSoup(response.text, "html.parser")
    for stamp in soup.select('article h2[id^="date-"]'):
        heading = stamp.find_next_sibling()
        if heading and heading.name == "h3":
            title = heading.get_text(strip=True).strip("\u200b")
            link = "https://api-docs.deepseek.com/updates/#" + stamp["id"]
            yield _entry(title, link, stamp["id"][5:])


def papers(response: httpx.Response):
    for item in response.json():
        paper = item["paper"]
        if paper.get("publishedAt"):
            yield _entry(paper["title"], "https://arxiv.org/abs/" + paper["id"],
                         paper["publishedAt"], paper.get("summary") or "")


def releases(response: httpx.Response):
    for release in response.json():
        if release.get("draft") or release.get("prerelease") or not release.get("published_at"):
            continue
        link = release["html_url"]
        if not link.startswith("https://github.com/"):
            continue
        repo = link.split("/releases/")[0].split("/")[-1]
        title = f"{repo} {release['tag_name']}"
        yield _entry(title, link, release["published_at"], release.get("body") or "")


def release_headers() -> dict:
    token = os.environ.get("RELEASES_GITHUB_TOKEN")
    return {"Authorization": f"Bearer {token}"} if token else {}


def latest_release(response: httpx.Response):
    """The /latest redirect selects the repository's latest stable release."""
    if response.url.host != "github.com" or "/releases/tag/" not in response.url.path:
        return
    soup = BeautifulSoup(response.text, "html.parser")
    stamp = soup.select_one("relative-time[datetime]")
    notes = soup.select_one(".markdown-body")
    if stamp:
        repo, tag = response.url.path.split("/releases/tag/", 1)
        yield _entry(f"{repo.split('/')[-1]} {tag}", str(response.url), stamp["datetime"],
                     notes.get_text(" ", strip=True) if notes else "")
