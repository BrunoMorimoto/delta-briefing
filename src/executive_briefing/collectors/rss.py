"""Concurrent RSS feed collector with <content:encoded> extraction and source telemetry."""

from __future__ import annotations

import calendar
import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import feedparser
import httpx

from executive_briefing.models import RawArticle, SourceConfig, SourceRunStat

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; ExecutiveBriefing/0.3)"
_MIN_FEED_CONTENT_CHARS = 300
_MAX_FEED_CONTENT_CHARS = 3000


def strip_html(text: str) -> str:
    """Remove HTML tags, unescape entities, and normalize whitespace."""
    if not text:
        return ""
    unescaped = html.unescape(text)
    without_tags = _TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", without_tags).strip()


def _parse_entry_datetime(entry: Any) -> datetime | None:
    """Extract a timezone-aware UTC publication datetime from a feedparser entry."""
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed_struct = entry.get(field)
        if parsed_struct is not None:
            try:
                timestamp = calendar.timegm(parsed_struct)
                return datetime.fromtimestamp(timestamp, tz=UTC)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _extract_entry_content(entry: Any) -> str:
    """Extract full-text prose from RSS <content:encoded> or Atom <content> when available."""
    raw_content = entry.get("content")
    if isinstance(raw_content, list) and raw_content:
        first = raw_content[0]
        if isinstance(first, dict):
            cleaned = strip_html(str(first.get("value", "")))
            if len(cleaned) >= _MIN_FEED_CONTENT_CHARS:
                return cleaned[:_MAX_FEED_CONTENT_CHARS]
    return ""


class RSSCollector:
    """Collects recent articles concurrently from configured RSS feeds with fault isolation."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_seconds: float = 12.0,
        max_items_per_feed: int = 25,
        max_workers: int = 8,
    ) -> None:
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._max_items_per_feed = max_items_per_feed
        self._max_workers = max_workers

    def collect(
        self,
        sources: list[SourceConfig],
        *,
        lookback_hours: int = 24,
        reference_time: datetime | None = None,
    ) -> list[RawArticle]:
        """Fetch enabled RSS feeds and return recent normalized articles."""
        articles, _stats = self.collect_with_stats(
            sources,
            lookback_hours=lookback_hours,
            reference_time=reference_time,
        )
        return articles

    def collect_with_stats(
        self,
        sources: list[SourceConfig],
        *,
        lookback_hours: int = 24,
        reference_time: datetime | None = None,
    ) -> tuple[list[RawArticle], list[SourceRunStat]]:
        """Fetch enabled RSS feeds and return articles alongside per-source telemetry."""
        now = reference_time or datetime.now(tz=UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        cutoff = now - timedelta(hours=lookback_hours)

        enabled_sources = [source for source in sources if source.enabled]
        if not enabled_sources:
            return [], []

        results: list[tuple[list[RawArticle], SourceRunStat]]
        if self._client is not None:
            results = [
                self._fetch_source(self._client, source, cutoff) for source in enabled_sources
            ]
        else:
            with httpx.Client(
                timeout=self._timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": _DEFAULT_USER_AGENT},
            ) as client:
                with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
                    results = list(
                        executor.map(
                            lambda src: self._fetch_source(client, src, cutoff),
                            enabled_sources,
                        )
                    )

        articles: list[RawArticle] = []
        stats: list[SourceRunStat] = []
        for source_articles, stat in results:
            articles.extend(source_articles)
            stats.append(stat)
        return articles, stats

    def _fetch_source(
        self,
        client: httpx.Client,
        source: SourceConfig,
        cutoff: datetime,
    ) -> tuple[list[RawArticle], SourceRunStat]:
        """Fetch and parse a single RSS source, logging and isolating failures."""
        try:
            response = client.get(source.url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            error_msg = str(exc)[:200]
            logger.warning("Failed to fetch RSS feed '%s' (%s): %s", source.id, source.url, exc)
            return (
                [],
                SourceRunStat(
                    source_id=source.id,
                    source_name=source.name,
                    tier=source.tier,
                    status="error",
                    error_message=error_msg,
                ),
            )

        parsed = feedparser.parse(response.text)
        if getattr(parsed, "bozo", False) and not parsed.entries:
            bozo_exc = str(getattr(parsed, "bozo_exception", "unknown parse error"))[:200]
            logger.warning("Malformed RSS feed '%s' (%s): %s", source.id, source.url, bozo_exc)
            return (
                [],
                SourceRunStat(
                    source_id=source.id,
                    source_name=source.name,
                    tier=source.tier,
                    status="error",
                    error_message=bozo_exc,
                ),
            )

        collected: list[RawArticle] = []
        for entry in parsed.entries[: self._max_items_per_feed]:
            title = strip_html(str(entry.get("title", "")))
            link = str(entry.get("link", "")).strip()
            if not title or not link:
                continue

            published_at = _parse_entry_datetime(entry)
            if published_at is not None and published_at < cutoff:
                continue

            raw_summary = str(entry.get("summary") or entry.get("description") or "")
            summary = strip_html(raw_summary)[:500]
            full_content = _extract_entry_content(entry)

            collected.append(
                RawArticle(
                    source_id=source.id,
                    source_name=source.name,
                    pillar=source.pillar,
                    region=source.region,
                    source_type=source.source_type,
                    title=title,
                    url=link,
                    summary=summary,
                    published_at=published_at,
                    content=full_content,
                    content_source="full_text" if full_content else "rss",
                )
            )

        logger.info("Collected %d articles from '%s'", len(collected), source.id)
        return (
            collected,
            SourceRunStat(
                source_id=source.id,
                source_name=source.name,
                tier=source.tier,
                status="ok",
                fetched_count=len(collected),
            ),
        )
