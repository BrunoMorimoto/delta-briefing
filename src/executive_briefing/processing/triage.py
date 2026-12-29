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
    EditorialScore,
    Pillar,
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


_VALID_REGIONS = frozenset({"BR", "GLOBAL", "BR_GLOBAL"})
_VALID_TIERS = frozenset({"topic", "radar", "discard"})
_VALID_STATUSES = frozenset({"new", "evolving"})
_VALID_PILLARS = frozenset(p.value for p in Pillar)
_TRIAGE_SCHEMA_REPAIR_NOTE = (
    "\n\nCRITICAL SCHEMA CORRECTION: Your previous JSON failed validation. "
    "Return STRICT JSON with top-level keys `events` (list) and `discarded_count` (int). "
    "Every object inside `events` MUST include: "
    "`event_id` (str), `pillar` (`macro_markets|business_management|politics_regulation|tech_ai`), "
    "`region` (`BR|GLOBAL|BR_GLOBAL`), `canonical_title` (non-empty str in pt-BR), "
    "`article_ids` (non-empty list of valid IDs from the input), "
    "`selection_tier` (`topic|radar|discard`), "
    "`score` (`{impact, persistence, novelty, breadth}` numbers 0.0-10.0), "
    "`rationale` (str), and `status` (`new|evolving`)."
)


def _clamp_score(value: Any, default: float = 6.5) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(10.0, numeric))


def _coerce_article_ids(raw_event: dict[str, Any]) -> list[str]:
    raw_ids = (
        raw_event.get("article_ids")
        if raw_event.get("article_ids") is not None
        else raw_event.get("articles")
        if raw_event.get("articles") is not None
        else raw_event.get("ids")
    )
    if isinstance(raw_ids, str):
        cleaned = raw_ids.strip()
        return [cleaned] if cleaned else []
    if isinstance(raw_ids, list):
        return [str(item).strip() for item in raw_ids if str(item).strip()]
    return []


def _normalize_score_dict(
    raw_event: dict[str, Any],
    fallback_score: dict[str, Any] | None,
) -> dict[str, float]:
    raw_score = (
        raw_event.get("score")
        if raw_event.get("score") is not None
        else raw_event.get("scores")
    )
    if isinstance(raw_score, dict):
        return {
            dim: _clamp_score(raw_score.get(dim), default=6.5)
            for dim in ("impact", "persistence", "novelty", "breadth")
        }
    if isinstance(raw_score, (int, float)):
        clamped = _clamp_score(raw_score, default=6.5)
        return {dim: clamped for dim in ("impact", "persistence", "novelty", "breadth")}
    if isinstance(fallback_score, dict):
        return {
            dim: _clamp_score(fallback_score.get(dim), default=7.0)
            for dim in ("impact", "persistence", "novelty", "breadth")
        }
    return {dim: 7.0 for dim in ("impact", "persistence", "novelty", "breadth")}


