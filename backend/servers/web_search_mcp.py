"""只返回搜索结果摘要。上游超时、页面变化与无结果均明确标记。"""

from __future__ import annotations

import math
import os
import re
from datetime import date
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("web-search", json_response=True)
SEARCH_URL = "https://html.duckduckgo.com/html/"


class ResultParser(HTMLParser):
    """按链接类名提取结果，允许属性换序、额外 CSS 类和内联标签。"""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit
        self.items: list[dict[str, str]] = []
        self.pending: dict[str, str] = {}
        self.field = ""
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a" or len(self.items) >= self.limit:
            return
        self.field = ""
        self.parts.clear()
        props = dict(attrs)
        classes = (props.get("class") or "").split()
        if "result__a" in classes:
            self.pending = {}
            href = props.get("href")
            if href:
                url = urljoin(SEARCH_URL, href)
                if urlparse(url).scheme in ("http", "https"):
                    self.pending["url"] = url
                    self.field = "title"
        elif "result__snippet" in classes and self.pending.get("title"):
            self.field = "snippet"

    def handle_data(self, data):
        if self.field:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.field:
            text = " ".join("".join(self.parts).split())
            self.pending[self.field] = text[:800]
            if self.field == "snippet" and text:
                self.items.append(self.pending)
                self.pending = {}
            self.field = ""


def _search_duckduckgo(query: str, max_results: int) -> list[dict[str, str]]:
    timeout = float(os.getenv("SEARCH_TIMEOUT_SECONDS", "8"))
    if not math.isfinite(timeout) or timeout <= 0:
        timeout = 8
    resp = requests.get(SEARCH_URL, params={"q": query}, timeout=timeout)
    resp.raise_for_status()
    parser = ResultParser(max_results)
    parser.feed(resp.text)
    parser.close()
    return parser.items


def prioritize(items, limit):
    """仅把政府或司法机关链接作为优先来源。搜索摘要的日期只是线索。"""
    known = set()
    primary, other = [], []
    for item in items:
        url = item["url"]
        try:
            parsed = urlparse(url)
            if parsed.hostname in ("duckduckgo.com", "html.duckduckgo.com", "www.duckduckgo.com"):
                url = parse_qs(parsed.query).get("uddg", [""])[0]
                parsed = urlparse(url)
            if (
                not parsed.hostname
                or parsed.scheme not in ("https", "http")
                or parsed.username
                or url in known
            ):
                continue
        except ValueError:
            continue
        known.add(url)
        record = {**item, "url": url}
        if parsed.scheme == "https" and parsed.hostname.endswith(".gov.cn"):
            record["source_type"] = "政务或司法网站，摘要内容需核对原文"
            match = re.search(r"(20\d\d)[-年/.](\d{1,2})[-月/.](\d{1,2})", item["snippet"])
            if match:
                try:
                    day = date(*map(int, match.groups()))
                    if day <= date.today():
                        record["snippet_date"] = day.isoformat()
                except ValueError:
                    pass
            primary.append(record)
        else:
            other.append(record)
    return (primary or other)[:limit]


@mcp.tool()
def web_search(query: str, max_results: int = 5) -> dict[str, object]:
    """Search public information with a short, non-personal query."""
    query = query.strip()
    if not query or len(query) > 256:
        return {"status": "invalid_query", "count": 0, "results": []}
    try:
        limit = max(1, min(int(max_results), 10))
        results = prioritize(_search_duckduckgo(query, min(20, limit * 4)), limit)
    except (requests.RequestException, ValueError):
        # 避免把异常里的完整查询 URL 回传给用户或模型。
        return {"status": "unavailable", "count": 0, "results": []}
    return {
        "status": "ok" if results else "no_results",
        "count": len(results),
        "results": results,
    }


if __name__ == "__main__":
    mcp.run()
