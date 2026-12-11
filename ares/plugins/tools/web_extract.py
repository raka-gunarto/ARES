"""Reading rendered HTML: visible text, links, and search-result pages (spec §6.6).

Stdlib only. Everything here works on HTML a sandboxed browser already fetched;
nothing in this module touches the network.
"""
from __future__ import annotations

import base64
import html as htmllib
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

from ares.core.utils.logging import get_logger

logger = get_logger(__name__)

# Below this much visible text, a "successful" fetch is almost certainly a bot
# wall, a consent interstitial or a JS-only shell rather than the article. 12 of
# 67 fetches in the live trace came back under 200 chars and were reported as
# ok=True, so the model could not tell "blocked" from "this page is empty" and
# summarised the wall as if it were the content.
MIN_USEFUL_CHARS = 200

# Phrases that identify an interstitial rather than the page that was asked for.
_BLOCK_MARKERS = (
    "enable javascript",
    "javascript is disabled",
    "checking your browser",
    "just a moment",
    "access denied",
    "are you a robot",
    "verify you are human",
    "unusual traffic",
    "captcha",
    "403 forbidden",
    "cookies to continue",
)

MAX_LINKS = 30
_LINK_TEXT_CHARS = 70


class _TextExtractor(HTMLParser):
    """Collect visible text, and the links with their text, from a DOM."""

    _SKIP = {"script", "style", "noscript", "template", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._depth = 0
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._depth += 1
        elif tag == "a":
            self._href = dict(attrs).get("href")
            self._anchor = []

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._depth:
            self._depth -= 1
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._anchor)))
            self._href = None

    def handle_data(self, data):
        if self._depth:
            return
        text = data.strip()
        if text:
            self._chunks.append(text)
            if self._href is not None:
                self._anchor.append(text)

    def text(self) -> str:
        return "\n".join(self._chunks)


def _parse(html: str) -> _TextExtractor | None:
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:  # malformed markup must not fail the tool
        logger.debug("web_extract: HTML parse failed")
        return None
    return parser


def extract_text(html: str) -> str:
    """Reduce a rendered DOM to visible text."""
    parser = _parse(html)
    return html if parser is None else parser.text()


def page_links(html: str, base_url: str, limit: int = MAX_LINKS) -> list[tuple[str, str]]:
    """The page's distinct http(s) links that have visible text, as (text, url).

    Visible text alone drops every link, so a model reading a search-results or
    listing page could see the names of the right pages but not reach them, and
    guessed URLs that 404'd instead (2026-12-11, ticket search).
    """
    parser = _parse(html)
    if parser is None:
        return []
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for href, text in parser.links:
        text = " ".join(text.split())
        if not href or not text or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if urlparse(url).scheme not in ("http", "https") or url in seen:
            continue
        seen.add(url)
        out.append((text[:_LINK_TEXT_CHARS], url))
        if len(out) >= limit:
            break
    return out


def looks_blocked(text: str) -> bool:
    """True if the rendered text is an interstitial rather than page content."""
    stripped = (text or "").strip()
    if len(stripped) < MIN_USEFUL_CHARS:
        return True
    lowered = stripped[:1500].lower()
    return any(marker in lowered for marker in _BLOCK_MARKERS)


# --- Search-result pages -----------------------------------------------------

def _clean(fragment: str) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


_DDG_BLOCK = re.compile(r'<div class="result results_links[^"]*"')
_DDG_TITLE = re.compile(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_DDG_SNIPPET = re.compile(r'class="result__snippet"[^>]*>(.*?)</a>', re.S)


def parse_duckduckgo(html: str) -> list[dict]:
    """Organic results from html.duckduckgo.com, ads skipped."""
    starts = [m.start() for m in _DDG_BLOCK.finditer(html)] + [len(html)]
    results = []
    for a, b in zip(starts, starts[1:]):
        block = html[a:b]
        if "result--ad" in block[:200]:
            continue
        title = _DDG_TITLE.search(block)
        if not title:
            continue
        href = htmllib.unescape(title.group(1))
        target = parse_qs(urlparse(urljoin("https://duckduckgo.com", href)).query).get("uddg")
        url = target[0] if target else href
        if "duckduckgo.com/y.js" in url or not url.startswith("http"):
            continue
        snippet = _DDG_SNIPPET.search(block)
        results.append({"title": _clean(title.group(2)), "url": url,
                        "snippet": _clean(snippet.group(1)) if snippet else ""})
    return results


_BING_BLOCK = re.compile(r'<li class="b_algo"')
_BING_TITLE = re.compile(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_BING_SNIPPET = re.compile(r'<p[^>]*>(.*?)</p>', re.S)


def _bing_target(href: str) -> str:
    """Bing wraps results in /ck/a?...&u=a1<base64url of the target>."""
    if "bing.com/ck/a" not in href:
        return href
    u = parse_qs(urlparse(href).query).get("u", [""])[0]
    if u.startswith("a1"):
        raw = u[2:]
        try:
            return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            pass
    return href


def parse_bing(html: str) -> list[dict]:
    """Organic results from www.bing.com/search."""
    starts = [m.start() for m in _BING_BLOCK.finditer(html)] + [len(html)]
    results = []
    for a, b in zip(starts, starts[1:]):
        block = html[a:b]
        title = _BING_TITLE.search(block)
        if not title:
            continue
        url = _bing_target(htmllib.unescape(title.group(1)))
        if not url.startswith("http"):
            continue
        snippet = _BING_SNIPPET.search(block)
        results.append({"title": _clean(title.group(2)), "url": url,
                        "snippet": _clean(snippet.group(1)) if snippet else ""})
    return results