def _normalize_triage_payload(
    raw: Any,
    *,
    article_by_id: dict[str, RawArticle],
    prior_finalists: list[dict[str, Any]] | None = None,
) -> TriagePlan:
    """Normalize common LLM schema drifts and validate triaged events defensively."""
    if not isinstance(raw, dict):
        return TriagePlan(events=[], discarded_count=0)

    finalist_by_aid: dict[str, dict[str, Any]] = {}
    for finalist in prior_finalists or []:
        for aid in finalist.get("article_ids", []):
            finalist_by_aid.setdefault(str(aid).strip(), finalist)

    raw_events = raw.get("events")
    if not isinstance(raw_events, list):
        raw_events = []

    validated_events: list[TriagedEvent] = []
    for idx, item in enumerate(raw_events, start=1):
        if not isinstance(item, dict):
            continue
        article_ids = _coerce_article_ids(item)
        if not article_ids:
            logger.warning("Skipping triaged event #%d with no article_ids", idx)
            continue

        matched_finalist = next(
            (finalist_by_aid[aid] for aid in article_ids if aid in finalist_by_aid),
            None,
        )
        matched_article = next(
            (article_by_id[aid] for aid in article_ids if aid in article_by_id),
            None,
        )

        title = ""
        for key in ("canonical_title", "title", "headline", "topic_title", "event_title"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                title = val.strip()
                break
        if not title and matched_finalist:
            title = str(matched_finalist.get("canonical_title", "")).strip()
        if not title and matched_article:
            title = matched_article.title.strip()
        if not title:
            title = f"Evento {idx}"

        raw_pillar = str(item.get("pillar", "")).strip().lower()
        if raw_pillar in _VALID_PILLARS:
            pillar_val = raw_pillar
        elif matched_finalist and str(matched_finalist.get("pillar", "")).strip().lower() in (
            _VALID_PILLARS
        ):
            pillar_val = str(matched_finalist["pillar"]).strip().lower()
        elif matched_article is not None:
            pillar_val = matched_article.pillar.value
        else:
            pillar_val = Pillar.MACRO_MARKETS.value

        raw_region = str(item.get("region", "")).strip().upper()
        if raw_region in _VALID_REGIONS:
            region_val = raw_region
        elif matched_finalist and str(matched_finalist.get("region", "")).strip().upper() in (
            _VALID_REGIONS
        ):
            region_val = str(matched_finalist["region"]).strip().upper()
        elif matched_article is not None:
            region_val = matched_article.region
        else:
            region_val = "GLOBAL"

        raw_tier = str(item.get("selection_tier") or item.get("tier") or "").strip().lower()
        tier_val = raw_tier if raw_tier in _VALID_TIERS else "topic"

        raw_status = str(item.get("status", "")).strip().lower()
        status_val = raw_status if raw_status in _VALID_STATUSES else "new"

        fallback_score = matched_finalist.get("score") if matched_finalist else None
        score_dict = _normalize_score_dict(item, fallback_score)

        event_id = str(item.get("event_id") or f"evt-{idx:02d}").strip() or f"evt-{idx:02d}"
        rationale = str(
            item.get("rationale")
            or (matched_finalist.get("rationale", "") if matched_finalist else "")
            or ""
        ).strip()

        normalized_event = {
            "event_id": event_id,
            "pillar": pillar_val,
            "region": region_val,
            "canonical_title": title,
            "article_ids": article_ids,
            "selection_tier": tier_val,
            "score": score_dict,
            "rationale": rationale,
            "status": status_val,
        }
        try:
            validated_events.append(TriagedEvent.model_validate(normalized_event))
        except ValidationError as exc:
            logger.warning("Dropping malformed triaged event '%s': %s", event_id, exc)

    try:
        discarded = max(0, int(raw.get("discarded_count", 0) or 0))
    except (TypeError, ValueError):
        discarded = 0

    return TriagePlan(events=validated_events, discarded_count=discarded)


def _build_deterministic_fallback_plan(
    all_finalists: list[dict[str, Any]],
    *,
    max_topics: int,
    max_radar_notes: int,
    prior_discarded: int,
) -> TriagePlan:
    """Build a valid TriagePlan deterministically from Stage 2A Map finalists."""
    ranked = sorted(
        all_finalists,
        key=lambda f: (
            float(f.get("score_overall", 0.0) or 0.0),
            -int(f.get("best_tier", 2) or 2),
            len(f.get("article_ids", [])),
        ),
        reverse=True,
    )
    events: list[TriagedEvent] = []
    topic_limit = max_topics + 2
    radar_limit = topic_limit + max_radar_notes + 2
    for idx, finalist in enumerate(ranked[:radar_limit], start=1):
        article_ids = [str(aid).strip() for aid in finalist.get("article_ids", []) if str(aid)]
        if not article_ids:
            continue
        raw_score = finalist.get("score")
        if isinstance(raw_score, dict):
            score = EditorialScore(
                impact=_clamp_score(raw_score.get("impact"), 6.5),
                persistence=_clamp_score(raw_score.get("persistence"), 6.5),
                novelty=_clamp_score(raw_score.get("novelty"), 6.5),
                breadth=_clamp_score(raw_score.get("breadth"), 6.5),
            )
        else:
            overall = _clamp_score(finalist.get("score_overall"), 6.5)
            score = EditorialScore(
                impact=overall,
                persistence=overall,
                novelty=overall,
                breadth=overall,
            )
        pillar_raw = str(finalist.get("pillar", Pillar.MACRO_MARKETS.value)).strip().lower()
        pillar = Pillar(pillar_raw) if pillar_raw in _VALID_PILLARS else Pillar.MACRO_MARKETS
        region_raw = str(finalist.get("region", "GLOBAL")).strip().upper()
        region = region_raw if region_raw in _VALID_REGIONS else "GLOBAL"
        status_raw = str(finalist.get("status", "new")).strip().lower()
        status = status_raw if status_raw in _VALID_STATUSES else "new"
        tier = "topic" if idx <= topic_limit else "radar"
        events.append(
            TriagedEvent(
                event_id=f"map-fb-{idx:02d}",
                pillar=pillar,
                region=region,  # type: ignore[arg-type]
                canonical_title=str(finalist.get("canonical_title") or f"Evento {idx}").strip(),
                article_ids=article_ids,
                selection_tier=tier,  # type: ignore[arg-type]
                score=score,
                rationale=str(finalist.get("rationale") or "").strip(),
                status=status,  # type: ignore[arg-type]
            )
        )
    return TriagePlan(events=events, discarded_count=prior_discarded)


def _invoke_triage_plan(
    provider: LLMProvider,
    system_prompt: str,
    payload: dict[str, Any],
    *,
    article_by_id: dict[str, RawArticle],
    prior_finalists: list[dict[str, Any]] | None = None,
    stage_label: str = "Reduce",
) -> TriagePlan:
    """Call an LLM triage stage with normalization and one schema-correction retry."""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    last_error: Exception | None = None
    for attempt in range(2):
        prompt = serialized if attempt == 0 else f"{serialized}{_TRIAGE_SCHEMA_REPAIR_NOTE}"
        try:
            raw = provider.generate_json(system_prompt, prompt)
            plan = _normalize_triage_payload(
                raw,
                article_by_id=article_by_id,
                prior_finalists=prior_finalists,
            )
            if plan.events or not (prior_finalists or article_by_id):
                return plan
            raise SynthesisError(f"{stage_label} triage returned zero valid events.")
        except (SynthesisError, ValidationError) as exc:
            last_error = exc
            if attempt == 0:
                logger.warning(
                    "%s triage output failed validation (%s); retrying with schema instructions",
                    stage_label,
                    exc,
                )
                continue
            raise SynthesisError(f"{stage_label} triage failed after schema retry: {exc}") from exc
    raise SynthesisError(f"{stage_label} triage failed: {last_error}")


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
        max_candidates: int = 220,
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
                pillar_plan = _normalize_triage_payload(raw, article_by_id=article_by_id)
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
        try:
            plan = _invoke_triage_plan(
                self._provider,
                reduce_prompt,
                reduce_payload,
                article_by_id=article_by_id,
                prior_finalists=all_finalists,
                stage_label="Reduce",
            )
        except (SynthesisError, ValidationError, RuntimeError) as exc:
            logger.warning(
                "Stage 2B Reduce failed (%s); falling back deterministically to %d Map finalist(s)",
                exc,
                len(all_finalists),
            )
            plan = _build_deterministic_fallback_plan(
                all_finalists,
                max_topics=max_topics,
                max_radar_notes=max_radar_notes,
                prior_discarded=prior_discarded,
            )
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
        return _invoke_triage_plan(
            self._provider,
            system_prompt,
            payload,
            article_by_id=article_by_id,
            stage_label="Single-stage",
        )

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
