"""Stage 6 deterministic quality gate (URLs, confidence, clichés, numbers, read time)."""

from __future__ import annotations

import calendar
import logging
import re
from datetime import date

from executive_briefing.models import BriefingTopic, DailyBriefing, MarketIndicator, RawArticle
from executive_briefing.processing.clustering import normalize_url

logger = logging.getLogger(__name__)

_DEFAULT_SINGLE_SOURCE_NOTE = "Baseado em fonte única; aguardar confirmação independente."
_OFFICIAL_PRIMARY_SOURCE_NOTE = "Fonte oficial primária."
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
_PT_MONTHS: dict[str, int] = {
    "janeiro": 1,
    "jan": 1,
    "fevereiro": 2,
    "fev": 2,
    "março": 3,
    "marco": 3,
    "mar": 3,
    "abril": 4,
    "abr": 4,
    "maio": 5,
    "mai": 5,
    "junho": 6,
    "jun": 6,
    "julho": 7,
    "jul": 7,
    "agosto": 8,
    "ago": 8,
    "setembro": 9,
    "set": 9,
    "outubro": 10,
    "out": 10,
    "novembro": 11,
    "nov": 11,
    "dezembro": 12,
    "dez": 12,
}
_MONTH_NAMES_PATTERN = "|".join(sorted(_PT_MONTHS.keys(), key=len, reverse=True))
_DATE_CAPTURE_PATTERN = (
    rf"(?:(?P<day>\d{{1,2}})\s+de\s+)?(?P<month>{_MONTH_NAMES_PATTERN})\s+de\s+(?P<year>20\d{{2}})"
    r"|(?P<br_day>\d{1,2})/(?P<br_month>\d{1,2})/(?P<br_year>20\d{2})"
)
_DIRECT_PROSPECTIVE_RE = re.compile(
    rf"\b(?:prorrogad[oa]s?|estendid[oa]s?|adiad[oa]s?|previst[oa]s?|agendad[oa]s?|marcad[oa]s?"
    rf"|entra(?:r[aá]|m)?\s+em\s+vigor|vig[eê]ncia|a\s+partir\s+de|expira(?:r[aá])?|vence(?:r[aá])?)"
    rf"\s+(?:at[eé]|para|em)?\s*(?:o\s+dia\s+|1º\s+)?(?:{_DATE_CAPTURE_PATTERN})",
    re.IGNORECASE,
)
_VERBAL_EXTENSION_RE = re.compile(
    rf"\b(?:prorrog\w*|estend\w*|estender|prorrogar|prazo|vigor\w*)"
    rf"[^.;\n]{{0,60}}?\bat[eé]\s+(?:o\s+dia\s+)?(?:{_DATE_CAPTURE_PATTERN})",
    re.IGNORECASE,
)


def _extract_match_date(match: re.Match[str]) -> date | None:
    """Resolve a regex date match to a concrete date (last day of month if day is omitted)."""
    br_year = match.group("br_year")
    if br_year is not None:
        year = int(br_year)
        month = int(match.group("br_month"))
        day = int(match.group("br_day"))
        try:
            return date(year, month, day)
        except ValueError:
            return None

    year_str = match.group("year")
    month_str = match.group("month")
    if not year_str or not month_str:
        return None
    year = int(year_str)
    month = _PT_MONTHS.get(month_str.lower())
    if month is None:
        return None
    day_str = match.group("day")
    if day_str:
        day = int(day_str)
    else:
        day = calendar.monthrange(year, month)[1]
    try:
        return date(year, month, day)
    except ValueError:
        return None


def detect_temporal_contradictions(text: str, edition_date: date) -> list[str]:
    """Detect prospective Portuguese expressions referencing dates strictly before edition_date."""
    if not text:
        return []
    found: list[str] = []
    seen_spans: set[tuple[int, int]] = set()
    for pattern in (_DIRECT_PROSPECTIVE_RE, _VERBAL_EXTENSION_RE):
        for match in pattern.finditer(text):
            span = match.span()
            if span in seen_spans:
                continue
            parsed_date = _extract_match_date(match)
            if parsed_date is not None and parsed_date < edition_date:
                seen_spans.add(span)
                snippet = " ".join(match.group(0).split())
                found.append(
                    f"Temporal contradiction: '{snippet}' is before edition_date "
                    f"{edition_date.isoformat()}"
                )
    return found


