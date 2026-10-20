"""Builtin tools: web fetch and web search (no API key required)."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from .registry import REGISTRY

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_FETCH_LIMIT = 60_000


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "template", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0 and data.strip():
            self.chunks.append(data.strip())


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:  # noqa: BLE001 — best effort
        return re.sub(r"<[^>]+>", " ", markup)
    text = "\n".join(parser.chunks)
    return re.sub(r"\n{3,}", "\n\n", text)


@REGISTRY.tool(
    "web_fetch",
    "Fetch a URL and return readable text (HTML is stripped to text).",
    {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "http(s) URL"},
            "max_chars": {"type": "integer", "default": 60000},
        },
        "required": ["url"],
    },
    approval="never",
)
async def web_fetch(ctx, url: str, max_chars: int = _FETCH_LIMIT) -> str:
    if not url.startswith(("http://", "https://")):
        return "[invalid] url must start with http:// or https://"
    limit = int(max_chars or _FETCH_LIMIT)
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True,
                                 headers={"user-agent": _UA}) as client:
        resp = await client.get(url)
        if resp.status_code >= 400:
            return f"[HTTP {resp.status_code}] {url}"
        ctype = resp.headers.get("content-type", "")
        body = resp.text
    if "html" in ctype or body.lstrip()[:1] == "<":
        text = html_to_text(body)
    else:
        text = body
    if len(text) > limit:
        text = text[:limit] + f"\n…[truncated at {limit} chars]"
    return f"# {url} ({resp.status_code})\n{text}"


@REGISTRY.tool(
    "web_search",
    "Search the web (DuckDuckGo, no API key). Returns titles + URLs + snippets.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {"type": "integer", "default": 8},
        },
        "required": ["query"],
    },
    approval="never",
)
async def web_search(ctx, query: str, max_results: int = 8) -> str:
    max_results = max(1, min(int(max_results or 8), 20))
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True,
                                 headers={"user-agent": _UA}) as client:
        resp = await client.get("https://html.duckduckgo.com/html/",
                                params={"q": query})
        if resp.status_code >= 400:
            return f"[search failed] HTTP {resp.status_code}"
        markup = resp.text

    results: list[str] = []
    # DDG html results: <a rel="nofollow" class="result__a" href="...">title</a>
    #   followed by <a class="result__snippet" ...>snippet</a>
    for m in re.finditer(
        r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', markup,
        re.S,
    ):
        href, title = m.group(1), _strip_tags(m.group(2))
        url = _clean_ddg_href(href)
        snip_match = re.search(
            r'class="result__snippet"[^>]*>(.*?)</a>', markup[m.end():m.end() + 3000], re.S)
        snippet = _strip_tags(snip_match.group(1)) if snip_match else ""
        results.append(f"- {title}\n  {url}\n  {snippet}")
        if len(results) >= max_results:
            break

    if not results:
        return f"[no results] for: {query}"
    return f"# Search: {query}\n" + "\n".join(results)


def _strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _clean_ddg_href(href: str) -> str:
    # DDG wraps results: //duckduckgo.com/l/?uddg=<encoded>
    if "uddg=" in href:
        qs = parse_qs(urlparse("https:" + href if href.startswith("//") else href).query)
        if "uddg" in qs:
            return unquote(qs["uddg"][0])
    if href.startswith("//"):
        return "https:" + href
    return href
