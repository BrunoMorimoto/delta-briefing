"""Stage 6 deterministic quality gate (URLs, confidence, clichés, numbers, read time)."""

from __future__ import annotations

import logging
import re

from executive_briefing.models import BriefingTopic, DailyBriefing, RawArticle
from executive_briefing.processing.clustering import normalize_url

logger = logging.getLogger(__name__)

_DEFAULT_SINGLE_SOURCE_NOTE = "Baseado em fonte única; aguardar confirmação independente."
_WORDS_PER_MINUTE = 190
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*%?")
_WORD_TOKEN_RE = re.compile(r"[a-zà-ÿ]+")
_EN_FUNCTION_WORDS = frozenset(
    {
        "the",
        "and",
        "that",
        "with",
        "from",
        "this",
        "were",
        "have",
        "will",
        "would",
        "their",
        "which",
        "about",
        "after",
        "into",
        "amid",
        "said",
        "says",
        "over",
        "been",
    }
)
_PT_FUNCTION_WORDS = frozenset(
    {
        "que",
        "para",
        "com",
        "uma",
        "dos",
        "das",
        "nos",
        "nas",
        "por",
        "mais",
        "como",
        "sobre",
        "entre",
        "após",
        "pelo",
        "pela",
        "foi",
        "são",
        "ser",
        "tem",
    }
)
_BOILERPLATE_PHRASES = (
    "exige monitoramento constante",
    "tende a influenciar prioridades",
    "pode gerar impactos no setor",
    "requer atenção dos gestores",
)


def extract_key_numbers(text: str) -> set[str]:
    """Extract normalized numeric tokens (percentages, amounts, years) for grounding checks."""
    found: set[str] = set()
    for token in _NUMBER_TOKEN_RE.findall(text):
        cleaned = token.strip(".,")
        if not cleaned:
            continue
        digits_only = re.sub(r"[^0-9]", "", cleaned)
        # Focus on meaningful figures (skip single-digit bullet noise like 1/2).
        if len(digits_only) >= 2 or "%" in cleaned:
            found.add(cleaned.replace(".", ""))
    return found


def _looks_predominantly_english(text: str) -> bool:
    """Return True when text contains markedly more English than Portuguese function words."""
    words = _WORD_TOKEN_RE.findall(text.lower())
    if not words:
        return False
    en_hits = sum(1 for word in words if word in _EN_FUNCTION_WORDS)
    pt_hits = sum(1 for word in words if word in _PT_FUNCTION_WORDS)
    return en_hits >= 4 and en_hits > pt_hits * 2


def _topic_text(topic: BriefingTopic) -> str:
    parts: list[str] = [topic.title, topic.bluf, *topic.facts, topic.why_it_matters]
    for p in topic.perspectives:
        parts.append(p.argument)
    parts.extend(topic.executive_implications)
    parts.append(topic.what_to_watch)
    return " ".join(parts)


def check_number_preservation(before: BriefingTopic, after: BriefingTopic) -> list[str]:
    """Return key numeric tokens present in `before` that disappeared in `after`."""
    before_nums = extract_key_numbers(_topic_text(before))
    after_nums = extract_key_numbers(_topic_text(after))
    return sorted(before_nums - after_nums)


def _estimate_read_minutes(briefing: DailyBriefing) -> int:
    chunks: list[str] = [briefing.headline]
    chunks.extend(briefing.executive_summary)
    for topic in briefing.topics:
        chunks.append(_topic_text(topic))
        for p in topic.perspectives:
            chunks.append(p.viewpoint)
    for note in briefing.radar:
        chunks.append(note.title)
        chunks.append(note.summary)
    word_count = sum(len(chunk.split()) for chunk in chunks if chunk)
    return max(1, round(word_count / _WORDS_PER_MINUTE))


def audit_briefing(
    briefing: DailyBriefing,
    allowed_articles: list[RawArticle],
) -> DailyBriefing:
    """Validate URLs, enforce single-source disclosures, detect clichés, and estimate read time."""
    allowed_urls = {normalize_url(article.url) for article in allowed_articles if article.url}
    warnings: list[str] = list(briefing.quality_warnings)

    audited_topics: list[BriefingTopic] = []
    for topic in briefing.topics:
        valid_sources = []
        for citation in topic.sources:
            if not allowed_urls or normalize_url(citation.url) in allowed_urls:
                valid_sources.append(citation)
            else:
                msg = f"Removed unverified URL from topic '{topic.title}': {citation.url}"
                logger.warning(msg)
                warnings.append(msg)

        distinct_sources = {c.source_name.strip().lower() for c in valid_sources if c.source_name}
        confidence_note = topic.confidence_note
        if len(distinct_sources) < 2 and not confidence_note:
            confidence_note = _DEFAULT_SINGLE_SOURCE_NOTE

        narrative_blob = " ".join(
            [topic.bluf, topic.why_it_matters, *topic.executive_implications]
        ).lower()
        for phrase in _BOILERPLATE_PHRASES:
            if phrase in narrative_blob:
                msg = f"Boilerplate phrasing detected in topic '{topic.title}': '{phrase}'"
                logger.warning(msg)
                warnings.append(msg)

        if _looks_predominantly_english(_topic_text(topic)):
            msg = f"Non-Portuguese (English) content detected in topic '{topic.title}'"
            logger.warning(msg)
            warnings.append(msg)

        audited_topics.append(
            topic.model_copy(
                update={
                    "sources": valid_sources,
                    "confidence_note": confidence_note,
                }
            )
        )

    audited_radar = []
    for note in briefing.radar:
        if not allowed_urls or normalize_url(note.url) in allowed_urls:
            if _looks_predominantly_english(f"{note.title} {note.summary}"):
                msg = f"Non-Portuguese (English) content detected in radar '{note.title}'"
                logger.warning(msg)
                warnings.append(msg)
            audited_radar.append(note)
        else:
            msg = f"Removed unverified URL from radar '{note.title}': {note.url}"
            logger.warning(msg)
            warnings.append(msg)

    updated = briefing.model_copy(
        update={
            "topics": audited_topics,
            "radar": audited_radar,
            "quality_warnings": warnings,
        }
    )
    read_minutes = _estimate_read_minutes(updated)
    return updated.model_copy(update={"estimated_read_minutes": read_minutes})
