"""Blizzard hotfix & news watcher for WoW: Forever."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from html import unescape

import httpx


BLIZZARD_NEWS_URL = "https://news.blizzard.com/en-us/world-of-warcraft"
USER_AGENT = "wow-forever-quant/0.1.0 (+https://github.com/redawear/wow-forever-quant)"

FOREVER_KEYWORDS = (
    "forever",
    "hotfix",
    "supply crate",
    "undermine",
    "hyjal",
    "barrow deeps",
    "flask",
    "elixir",
    "auction",
    "hardcore",
)


@dataclass(frozen=True)
class NewsItem:
    url: str
    title: str
    fetched_ts: int
    matched_keywords: tuple[str, ...]


def fetch_blizzard_news(timeout: float = 20.0) -> list[NewsItem]:
    """Fetch Blizzard WoW news headlines and filter for WoW: Forever / hotfix posts."""
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        resp = client.get(BLIZZARD_NEWS_URL)
        resp.raise_for_status()
        html = resp.text

    now_ts = int(time.time())
    seen: set[str] = set()
    items: list[NewsItem] = []

    # Extract article links and nearby titles from Blizzard's news index HTML
    for m in re.finditer(
        r'href="(https://news\.blizzard\.com/en-us/article/[^"]+|/en-us/article/[^"]+)"[^>]*>(.*?)</a>',
        html,
        re.IGNORECASE | re.DOTALL,
    ):
        href = m.group(1)
        if href.startswith("/"):
            href = "https://news.blizzard.com" + href
        if href in seen:
            continue
        body = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", m.group(2), flags=re.IGNORECASE | re.DOTALL)
        raw_title = re.sub(r"<[^>]+>", " ", body)
        title = re.sub(r"\s+", " ", unescape(raw_title)).strip()
        if not title or len(title) < 6:
            continue

        haystack = f"{title} {href}".lower()
        matched = tuple(kw for kw in FOREVER_KEYWORDS if kw in haystack)
        if matched:
            seen.add(href)
            items.append(
                NewsItem(
                    url=href,
                    title=title,
                    fetched_ts=now_ts,
                    matched_keywords=matched,
                )
            )
    return items