def _parse_pt_number(raw_token: str) -> tuple[float, bool, bool] | None:
    """Parse a pt-BR numeric token into (value, has_decimal, is_percent)."""
    is_percent = "%" in raw_token
    cleaned = raw_token.rstrip("%").strip(".,")
    if not cleaned:
        return None
    has_decimal = False
    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            normalized = cleaned.replace(".", "").replace(",", ".")
            has_decimal = True
        else:
            normalized = cleaned.replace(",", "")
            has_decimal = "." in normalized
    elif "," in cleaned:
        normalized = cleaned.replace(",", ".")
        has_decimal = True
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts) > 1 and all(len(part) == 3 for part in parts[1:]):
            normalized = "".join(parts)
            has_decimal = False
        else:
            normalized = cleaned
            has_decimal = True
    else:
        normalized = cleaned
    try:
        return float(normalized), has_decimal, is_percent
    except ValueError:
        return None


def _extract_flexible_floats(text: str) -> list[float]:
    """Extract numeric values from multilingual source text supporting PT and EN notation."""
    values: list[float] = []
    for token in _NUMBER_TOKEN_RE.findall(text):
        cleaned = token.rstrip("%").strip(".,")
        if not cleaned:
            continue
        candidates: list[str] = []
        if "." in cleaned and "," in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                candidates.append(cleaned.replace(".", "").replace(",", "."))
            else:
                candidates.append(cleaned.replace(",", ""))
        elif "," in cleaned:
            candidates.append(cleaned.replace(",", "."))
            parts = cleaned.split(",")
            if len(parts) > 1 and all(len(part) == 3 for part in parts[1:]):
                candidates.append("".join(parts))
        elif "." in cleaned:
            candidates.append(cleaned)
            parts = cleaned.split(".")
            if len(parts) > 1 and all(len(part) == 3 for part in parts[1:]):
                candidates.append("".join(parts))
        else:
            candidates.append(cleaned)
        for cand in candidates:
            try:
                values.append(float(cand))
            except ValueError:
                continue
    return values


def detect_ungrounded_numbers(
    topic: BriefingTopic,
    source_articles: list[RawArticle],
    indicators: list[MarketIndicator],
) -> list[str]:
    """Flag numeric claims in topic.bluf/facts absent from source_articles and indicators."""
    source_chunks: list[str] = []
    for article in source_articles:
        for field_val in (article.title, article.summary, article.content):
            if field_val and field_val.strip():
                source_chunks.append(field_val)
    if not source_chunks:
        return []

    source_values = _extract_flexible_floats(" ".join(source_chunks))
    for ind in indicators:
        source_values.append(float(ind.value))
        if ind.delta:
            source_values.extend(_extract_flexible_floats(ind.delta))

    claim_text = " ".join([topic.bluf, *topic.facts])
    ungrounded: list[str] = []
    seen_tokens: set[str] = set()
    for raw_token in _NUMBER_TOKEN_RE.findall(claim_text):
        token = raw_token.strip(".,")
        if not token or token in seen_tokens:
            continue
        parsed = _parse_pt_number(token)
        if parsed is None:
            continue
        val, has_decimal, is_percent = parsed
        # Skip bare 4-digit years and small integers without decimals or %.
        if not has_decimal and not is_percent and (2000 <= val <= 2099 or abs(val) < 10):
            continue
        matched = any(
            abs(val - src) <= max(1e-6, 0.015 * max(abs(val), abs(src)))
            for src in source_values
        )
        if not matched:
            seen_tokens.add(token)
            ungrounded.append(token)
    return sorted(ungrounded)


def collect_topic_critical_issues(
    topic: BriefingTopic,
    edition_date: date,
    source_articles: list[RawArticle],
    indicators: list[MarketIndicator],
) -> list[str]:
    """Return critical factual, temporal, or language issues for a single topic."""
    issues: list[str] = []
    full_text = _topic_text(topic)
    issues.extend(detect_temporal_contradictions(full_text, edition_date))
    if _looks_predominantly_english(full_text):
        issues.append(f"Non-Portuguese (English) content detected in topic '{topic.title}'")
    ungrounded = detect_ungrounded_numbers(topic, source_articles, indicators)
    if ungrounded:
        issues.append(
            f"Ungrounded number(s) in topic '{topic.title}' not found in sources: "
            f"{', '.join(ungrounded)}"
        )
    return issues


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
    for item in briefing.next_week_agenda:
        chunks.append(item.event)
        chunks.append(item.why_it_matters)
    word_count = sum(len(chunk.split()) for chunk in chunks if chunk)
    return max(1, round(word_count / _WORDS_PER_MINUTE))


