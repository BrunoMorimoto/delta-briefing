"""URL normalization, deduplication, and Jaccard similarity clustering."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from executive_briefing.models import ArticleCluster, RawArticle

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_TRACKING_PARAM_PREFIXES = (
    "utm_",
    "fbclid",
    "gclid",
    "mc_",
    "ref",
    "at_",
    "syn-",
    "ocid",
    "sref",
    "guccounter",
)

_STOPWORDS = frozenset(
    {
        # Portuguese
        "para",
        "como",
        "mais",
        "sobre",
        "entre",
        "após",
        "apos",
        "pelo",
        "pela",
        "pelos",
        "pelas",
        "isso",
        "essa",
        "esse",
        "este",
        "esta",
        "são",
        "sao",
        "foi",
        "ser",
        "tem",
        "ter",
        "dos",
        "das",
        "nos",
        "nas",
        "com",
        "sem",
        "por",
        "que",
        "uma",
        "uns",
        "umas",
        "ainda",
        "pode",
        "nova",
        "novo",
        "novos",
        "novas",
        # English
        "the",
        "and",
        "for",
        "that",
        "with",
        "from",
        "this",
        "have",
        "will",
        "your",
        "into",
        "about",
        "after",
        "over",
        "more",
        "than",
        "been",
        "were",
        "what",
        "when",
        "said",
        "says",
        "amid",
        "new",
        "its",
        "are",
        "not",
        "but",
        "all",
        "can",
        "how",
        "why",
    }
)


def normalize_url(url: str) -> str:
    """Normalize a URL by removing tracking query params, fragments, and trailing slashes."""
    parsed = urlsplit(url.strip())
    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not key.lower().startswith(_TRACKING_PARAM_PREFIXES)
    ]
    clean_path = parsed.path.rstrip("/")
    return urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            clean_path,
            urlencode(sorted(filtered_params)),
            "",
        )
    )


def _strip_accents(text: str) -> str:
    """Convert accented characters to their ASCII equivalents."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(char for char in normalized if not unicodedata.combining(char))


def tokenize(text: str) -> set[str]:
    """Tokenize text into normalized content keywords for similarity comparison."""
    cleaned = _NON_ALNUM_RE.sub(" ", _strip_accents(text.lower()))
    return {
        token for token in cleaned.split() if len(token) >= 3 and token not in _STOPWORDS
    }


def _normalize_title(title: str) -> str:
    """Normalize a title for exact duplicate detection."""
    cleaned = _NON_ALNUM_RE.sub(" ", _strip_accents(title.lower()))
    return " ".join(cleaned.split())


def deduplicate_articles(articles: list[RawArticle]) -> list[RawArticle]:
    """Remove duplicate articles by normalized URL and normalized title."""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    unique: list[RawArticle] = []

    for article in articles:
        norm_url = normalize_url(article.url)
        norm_title = _normalize_title(article.title)
        if norm_url in seen_urls or (norm_title and norm_title in seen_titles):
            continue
        seen_urls.add(norm_url)
        if norm_title:
            seen_titles.add(norm_title)
        unique.append(article)

    return unique


def _jaccard_similarity(left: set[str], right: set[str]) -> float:
    """Compute Jaccard similarity between two token sets."""
    if not left or not right:
        return 0.0
    union_size = len(left | right)
    if union_size == 0:
        return 0.0
    return len(left & right) / union_size


def cluster_articles(
    articles: list[RawArticle],
    similarity_threshold: float = 0.35,
) -> list[ArticleCluster]:
    """Group related articles across sources and rank multi-source clusters first."""
    unique_articles = deduplicate_articles(articles)
    groups: list[tuple[set[str], list[RawArticle]]] = []

    for article in unique_articles:
        tokens = tokenize(article.title)
        best_index: int | None = None
        best_score = 0.0

        for index, (group_tokens, _group_articles) in enumerate(groups):
            score = _jaccard_similarity(tokens, group_tokens)
            if score >= similarity_threshold and score > best_score:
                best_score = score
                best_index = index

        if best_index is not None:
            existing_tokens, existing_articles = groups[best_index]
            existing_articles.append(article)
            existing_tokens.update(tokens)
        else:
            groups.append((set(tokens), [article]))

    clusters: list[ArticleCluster] = []
    for idx, (_tokens, group_articles) in enumerate(groups, start=1):
        lead = group_articles[0]
        clusters.append(
            ArticleCluster(
                cluster_id=f"cluster-{idx:03d}",
                pillar=lead.pillar,
                representative_title=lead.title,
                articles=group_articles,
            )
        )

    clusters.sort(
        key=lambda cluster: (cluster.source_count, len(cluster.articles)),
        reverse=True,
    )
    return clusters
