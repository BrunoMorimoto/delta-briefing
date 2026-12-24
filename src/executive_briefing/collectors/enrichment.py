"""Concurrent full-text article enricher using stdlib HTML parsing."""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from executive_briefing.models import RawArticle

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 ExecutiveBriefing/0.2"
)
_SKIP_TAGS = frozenset(
    {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg"}
)
_MAIN_CONTAINER_TAGS = frozenset({"article", "main"})


class _ArticleHTMLParser(HTMLParser):
    """Extracts clean paragraph text while prioritizing <article>/<main> containers."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._main_depth = 0
        self._capture_tag: str | None = None
        self._buffer: list[str] = []
        self.main_paragraphs: list[str] = []
        self.body_paragraphs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower in _MAIN_CONTAINER_TAGS:
            self._main_depth += 1
            return
        if lower == "p" or (lower == "li" and self._main_depth > 0):
            self._flush_buffer()
            self._capture_tag = lower

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower == self._capture_tag:
            self._flush_buffer()
            self._capture_tag = None
        if lower in _MAIN_CONTAINER_TAGS and self._main_depth > 0:
            self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and self._capture_tag is not None:
            self._buffer.append(data)

    def _flush_buffer(self) -> None:
        if not self._buffer:
            return
        text = _WHITESPACE_RE.sub(" ", "".join(self._buffer)).strip()
        self._buffer = []
        if len(text) < 40:
            return
        self.body_paragraphs.append(text)
        if self._main_depth > 0:
            self.main_paragraphs.append(text)


def extract_article_text(html_content: str, max_chars: int = 3000) -> str:
    """Extract clean prose from an HTML document, truncating at max_chars."""
    if not html_content:
        return ""
    parser = _ArticleHTMLParser()
    try:
        parser.feed(html_content)
        parser.close()
    except Exception:
        return ""

    main_text = "\n\n".join(parser.main_paragraphs)
    chosen = main_text if len(main_text) >= 300 else "\n\n".join(parser.body_paragraphs)
    cleaned = chosen.strip()
    if len(cleaned) > max_chars:
        cutoff = cleaned.rfind(" ", 0, max_chars)
        cleaned = (cleaned[:cutoff] if cutoff > max_chars // 2 else cleaned[:max_chars]).rstrip()
        cleaned += "…"
    return cleaned


def _is_fetchable_url(url: str) -> bool:
    parsed = urlsplit(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


class ArticleEnricher:
    """Fetches and extracts readable article bodies for selected triage winners."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_seconds: float = 8.0,
        max_chars: int = 3000,
        min_chars: int = 250,
        max_workers: int = 6,
    ) -> None:
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._max_chars = max_chars
        self._min_chars = min_chars
        self._max_workers = max_workers

    def enrich(self, articles: list[RawArticle]) -> list[RawArticle]:
        """Enrich articles with extracted body text, falling back transparently to RSS."""
        if not articles:
            return []

        already_full = [
            a for a in articles if a.content_source == "full_text" and a.content.strip()
        ]
        needs_fetch = [
            a for a in articles if not (a.content_source == "full_text" and a.content.strip())
        ]
        unique_urls = list(dict.fromkeys(a.url for a in needs_fetch if _is_fetchable_url(a.url)))
        fetched_by_url: dict[str, str] = {}

        if unique_urls:
            if self._client is not None:
                for url in unique_urls:
                    text = self._fetch_single(self._client, url)
                    if text:
                        fetched_by_url[url] = text
            else:
                with httpx.Client(
                    timeout=self._timeout_seconds,
                    follow_redirects=True,
                    headers={"User-Agent": _DEFAULT_USER_AGENT},
                ) as client:
                    with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
                        results = executor.map(
                            lambda target_url: (target_url, self._fetch_single(client, target_url)),
                            unique_urls,
                        )
                        for target_url, text in results:
                            if text:
                                fetched_by_url[target_url] = text

        enriched: list[RawArticle] = []
        fetched_count = 0
        for article in articles:
            if article.content_source == "full_text" and article.content.strip():
                enriched.append(article)
                continue
            body = fetched_by_url.get(article.url)
            if body:
                fetched_count += 1
                enriched.append(
                    article.model_copy(update={"content": body, "content_source": "full_text"})
                )
            else:
                enriched.append(article)

        logger.info(
            "Enriched %d/%d selected article(s) with full text (rss_full=%d, fetched=%d)",
            len(already_full) + fetched_count,
            len(articles),
            len(already_full),
            fetched_count,
        )
        return enriched

    def _fetch_single(self, client: httpx.Client, url: str) -> str:
        try:
            response = client.get(url)
            if response.status_code != 200:
                return ""
            content_type = response.headers.get("content-type", "").lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                return ""
            extracted = extract_article_text(response.text, max_chars=self._max_chars)
            return extracted if len(extracted) >= self._min_chars else ""
        except httpx.HTTPError as exc:
            logger.debug("Skipping full-text enrichment for %s: %s", url, exc)
            return ""
