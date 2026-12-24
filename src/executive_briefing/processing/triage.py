"""V3.5 2-stage Map-Reduce semantic triage, cross-language grouping, and scoring."""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from executive_briefing.models import (
    RawArticle,
    ReaderProfileConfig,
    SourceConfig,
    TriagedEvent,
    TriagePlan,
)
from executive_briefing.processing.clustering import deduplicate_articles, tokenize
from executive_briefing.synthesis.base import LLMProvider, SynthesisError

logger = logging.getLogger(__name__)

DEFAULT_TRIAGE_PROMPT_PATH = Path("prompts/triage_rubric.md")
DEFAULT_TRIAGE_MAP_PROMPT_PATH = Path("prompts/triage_map.md")


class TriagedBundle(BaseModel):
    """A triaged event paired with its validated source articles."""

    event: TriagedEvent
    articles: list[RawArticle]

    @property
    def source_count(self) -> int:
        return len({article.source_id for article in self.articles})


class TriageOutcome(BaseModel):
    """Final selection produced by the Map-Reduce triage engine."""

    topics: list[TriagedBundle] = Field(default_factory=list)
    radar: list[TriagedBundle] = Field(default_factory=list)
    discarded_count: int = 0
    total_candidates: int = 0
    used_map_reduce: bool = False


def balance_candidates_round_robin(
    articles: list[RawArticle],
    max_candidates: int,
    source_lookup: dict[str, SourceConfig] | None = None,
) -> list[RawArticle]:
    """Select up to max_candidates fairly across sources, prioritizing higher-tier feeds."""
    if len(articles) <= max_candidates:
        return list(articles)

    by_source: dict[str, list[RawArticle]] = defaultdict(list)
    for article in articles:
        by_source[article.source_id].append(article)

    def source_priority(source_id: str) -> tuple[int, float]:
        if source_lookup and source_id in source_lookup:
            cfg = source_lookup[source_id]
            return (cfg.tier, -cfg.authority_weight)
        return (2, -0.85)

    ordered_source_ids = sorted(by_source.keys(), key=source_priority)
    source_queues = [by_source[sid] for sid in ordered_source_ids]
    selected: list[RawArticle] = []
    depth = 0
    while len(selected) < max_candidates:
        added_this_round = False
        for queue in source_queues:
            if depth < len(queue):
                selected.append(queue[depth])
                added_this_round = True
                if len(selected) >= max_candidates:
                    break
        if not added_this_round:
            break
        depth += 1
    return selected


def _serialize_candidate(
    article_id: str,
    article: RawArticle,
    source_lookup: dict[str, SourceConfig],
) -> dict[str, Any]:
    cfg = source_lookup.get(article.source_id)
    return {
        "id": article_id,
        "source_name": article.source_name,
        "pillar": article.pillar.value,
        "region": article.region,
        "source_type": article.source_type,
        "tier": cfg.tier if cfg else 2,
        "authority_weight": cfg.authority_weight if cfg else 0.85,
        "noise_prone": cfg.noise_prone if cfg else False,
        "title": article.title,
        "summary": article.summary[:200],
    }


