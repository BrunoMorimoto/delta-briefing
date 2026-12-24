"""Tests for URL normalization, deduplication, and article clustering."""

from __future__ import annotations

from executive_briefing.models import Pillar, RawArticle
from executive_briefing.processing.clustering import (
    cluster_articles,
    deduplicate_articles,
    normalize_url,
)


def _article(source_id: str, title: str, url: str, source_type: str = "wire") -> RawArticle:
    return RawArticle(
        source_id=source_id,
        source_name=source_id.upper(),
        pillar=Pillar.MACRO_MARKETS,
        region="GLOBAL",
        source_type=source_type,  # type: ignore[arg-type]
        title=title,
        url=url,
    )


def test_normalize_url_strips_tracking_and_trailing_slash() -> None:
    raw = (
        "HTTPS://Example.COM/news/rates/"
        "?b=2&utm_source=x&fbclid=123&at_medium=RSS&at_campaign=rss&syn-25a6b1a6=1&a=1#top"
    )
    assert normalize_url(raw) == "https://example.com/news/rates?a=1&b=2"


def test_deduplicate_articles_by_url_and_accented_title() -> None:
    items = [
        _article("s1", "Inflação desacelera no trimestre", "https://a.com/story/"),
        _article("s2", "Outra manchete", "https://a.com/story?utm_medium=rss"),
        _article("s3", "Inflacao desacelera no trimestre!", "https://b.com/other"),
    ]
    unique = deduplicate_articles(items)
    assert len(unique) == 1
    assert unique[0].source_id == "s1"


def test_cluster_articles_groups_and_ranks_multi_source_first() -> None:
    items = [
        _article("solo", "Quantum startup launches new chip", "https://solo.com/1", "tech"),
        _article(
            "fed",
            "Federal Reserve holds interest rate steady citing inflation",
            "https://fed.gov/1",
            "institutional",
        ),
        _article(
            "ft",
            "Federal Reserve holds interest rate steady amid inflation",
            "https://ft.com/1",
            "financial",
        ),
    ]
    clusters = cluster_articles(items, similarity_threshold=0.35)
    assert len(clusters) == 2
    top = clusters[0]
    assert top.source_count == 2
    assert top.source_types == ["financial", "institutional"]
    assert clusters[1].source_count == 1
