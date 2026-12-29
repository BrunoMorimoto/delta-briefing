"""Parallel per-topic briefing synthesizer (Orchestrator-Workers + legacy cluster path)."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from executive_briefing.models import (
    AgendaItem,
    ArticleCluster,
    BriefingTopic,
    DailyBriefing,
    MarketIndicator,
    Pillar,
    RadarNote,
    RawArticle,
    SourceCitation,
)
from executive_briefing.processing.clustering import normalize_url
from executive_briefing.processing.triage import TriagedBundle
from executive_briefing.synthesis.auditor import audit_briefing
from executive_briefing.synthesis.base import LLMProvider, SynthesisError

logger = logging.getLogger(__name__)

DEFAULT_PROMPT_PATH = Path("prompts/anti_bias_briefing.md")
DEFAULT_TOPIC_PROMPT_PATH = Path("prompts/topic_worker.md")
DEFAULT_RADAR_PROMPT_PATH = Path("prompts/radar_worker.md")
DEFAULT_CORRECTOR_PROMPT_PATH = Path("prompts/topic_corrector.md")
DEFAULT_WEEKLY_PROMPT_PATH = Path("prompts/weekly_synthesis.md")


class _RadarPayload(BaseModel):
    radar: list[RadarNote] = Field(default_factory=list)


class _WeeklySynthesisPayload(BaseModel):
    headline: str = Field(min_length=1)
    executive_summary: list[str] = Field(default_factory=list)
    topics: list[BriefingTopic] = Field(default_factory=list)
    radar: list[RadarNote] = Field(default_factory=list)
    next_week_agenda: list[AgendaItem] = Field(default_factory=list)


_VALID_PILLARS = frozenset(p.value for p in Pillar)
_VALID_REGIONS = frozenset({"BR", "GLOBAL", "BR_GLOBAL"})
_JSON_REPAIR_NOTE = (
    "\n\nCRITICAL JSON/SCHEMA CORRECTION: Your previous response returned invalid JSON "
    "or failed schema validation. Return ONLY a single valid JSON object matching the "
    "exact requested schema, with no trailing commas and no extra text after the closing brace."
)
_WEEKLY_SCHEMA_REPAIR_NOTE = (
    "\n\nCRITICAL SCHEMA CORRECTION: Your previous JSON failed validation. "
    "Return STRICT JSON with top-level keys `headline` (non-empty str), "
    "`executive_summary` (list[str]), `topics` (list of BriefingTopic objects with "
    "`pillar`, `region`, `title`, `bluf`, non-empty `facts`, `sources`), "
    "`radar` (list of RadarNote), and `next_week_agenda` (list of `{window, event, "
    "why_it_matters, pillar}`)."
)


def _normalize_weekly_payload(raw: Any) -> dict[str, Any]:
    """Normalize common LLM alias drifts in weekly synthesis JSON before validation."""
    if not isinstance(raw, dict):
        return {}
    headline = str(raw.get("headline") or raw.get("title") or "").strip()
    raw_summary = (
        raw.get("executive_summary")
        if raw.get("executive_summary") is not None
        else raw.get("summary")
    )
    if isinstance(raw_summary, list):
        executive_summary = [str(item).strip() for item in raw_summary if str(item).strip()]
    elif isinstance(raw_summary, str) and raw_summary.strip():
        executive_summary = [raw_summary.strip()]
    else:
        executive_summary = []

    topics: list[dict[str, Any]] = []
    for item in raw.get("topics") or []:
        if not isinstance(item, dict):
            continue
        pillar = str(item.get("pillar", "")).strip().lower()
        pillar = pillar if pillar in _VALID_PILLARS else Pillar.MACRO_MARKETS.value
        region = str(item.get("region", "")).strip().upper()
        region = region if region in _VALID_REGIONS else "GLOBAL"
        status = str(item.get("status", "new")).strip().lower()
        status = status if status in {"new", "evolving"} else "new"
        title = str(item.get("title") or item.get("canonical_title") or "").strip()
        bluf = str(item.get("bluf") or item.get("summary") or "").strip()
        raw_facts = item.get("facts")
        facts = (
            [str(f).strip() for f in raw_facts if str(f).strip()]
            if isinstance(raw_facts, list)
            else []
        )
        if not facts and bluf:
            facts = [bluf]
        if not title or not facts:
            continue
        topics.append(
            {
                **item,
                "pillar": pillar,
                "region": region,
                "status": status,
                "title": title,
                "bluf": bluf,
                "facts": facts,
            }
        )

    radar: list[dict[str, Any]] = []
    for item in raw.get("radar") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        summary = str(item.get("summary") or item.get("bluf") or "").strip()
        url = str(item.get("url") or "").strip()
        source_name = str(item.get("source_name") or "").strip()
        if not (title and summary and url and source_name):
            continue
        pillar = str(item.get("pillar", "")).strip().lower()
        pillar = pillar if pillar in _VALID_PILLARS else Pillar.MACRO_MARKETS.value
        radar.append(
            {
                "pillar": pillar,
                "title": title,
                "summary": summary,
                "source_name": source_name,
                "url": url,
            }
        )

    agenda: list[dict[str, Any]] = []
    for item in raw.get("next_week_agenda") or []:
        if not isinstance(item, dict):
            continue
        window = str(item.get("window") or item.get("date") or "Próximos dias").strip()
        event = str(item.get("event") or item.get("title") or "").strip()
        why = str(item.get("why_it_matters") or item.get("summary") or "").strip()
        if not event:
            continue
        pillar = str(item.get("pillar", "")).strip().lower()
        pillar = pillar if pillar in _VALID_PILLARS else Pillar.MACRO_MARKETS.value
        agenda.append(
            {
                "window": window or "Próximos dias",
                "event": event,
                "why_it_matters": why,
                "pillar": pillar,
            }
        )

    return {
        "headline": headline,
        "executive_summary": executive_summary,
        "topics": topics,
        "radar": radar,
        "next_week_agenda": agenda,
    }


def _normalize_topic_payload(
    raw: Any,
    *,
    fallback_pillar: str,
    fallback_region: str,
    fallback_title: str,
) -> dict[str, Any]:
    """Normalize common LLM alias drifts in a single BriefingTopic JSON payload."""
    if not isinstance(raw, dict):
        return {}
    pillar = str(raw.get("pillar", fallback_pillar)).strip().lower()
    pillar = pillar if pillar in _VALID_PILLARS else fallback_pillar
    region = str(raw.get("region", fallback_region)).strip().upper()
    region = region if region in _VALID_REGIONS else fallback_region
    status = str(raw.get("status", "new")).strip().lower()
    status = status if status in {"new", "evolving"} else "new"
    title = str(
        raw.get("title") or raw.get("canonical_title") or raw.get("headline") or fallback_title
    ).strip()
    bluf = str(raw.get("bluf") or raw.get("summary") or "").strip()
    raw_facts = raw.get("facts")
    facts = (
        [str(f).strip() for f in raw_facts if str(f).strip()]
        if isinstance(raw_facts, list)
        else []
    )
    if not facts and bluf:
        facts = [bluf]
    return {
        **raw,
        "pillar": pillar,
        "region": region,
        "status": status,
        "title": title,
        "bluf": bluf,
        "facts": facts,
    }


def _normalize_radar_payload(raw: Any) -> dict[str, Any]:
    """Normalize common LLM alias drifts in Radar payload and drop malformed items."""
    if not isinstance(raw, dict):
        return {"radar": []}
    raw_list = raw.get("radar")
    if not isinstance(raw_list, list):
        raw_list = raw.get("items")
    if not isinstance(raw_list, list):
        raw_list = raw.get("notes")
    if not isinstance(raw_list, list):
        return {"radar": []}

    normalized_items: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("headline") or "").strip()
        summary = str(item.get("summary") or item.get("bluf") or "").strip()
        url = str(item.get("url") or "").strip()
        source_name = str(item.get("source_name") or item.get("source") or "").strip()
        if not (title and summary and url and source_name):
            continue
        pillar = str(item.get("pillar", "")).strip().lower()
        pillar = pillar if pillar in _VALID_PILLARS else Pillar.MACRO_MARKETS.value
        normalized_items.append(
            {
                "pillar": pillar,
                "title": title,
                "summary": summary,
                "source_name": source_name,
                "url": url,
            }
        )
    return {"radar": normalized_items}


def _serialize_article_for_synthesis(
    article: RawArticle,
    *,
    include_content: bool,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "source_name": article.source_name,
        "region": article.region,
        "source_type": article.source_type,
        "title": article.title,
        "url": article.url,
        "summary": article.summary,
        "content_source": article.content_source,
    }
    if include_content and article.content:
        data["content"] = article.content[:3000]
    return data


class BriefingSynthesizer:
    """Synthesizes topics concurrently using isolated workers and runs quality auditing."""

    def __init__(
        self,
        provider: LLMProvider,
        prompt_path: Path = DEFAULT_PROMPT_PATH,
        topic_prompt_path: Path = DEFAULT_TOPIC_PROMPT_PATH,
        radar_prompt_path: Path = DEFAULT_RADAR_PROMPT_PATH,
        corrector_prompt_path: Path = DEFAULT_CORRECTOR_PROMPT_PATH,
        weekly_prompt_path: Path = DEFAULT_WEEKLY_PROMPT_PATH,
        max_clusters: int = 20,
        max_workers: int = 2,
    ) -> None:
        self._provider = provider
        self._prompt_path = prompt_path
        self._topic_prompt_path = topic_prompt_path
        self._radar_prompt_path = radar_prompt_path
        self._corrector_prompt_path = corrector_prompt_path
        self._weekly_prompt_path = weekly_prompt_path
        self._max_clusters = max_clusters
        self._max_workers = max_workers

    def correct_topic(
        self,
        *,
        edition_date: date,
        topic: BriefingTopic,
        source_articles: list[RawArticle],
        issues: list[str],
        indicators: list[MarketIndicator],
    ) -> BriefingTopic | None:
        """Run one surgical fact-check & temporal correction pass for a single flagged topic."""
        if not self._corrector_prompt_path.exists():
            logger.warning(
                "Corrector prompt not found (%s); skipping surgical correction",
                self._corrector_prompt_path,
            )
            return None

        system_prompt = self._corrector_prompt_path.read_text(encoding="utf-8")
        payload: dict[str, Any] = {
            "edition_date": edition_date.isoformat(),
            "detected_issues": issues,
            "draft_topic": topic.model_dump(),
            "indicators": [ind.model_dump() for ind in indicators],
            "source_articles": [
                _serialize_article_for_synthesis(article, include_content=True)
                for article in source_articles[:4]
            ],
        }
        try:
            raw = self._provider.generate_json(
                system_prompt,
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
            corrected = BriefingTopic.model_validate(raw)
        except (SynthesisError, ValidationError, RuntimeError) as exc:
            logger.warning("Surgical correction failed for '%s': %s", topic.title, exc)
            return None

        allowed_urls = {normalize_url(a.url) for a in source_articles if a.url} | {
            normalize_url(c.url) for c in topic.sources if c.url
        }
        valid_sources = [
            src
            for src in corrected.sources
            if src.url and (not allowed_urls or normalize_url(src.url) in allowed_urls)
        ]
        if not valid_sources:
            valid_sources = list(topic.sources)

        return corrected.model_copy(
            update={
                "pillar": topic.pillar,
                "region": topic.region,
                "status": topic.status,
                "relevance_score": topic.relevance_score,
                "full_text_enriched": topic.full_text_enriched,
                "sources": valid_sources,
            }
        )

    def synthesize_from_triage(
        self,
        *,
        edition_date: date,
        topic_bundles: list[TriagedBundle],
        radar_bundles: list[TriagedBundle],
        indicators: list[MarketIndicator],
        total_sources_consulted: int,
        total_articles_analyzed: int,
        recent_topics: list[dict[str, str]] | None = None,
    ) -> DailyBriefing:
        """Synthesize each topic in parallel (Orchestrator-Workers) plus radar notes."""
        if not self._topic_prompt_path.exists():
            raise SynthesisError(f"Topic prompt file not found: {self._topic_prompt_path}")

        topic_prompt = self._topic_prompt_path.read_text(encoding="utf-8")
        indicators_dump = [indicator.model_dump() for indicator in indicators]
        allowed_articles = [
            article
            for bundle in (*topic_bundles, *radar_bundles)
            for article in bundle.articles
        ]

        worker_warnings: list[str] = []

        def run_topic_worker(bundle: TriagedBundle) -> tuple[BriefingTopic | None, str | None]:
            single_event: dict[str, Any] = {
                "event_id": bundle.event.event_id,
                "pillar": bundle.event.pillar.value,
                "region": bundle.event.region,
                "status": bundle.event.status,
                "relevance_score": bundle.event.score.overall,
                "canonical_title": bundle.event.canonical_title,
                "triage_rationale": bundle.event.rationale,
                "source_count": bundle.source_count,
                "articles": [
                    _serialize_article_for_synthesis(article, include_content=True)
                    for article in bundle.articles[:4]
                ],
            }
            if bundle.event.status == "evolving" and recent_topics:
                single_event["recent_context"] = recent_topics[:10]
            payload: dict[str, Any] = {
                "edition_date": edition_date.isoformat(),
                "indicators": indicators_dump,
                "single_topic_event": single_event,
            }
            serialized_payload = json.dumps(payload, ensure_ascii=False, indent=2)
            topic: BriefingTopic | None = None
            last_exc: Exception | None = None
            for attempt in range(2):
                prompt = (
                    serialized_payload
                    if attempt == 0
                    else f"{serialized_payload}{_JSON_REPAIR_NOTE}"
                )
                try:
                    raw = self._provider.generate_json(topic_prompt, prompt)
                    normalized = _normalize_topic_payload(
                        raw,
                        fallback_pillar=bundle.event.pillar.value,
                        fallback_region=bundle.event.region,
                        fallback_title=bundle.event.canonical_title,
                    )
                    topic = BriefingTopic.model_validate(normalized)
                    break
                except (SynthesisError, ValidationError, RuntimeError) as exc:
                    last_exc = exc
                    if attempt == 0:
                        logger.warning(
                            "Topic worker attempt 1 failed for '%s' (%s); retrying once",
                            bundle.event.canonical_title,
                            exc,
                        )
                        continue
            if topic is None:
                msg = f"Topic worker failed for '{bundle.event.canonical_title}': {last_exc}"
                logger.warning(msg)
                return None, msg

            allowed_bundle_urls = {normalize_url(a.url) for a in bundle.articles if a.url}
            valid_sources = [
                src
                for src in topic.sources
                if src.url and normalize_url(src.url) in allowed_bundle_urls
            ]
            fallback_warning: str | None = None
            if not valid_sources and bundle.articles:
                valid_sources = [
                    SourceCitation(source_name=a.source_name, title=a.title, url=a.url)
                    for a in bundle.articles[:4]
                ]
                fallback_warning = (
                    f"Restored verified bundle sources for topic "
                    f"'{bundle.event.canonical_title}' after empty/unverified citations."
                )
                logger.warning(fallback_warning)

            has_full_text = any(a.content_source == "full_text" for a in bundle.articles)
            return (
                topic.model_copy(
                    update={
                        "pillar": bundle.event.pillar,
                        "region": bundle.event.region,
                        "status": bundle.event.status,
                        "relevance_score": bundle.event.score.overall,
                        "sources": valid_sources,
                        "full_text_enriched": has_full_text,
                    }
                ),
                fallback_warning,
            )

        def run_radar_worker() -> tuple[list[RadarNote], str | None]:
            if not radar_bundles or not self._radar_prompt_path.exists():
                return [], None
            radar_prompt = self._radar_prompt_path.read_text(encoding="utf-8")
            payload: dict[str, Any] = {
                "edition_date": edition_date.isoformat(),
                "radar_events": [
                    {
                        "event_id": bundle.event.event_id,
                        "pillar": bundle.event.pillar.value,
                        "region": bundle.event.region,
                        "canonical_title": bundle.event.canonical_title,
                        "articles": [
                            _serialize_article_for_synthesis(article, include_content=False)
                            for article in bundle.articles[:2]
                        ],
                    }
                    for bundle in radar_bundles
                ],
            }
            serialized_radar = json.dumps(payload, ensure_ascii=False, indent=2)
            last_exc: Exception | None = None
            for attempt in range(2):
                prompt = (
                    serialized_radar if attempt == 0 else f"{serialized_radar}{_JSON_REPAIR_NOTE}"
                )
                try:
                    raw = self._provider.generate_json(radar_prompt, prompt)
                    normalized = _normalize_radar_payload(raw)
                    return _RadarPayload.model_validate(normalized).radar, None
                except (SynthesisError, ValidationError, RuntimeError) as exc:
                    last_exc = exc
                    if attempt == 0:
                        logger.warning(
                            "Radar worker attempt 1 failed (%s); retrying once",
                            exc,
                        )
                        continue
            msg = f"Radar worker failed: {last_exc}"
            logger.warning(msg)
            return [], msg

        total_tasks = len(topic_bundles) + (1 if radar_bundles else 0)
        worker_count = max(1, min(self._max_workers, total_tasks))
        synthesized_topics: list[BriefingTopic] = []
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            topic_futures = [executor.submit(run_topic_worker, b) for b in topic_bundles]
            radar_future = executor.submit(run_radar_worker) if radar_bundles else None
            for future in topic_futures:
                topic, warning = future.result()
                if topic is not None:
                    synthesized_topics.append(topic)
                if warning:
                    worker_warnings.append(warning)
            if radar_future is not None:
                synthesized_radar, radar_warning = radar_future.result()
                if radar_warning:
                    worker_warnings.append(radar_warning)
            else:
                synthesized_radar = []

        if topic_bundles and not synthesized_topics:
            raise SynthesisError("All parallel topic synthesis workers failed.")

        # Initial draft headline & summary; refined by Stage 5 EditorialRefiner.
        headline = (
            synthesized_topics[0].title
            if synthesized_topics
            else f"Panorama executivo de {edition_date.isoformat()}"
        )
        executive_summary = [topic.bluf or topic.title for topic in synthesized_topics[:4]]

        draft = DailyBriefing(
            edition_type="daily",
            edition_date=edition_date,
            headline=headline,
            executive_summary=executive_summary,
            indicators=indicators,
            topics=synthesized_topics,
            radar=synthesized_radar,
            sources_consulted=total_sources_consulted,
            articles_analyzed=total_articles_analyzed,
            quality_warnings=worker_warnings,
        )
        return audit_briefing(draft, allowed_articles)

    def synthesize_weekly(
        self,
        *,
        edition_date: date,
        week_start: date,
        week_end: date,
        daily_briefings: list[DailyBriefing],
        weekly_articles: list[RawArticle],
        indicators: list[MarketIndicator],
        total_sources_consulted: int,
        total_articles_analyzed: int,
    ) -> tuple[DailyBriefing, list[RawArticle]]:
        """Synthesize the weekly edition from daily archives plus slow-cycle articles."""
        if not self._weekly_prompt_path.exists():
            raise SynthesisError(f"Weekly prompt file not found: {self._weekly_prompt_path}")

        system_prompt = self._weekly_prompt_path.read_text(encoding="utf-8")
        daily_payload: list[dict[str, Any]] = []
        grounding_articles: list[RawArticle] = list(weekly_articles)
        for daily in daily_briefings:
            topics_data: list[dict[str, Any]] = []
            for topic in daily.topics:
                topics_data.append(
                    {
                        "date": daily.edition_date.isoformat(),
                        "pillar": topic.pillar.value,
                        "region": topic.region,
                        "title": topic.title,
                        "bluf": topic.bluf,
                        "facts": topic.facts,
                        "what_to_watch": topic.what_to_watch,
                        "sources": [src.model_dump() for src in topic.sources],
                    }
                )
                fact_blob = " ".join([topic.bluf, *topic.facts, topic.what_to_watch])
                source_type = (
                    "institutional"
                    if (topic.confidence_note or "").startswith("Fonte oficial")
                    else "financial"
                )
                region_literal: Any = topic.region if topic.region in {"BR", "GLOBAL"} else "GLOBAL"
                for citation in topic.sources:
                    if not citation.url:
                        continue
                    grounding_articles.append(
                        RawArticle(
                            source_id=citation.source_name.strip().lower().replace(" ", "-"),
                            source_name=citation.source_name,
                            pillar=topic.pillar,
                            region=region_literal,
                            source_type=source_type,
                            title=citation.title,
                            url=citation.url,
                            summary=fact_blob[:600],
                            content=fact_blob[:3000],
                            content_source="full_text",
                        )
                    )
            for note in daily.radar:
                if not note.url:
                    continue
                grounding_articles.append(
                    RawArticle(
                        source_id=note.source_name.strip().lower().replace(" ", "-"),
                        source_name=note.source_name,
                        pillar=(
                            note.pillar
                            if isinstance(note.pillar, Pillar)
                            else Pillar.MACRO_MARKETS
                        ),
                        region="GLOBAL",
                        source_type="financial",
                        title=note.title,
                        url=note.url,
                        summary=note.summary,
                    )
                )
            daily_payload.append(
                {
                    "edition_date": daily.edition_date.isoformat(),
                    "headline": daily.headline,
                    "topics": topics_data,
                    "radar": [note.model_dump() for note in daily.radar],
                }
            )

        payload: dict[str, Any] = {
            "edition_date": edition_date.isoformat(),
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "indicators": [ind.model_dump() for ind in indicators],
            "daily_editions": daily_payload,
            "weekly_articles": [
                _serialize_article_for_synthesis(article, include_content=True)
                for article in weekly_articles
            ],
        }
        serialized_payload = json.dumps(payload, ensure_ascii=False, indent=2)
        parsed: _WeeklySynthesisPayload | None = None
        last_error: Exception | None = None
        for attempt in range(2):
            prompt = (
                serialized_payload
                if attempt == 0
                else f"{serialized_payload}{_WEEKLY_SCHEMA_REPAIR_NOTE}"
            )
            try:
                raw = self._provider.generate_json(system_prompt, prompt)
                normalized = _normalize_weekly_payload(raw)
                parsed = _WeeklySynthesisPayload.model_validate(normalized)
                break
            except (SynthesisError, ValidationError, RuntimeError) as exc:
                last_error = exc
                if attempt == 0:
                    logger.warning(
                        "Weekly synthesis failed validation (%s); retrying with schema note",
                        exc,
                    )
                    continue
                raise SynthesisError(f"Weekly synthesis failed: {exc}") from exc
        if parsed is None:
            raise SynthesisError(f"Weekly synthesis failed: {last_error}")

        draft = DailyBriefing(
            edition_type="weekly",
            edition_date=edition_date,
            week_start=week_start,
            week_end=week_end,
            headline=parsed.headline,
            executive_summary=parsed.executive_summary,
            indicators=indicators,
            topics=parsed.topics,
            radar=parsed.radar,
            next_week_agenda=parsed.next_week_agenda,
            daily_editions_synthesized=len(daily_briefings),
            sources_consulted=total_sources_consulted,
            articles_analyzed=total_articles_analyzed,
        )
        return audit_briefing(draft, grounding_articles), grounding_articles

    def synthesize(
        self,
        *,
        edition_date: date,
        clusters: list[ArticleCluster],
        indicators: list[MarketIndicator],
        max_topics: int = 6,
        max_radar_notes: int = 5,
    ) -> DailyBriefing:
        """Synthesize a DailyBriefing directly from ArticleClusters (legacy/helper path)."""
        if not self._prompt_path.exists():
            raise SynthesisError(f"Prompt file not found: {self._prompt_path}")

        system_prompt = self._prompt_path.read_text(encoding="utf-8")
        selected_clusters = clusters[: self._max_clusters]
        allowed_articles = [
            article for cluster in selected_clusters for article in cluster.articles
        ]

        all_source_ids = {
            article.source_id for cluster in clusters for article in cluster.articles
        }
        total_articles = sum(len(cluster.articles) for cluster in clusters)

        input_payload: dict[str, Any] = {
            "edition_date": edition_date.isoformat(),
            "max_topics": max_topics,
            "max_radar_notes": max_radar_notes,
            "sources_consulted": len(all_source_ids),
            "articles_analyzed": total_articles,
            "indicators": [indicator.model_dump() for indicator in indicators],
            "clusters": [
                {
                    "cluster_id": cluster.cluster_id,
                    "pillar": cluster.pillar.value,
                    "representative_title": cluster.representative_title,
                    "source_count": cluster.source_count,
                    "source_types": cluster.source_types,
                    "articles": [
                        _serialize_article_for_synthesis(article, include_content=True)
                        for article in cluster.articles[:5]
                    ],
                }
                for cluster in selected_clusters
            ],
        }

        user_prompt = json.dumps(input_payload, ensure_ascii=False, indent=2)
        raw_result = self._provider.generate_json(system_prompt, user_prompt)

        try:
            briefing = DailyBriefing.model_validate(raw_result)
        except ValidationError as exc:
            raise SynthesisError(f"Synthesized briefing failed schema validation: {exc}") from exc

        stamped = briefing.model_copy(
            update={
                "edition_date": edition_date,
                "indicators": indicators,
                "sources_consulted": len(all_source_ids),
                "articles_analyzed": total_articles,
            }
        )
        return audit_briefing(stamped, allowed_articles)