class TriageEngine:
    """Runs 2-stage Map-Reduce semantic grouping, scoring, and noise filtering."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        map_provider: LLMProvider | None = None,
        prompt_path: Path = DEFAULT_TRIAGE_PROMPT_PATH,
        map_prompt_path: Path = DEFAULT_TRIAGE_MAP_PROMPT_PATH,
        source_configs: list[SourceConfig] | None = None,
        reader_profile: ReaderProfileConfig | None = None,
        max_candidates: int = 180,
        map_threshold: int = 25,
        max_pillar_events: int = 7,
    ) -> None:
        self._provider = provider
        self._map_provider = map_provider or provider
        self._prompt_path = prompt_path
        self._map_prompt_path = map_prompt_path
        self._source_lookup: dict[str, SourceConfig] = {
            cfg.id: cfg for cfg in (source_configs or [])
        }
        self._reader_profile = reader_profile or ReaderProfileConfig()
        self._max_candidates = max_candidates
        self._map_threshold = map_threshold
        self._max_pillar_events = max_pillar_events

    def triage(
        self,
        *,
        edition_date: date,
        articles: list[RawArticle],
        max_topics: int = 6,
        max_radar_notes: int = 5,
        min_topic_score: float = 6.0,
        recent_headlines: list[str] | None = None,
        recent_topics: list[dict[str, str]] | None = None,
    ) -> TriageOutcome:
        """Evaluate all unique candidates using Map-Reduce when volume warrants it."""
        if not self._prompt_path.exists():
            raise SynthesisError(f"Triage prompt file not found: {self._prompt_path}")

        unique_articles = deduplicate_articles(articles)
        if not unique_articles:
            return TriageOutcome(total_candidates=0)

        candidates = balance_candidates_round_robin(
            unique_articles,
            self._max_candidates,
            self._source_lookup,
        )
        article_by_id: dict[str, RawArticle] = {
            f"A{idx:03d}": article for idx, article in enumerate(candidates, start=1)
        }

        by_pillar: dict[str, list[tuple[str, RawArticle]]] = defaultdict(list)
        for aid, article in article_by_id.items():
            by_pillar[article.pillar.value].append((aid, article))

        use_map_reduce = (
            len(candidates) > self._map_threshold
            and len(by_pillar) >= 2
            and self._map_prompt_path.exists()
        )

        if use_map_reduce:
            plan = self._run_map_reduce(
                edition_date=edition_date,
                by_pillar=by_pillar,
                article_by_id=article_by_id,
                max_topics=max_topics,
                max_radar_notes=max_radar_notes,
                min_topic_score=min_topic_score,
                recent_headlines=recent_headlines or [],
                recent_topics=recent_topics or [],
            )
        else:
            plan = self._run_single_reduce(
                edition_date=edition_date,
                article_by_id=article_by_id,
                max_topics=max_topics,
                max_radar_notes=max_radar_notes,
                min_topic_score=min_topic_score,
                recent_headlines=recent_headlines or [],
                recent_topics=recent_topics or [],
            )

        return self._finalize_plan(
            plan=plan,
            article_by_id=article_by_id,
            max_topics=max_topics,
            max_radar_notes=max_radar_notes,
            min_topic_score=min_topic_score,
            used_map_reduce=use_map_reduce,
        )

    def _run_map_reduce(
        self,
        *,
        edition_date: date,
        by_pillar: dict[str, list[tuple[str, RawArticle]]],
        article_by_id: dict[str, RawArticle],
        max_topics: int,
        max_radar_notes: int,
        min_topic_score: float,
        recent_headlines: list[str],
        recent_topics: list[dict[str, str]],
    ) -> TriagePlan:
        map_prompt = self._map_prompt_path.read_text(encoding="utf-8")
        profile_dump = self._reader_profile.model_dump()

        def map_pillar(
            pillar_items: tuple[str, list[tuple[str, RawArticle]]],
        ) -> tuple[list[dict[str, Any]], int]:
            pillar_slug, items = pillar_items
            payload: dict[str, Any] = {
                "edition_date": edition_date.isoformat(),
                "pillar": pillar_slug,
                "max_pillar_events": self._max_pillar_events,
                "reader_profile": profile_dump,
                "triage_map_candidates": [
                    _serialize_candidate(aid, art, self._source_lookup) for aid, art in items
                ],
            }
            try:
                raw = self._map_provider.generate_json(
                    map_prompt,
                    json.dumps(payload, ensure_ascii=False, indent=2),
                )
                pillar_plan = TriagePlan.model_validate(raw)
            except (SynthesisError, ValidationError, RuntimeError) as exc:
                logger.warning(
                    "Map triage failed for pillar '%s' (%s); passing raw items to Reduce",
                    pillar_slug,
                    exc,
                )
                fallback = [
                    {
                        "canonical_title": art.title,
                        "pillar": pillar_slug,
                        "region": art.region,
                        "article_ids": [aid],
                        "best_tier": (
                            self._source_lookup[art.source_id].tier
                            if art.source_id in self._source_lookup
                            else 2
                        ),
                        "score_overall": 6.5,
                        "rationale": art.summary[:160],
                        "status": "new",
                    }
                    for aid, art in items[: self._max_pillar_events]
                ]
                return fallback, max(0, len(items) - len(fallback))

            valid_ids_set = {aid for aid, _ in items}
            finalists: list[dict[str, Any]] = []
            discarded = pillar_plan.discarded_count
            for event in pillar_plan.events:
                kept_ids = [aid for aid in event.article_ids if aid in valid_ids_set]
                if not kept_ids:
                    continue
                if event.selection_tier == "discard":
                    discarded += len(kept_ids)
                    continue
                tiers = [
                    (
                        self._source_lookup[article_by_id[aid].source_id].tier
                        if article_by_id[aid].source_id in self._source_lookup
                        else 2
                    )
                    for aid in kept_ids
                ]
                finalists.append(
                    {
                        "canonical_title": event.canonical_title,
                        "pillar": event.pillar.value,
                        "region": event.region,
                        "article_ids": kept_ids,
                        "best_tier": min(tiers) if tiers else 2,
                        "source_names": sorted(
                            {article_by_id[aid].source_name for aid in kept_ids}
                        ),
                        "score": event.score.model_dump(),
                        "score_overall": event.score.overall,
                        "rationale": event.rationale,
                        "status": event.status,
                    }
                )
            return finalists, discarded

        all_finalists: list[dict[str, Any]] = []
        prior_discarded = 0
        with ThreadPoolExecutor(max_workers=min(4, len(by_pillar))) as executor:
            for finalists, disc in executor.map(map_pillar, by_pillar.items()):
                all_finalists.extend(finalists)
                prior_discarded += disc

        logger.info(
            "Stage 2A Map complete: %d candidate(s) across %d pillar(s) -> %d finalist(s)",
            len(article_by_id),
            len(by_pillar),
            len(all_finalists),
        )

        if not all_finalists:
            return TriagePlan(events=[], discarded_count=prior_discarded)

        reduce_prompt = self._prompt_path.read_text(encoding="utf-8")
        reduce_payload: dict[str, Any] = {
            "edition_date": edition_date.isoformat(),
            "max_topics": max_topics,
            "max_radar_notes": max_radar_notes,
            "min_topic_score": min_topic_score,
            "prior_discarded_count": prior_discarded,
            "recent_headlines": recent_headlines[:25],
            "recent_topics": recent_topics[:25],
            "reader_profile": profile_dump,
            "triage_reduce_candidates": all_finalists,
        }
        raw_reduce = self._provider.generate_json(
            reduce_prompt,
            json.dumps(reduce_payload, ensure_ascii=False, indent=2),
        )
        try:
            plan = TriagePlan.model_validate(raw_reduce)
        except ValidationError as exc:
            raise SynthesisError(f"Reduce triage output failed schema validation: {exc}") from exc
        return plan.model_copy(
            update={"discarded_count": max(plan.discarded_count, prior_discarded)}
        )

    def _run_single_reduce(
        self,
        *,
        edition_date: date,
        article_by_id: dict[str, RawArticle],
        max_topics: int,
        max_radar_notes: int,
        min_topic_score: float,
        recent_headlines: list[str],
        recent_topics: list[dict[str, str]],
    ) -> TriagePlan:
        payload: dict[str, Any] = {
            "edition_date": edition_date.isoformat(),
            "max_topics": max_topics,
            "max_radar_notes": max_radar_notes,
            "min_topic_score": min_topic_score,
            "recent_headlines": recent_headlines[:25],
            "recent_topics": recent_topics[:25],
            "reader_profile": self._reader_profile.model_dump(),
            "triage_candidates": [
                _serialize_candidate(aid, art, self._source_lookup)
                for aid, art in article_by_id.items()
            ],
        }
        system_prompt = self._prompt_path.read_text(encoding="utf-8")
        raw_result = self._provider.generate_json(
            system_prompt,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        try:
            return TriagePlan.model_validate(raw_result)
        except ValidationError as exc:
            raise SynthesisError(f"Triage output failed schema validation: {exc}") from exc

    def _finalize_plan(
        self,
        *,
        plan: TriagePlan,
        article_by_id: dict[str, RawArticle],
        max_topics: int,
        max_radar_notes: int,
        min_topic_score: float,
        used_map_reduce: bool,
    ) -> TriageOutcome:
        topic_bundles: list[TriagedBundle] = []
        radar_bundles: list[TriagedBundle] = []
        discarded = plan.discarded_count

        for event in plan.events:
            seen_ids: list[str] = []
            for aid in event.article_ids:
                if aid in article_by_id and aid not in seen_ids:
                    seen_ids.append(aid)

            if not seen_ids:
                logger.warning(
                    "Dropping triaged event '%s' with no valid article IDs",
                    event.event_id,
                )
                continue

            matched_articles = [article_by_id[aid] for aid in seen_ids]
            bundle = TriagedBundle(
                event=event.model_copy(update={"article_ids": seen_ids}),
                articles=matched_articles,
            )

            if event.selection_tier == "discard":
                discarded += len(matched_articles)
            elif event.selection_tier == "topic":
                topic_bundles.append(bundle)
            else:
                radar_bundles.append(bundle)

        def sort_key(bundle: TriagedBundle) -> tuple[float, int, int]:
            return (bundle.event.score.overall, bundle.source_count, len(bundle.articles))

        topic_bundles.sort(key=sort_key, reverse=True)
        radar_bundles.sort(key=sort_key, reverse=True)

        above_threshold = [b for b in topic_bundles if b.event.score.overall >= min_topic_score]
        below_threshold = [b for b in topic_bundles if b.event.score.overall < min_topic_score]

        # Enforce max_topics_per_pillar diversity cap when possible.
        cap = self._reader_profile.max_topics_per_pillar
        selected_topics: list[TriagedBundle] = []
        pillar_overflow: list[TriagedBundle] = []
        pillar_counts: Counter[str] = Counter()

        pool = (
            above_threshold
            if above_threshold
            else topic_bundles[: min(3, max_topics, len(topic_bundles))]
        )
        for bundle in pool:
            pillar_slug = bundle.event.pillar.value
            if len(selected_topics) < max_topics and pillar_counts[pillar_slug] < cap:
                selected_topics.append(bundle)
                pillar_counts[pillar_slug] += 1
            else:
                pillar_overflow.append(bundle)

        # Backfill up to max_topics only from above_threshold if cap left empty slots.
        if len(selected_topics) < max_topics and above_threshold:
            for bundle in list(pillar_overflow):
                if len(selected_topics) >= max_topics:
                    break
                if bundle.event.score.overall >= min_topic_score:
                    selected_topics.append(bundle)
                    pillar_overflow.remove(bundle)

        # Deterministic safeguard: prevent any article ID or overlapping story in topics
        # from leaking into radar (even across different pillars).
        used_article_ids: set[str] = {
            aid for bundle in selected_topics for aid in bundle.event.article_ids
        }
        topic_title_tokens: list[set[str]] = [
            tokenize(bundle.event.canonical_title) for bundle in selected_topics
        ]
        selected_radar: list[TriagedBundle] = []
        remaining_after_pool = below_threshold if above_threshold else []
        for candidate in radar_bundles + pillar_overflow + remaining_after_pool:
            if len(selected_radar) >= max_radar_notes:
                break
            fresh_ids = [aid for aid in candidate.event.article_ids if aid not in used_article_ids]
            if not fresh_ids:
                continue
            cand_tokens = tokenize(candidate.event.canonical_title)
            overlaps_topic = False
            if len(cand_tokens) >= 3:
                for t_tokens in topic_title_tokens:
                    if len(t_tokens) < 3:
                        continue
                    union_size = len(cand_tokens | t_tokens)
                    if union_size and (len(cand_tokens & t_tokens) / union_size) >= 0.40:
                        overlaps_topic = True
                        break
            if overlaps_topic:
                logger.info(
                    "Dropping radar item overlapping a selected topic: '%s'",
                    candidate.event.canonical_title,
                )
                continue
            fresh_articles = [article_by_id[aid] for aid in fresh_ids]
            selected_radar.append(
                TriagedBundle(
                    event=candidate.event.model_copy(update={"article_ids": fresh_ids}),
                    articles=fresh_articles,
                )
            )
            used_article_ids.update(fresh_ids)

        logger.info(
            "Triage complete (map_reduce=%s): candidates=%d | topics=%d | radar=%d | discarded~=%d",
            used_map_reduce,
            len(article_by_id),
            len(selected_topics),
            len(selected_radar),
            discarded,
        )
        return TriageOutcome(
            topics=selected_topics,
            radar=selected_radar,
            discarded_count=discarded,
            total_candidates=len(article_by_id),
            used_map_reduce=used_map_reduce,
        )