def audit_briefing(
    briefing: DailyBriefing,
    allowed_articles: list[RawArticle],
) -> DailyBriefing:
    """Validate URLs, disclosures, clichés, language, dates, numbers, and read time."""
    allowed_by_url: dict[str, list[RawArticle]] = {}
    for article in allowed_articles:
        if article.url:
            norm = normalize_url(article.url)
            allowed_by_url.setdefault(norm, []).append(article)
    allowed_urls = set(allowed_by_url.keys())
    warnings: list[str] = list(briefing.quality_warnings)

    audited_topics: list[BriefingTopic] = []
    for topic in briefing.topics:
        valid_sources = []
        matched_articles: list[RawArticle] = []
        for citation in topic.sources:
            norm_url = normalize_url(citation.url) if citation.url else ""
            if not allowed_urls or norm_url in allowed_urls:
                valid_sources.append(citation)
                if norm_url in allowed_by_url:
                    matched_articles.extend(allowed_by_url[norm_url])
            else:
                msg = f"Removed unverified URL from topic '{topic.title}': {citation.url}"
                logger.warning(msg)
                warnings.append(msg)

        distinct_sources = {c.source_name.strip().lower() for c in valid_sources if c.source_name}
        is_institutional_only = bool(matched_articles) and all(
            a.source_type == "institutional" for a in matched_articles
        )
        confidence_note = topic.confidence_note
        if len(distinct_sources) < 2:
            if is_institutional_only:
                confidence_note = _OFFICIAL_PRIMARY_SOURCE_NOTE
            elif not confidence_note:
                confidence_note = _DEFAULT_SINGLE_SOURCE_NOTE
        elif confidence_note in {_DEFAULT_SINGLE_SOURCE_NOTE, _OFFICIAL_PRIMARY_SOURCE_NOTE}:
            confidence_note = None

        narrative_blob = " ".join(
            [topic.bluf, topic.why_it_matters, *topic.executive_implications]
        ).lower()
        for phrase in _BOILERPLATE_PHRASES:
            if phrase in narrative_blob:
                msg = f"Boilerplate phrasing detected in topic '{topic.title}': '{phrase}'"
                logger.warning(msg)
                warnings.append(msg)

        full_topic_text = _topic_text(topic)
        if _looks_predominantly_english(full_topic_text):
            msg = f"Non-Portuguese (English) content detected in topic '{topic.title}'"
            logger.warning(msg)
            warnings.append(msg)

        for temp_issue in detect_temporal_contradictions(full_topic_text, briefing.edition_date):
            msg = f"{temp_issue} (topic '{topic.title}')"
            logger.warning(msg)
            warnings.append(msg)

        ungrounded = detect_ungrounded_numbers(topic, matched_articles, briefing.indicators)
        if ungrounded:
            msg = (
                f"Ungrounded number(s) in topic '{topic.title}' not found in sources: "
                f"{', '.join(ungrounded)}"
            )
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
            radar_text = f"{note.title} {note.summary}"
            if _looks_predominantly_english(radar_text):
                msg = f"Non-Portuguese (English) content detected in radar '{note.title}'"
                logger.warning(msg)
                warnings.append(msg)
            for temp_issue in detect_temporal_contradictions(radar_text, briefing.edition_date):
                msg = f"{temp_issue} (radar '{note.title}')"
                logger.warning(msg)
                warnings.append(msg)
            audited_radar.append(note)
        else:
            msg = f"Removed unverified URL from radar '{note.title}': {note.url}"
            logger.warning(msg)
            warnings.append(msg)

    for item in briefing.next_week_agenda:
        agenda_text = f"{item.window} {item.event} {item.why_it_matters}"
        if _looks_predominantly_english(agenda_text):
            msg = f"Non-Portuguese (English) content detected in agenda '{item.event}'"
            logger.warning(msg)
            warnings.append(msg)
        for temp_issue in detect_temporal_contradictions(agenda_text, briefing.edition_date):
            msg = f"{temp_issue} (agenda '{item.event}')"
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
