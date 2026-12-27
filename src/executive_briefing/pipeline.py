"""End-to-end V3.5 6-stage editorial intelligence pipeline orchestration."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from executive_briefing.collectors.enrichment import ArticleEnricher
from executive_briefing.collectors.market_data import MarketDataCollector
from executive_briefing.collectors.rss import RSSCollector
from executive_briefing.config import Settings
from executive_briefing.delivery.archive import MarkdownArchiver
from executive_briefing.delivery.email import DeliveryResult, EmailSender, create_email_sender
from executive_briefing.models import (
    DailyBriefing,
    MarketIndicator,
    RawArticle,
    ReaderProfileConfig,
    SourceRunStat,
    SourcesFileConfig,
)
from executive_briefing.processing.clustering import normalize_url
from executive_briefing.processing.triage import (
    DEFAULT_TRIAGE_MAP_PROMPT_PATH,
    DEFAULT_TRIAGE_PROMPT_PATH,
    TriagedBundle,
    TriageEngine,
    balance_candidates_round_robin,
)
from executive_briefing.rendering.renderer import BriefingRenderer
from executive_briefing.synthesis.auditor import audit_briefing, collect_topic_critical_issues
from executive_briefing.synthesis.engine import (
    DEFAULT_CORRECTOR_PROMPT_PATH,
    DEFAULT_PROMPT_PATH,
    DEFAULT_RADAR_PROMPT_PATH,
    DEFAULT_TOPIC_PROMPT_PATH,
    DEFAULT_WEEKLY_PROMPT_PATH,
    BriefingSynthesizer,
)
from executive_briefing.synthesis.providers import ModelCircuitBreaker, create_llm_provider
from executive_briefing.synthesis.refiner import DEFAULT_CLARITY_PROMPT_PATH, EditorialRefiner

logger = logging.getLogger(__name__)


def resolve_edition_date(timezone_name: str, now_utc: datetime | None = None) -> date:
    """Resolve the briefing edition date in the configured IANA timezone."""
    current = now_utc or datetime.now(tz=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    try:
        tz = ZoneInfo(timezone_name)
        return current.astimezone(tz).date()
    except ZoneInfoNotFoundError:
        logger.warning(
            "Timezone '%s' not found; falling back to UTC for edition date.",
            timezone_name,
        )
        return current.astimezone(UTC).date()


def resolve_effective_lookback_hours(base_hours: int, edition_date: date) -> int:
    """Expand Monday lookback to 48h because Sunday carries only the weekly edition."""
    if edition_date.weekday() == 0 and base_hours < 48:
        return 48
    return base_hours


class PipelineResult(BaseModel):
    """Summary returned after executing a full V3.5 briefing pipeline run."""

    briefing: DailyBriefing
    markdown_path: Path
    html_preview_path: Path | None = None
    metrics_path: Path | None = None
    delivery: DeliveryResult
    raw_article_count: int
    cluster_count: int
    enriched_article_count: int = 0
    discarded_article_count: int = 0
    previously_covered_filtered: int = 0
    used_map_reduce: bool = False


class BriefingPipeline:
    """Coordinates collect -> Map-Reduce triage -> enrich -> workers -> editor -> audit."""

    def __init__(
        self,
        settings: Settings,
        sources_config: SourcesFileConfig,
        *,
        reader_profile: ReaderProfileConfig | None = None,
        prompt_path: Path = DEFAULT_PROMPT_PATH,
        topic_prompt_path: Path = DEFAULT_TOPIC_PROMPT_PATH,
        radar_prompt_path: Path = DEFAULT_RADAR_PROMPT_PATH,
        corrector_prompt_path: Path = DEFAULT_CORRECTOR_PROMPT_PATH,
        weekly_prompt_path: Path = DEFAULT_WEEKLY_PROMPT_PATH,
        triage_prompt_path: Path = DEFAULT_TRIAGE_PROMPT_PATH,
        triage_map_prompt_path: Path = DEFAULT_TRIAGE_MAP_PROMPT_PATH,
        clarity_prompt_path: Path = DEFAULT_CLARITY_PROMPT_PATH,
        archive_dir: Path = Path("archive"),
        preview_path: Path = Path("archive/latest_preview.html"),
        rss_collector: RSSCollector | None = None,
        market_collector: MarketDataCollector | None = None,
        triage_engine: TriageEngine | None = None,
        enricher: ArticleEnricher | None = None,
        synthesizer: BriefingSynthesizer | None = None,
        refiner: EditorialRefiner | None = None,
        renderer: BriefingRenderer | None = None,
        archiver: MarkdownArchiver | None = None,
        email_sender: EmailSender | None = None,
    ) -> None:
        self._settings = settings
        self._sources_config = sources_config
        self._reader_profile = reader_profile or ReaderProfileConfig()
        self._rss_collector = rss_collector or RSSCollector()
        self._market_collector = market_collector or MarketDataCollector()
        circuit_breaker = ModelCircuitBreaker()
        self._triage_engine = triage_engine or TriageEngine(
            provider=create_llm_provider(
                settings,
                model_override=settings.effective_triage_model,
                circuit_breaker=circuit_breaker,
            ),
            map_provider=create_llm_provider(
                settings,
                model_override=settings.effective_map_model,
                circuit_breaker=circuit_breaker,
            ),
            prompt_path=triage_prompt_path,
            map_prompt_path=triage_map_prompt_path,
            source_configs=sources_config.sources,
            reader_profile=self._reader_profile,
        )
        self._enricher = enricher or ArticleEnricher()
        self._synthesizer = synthesizer or BriefingSynthesizer(
            provider=create_llm_provider(
                settings,
                model_override=settings.effective_synthesis_model,
                circuit_breaker=circuit_breaker,
            ),
            prompt_path=prompt_path,
            topic_prompt_path=topic_prompt_path,
            radar_prompt_path=radar_prompt_path,
            corrector_prompt_path=corrector_prompt_path,
            weekly_prompt_path=weekly_prompt_path,
        )
        self._refiner = refiner or EditorialRefiner(
            provider=create_llm_provider(
                settings,
                model_override=settings.effective_editor_model,
                circuit_breaker=circuit_breaker,
            ),
            prompt_path=clarity_prompt_path,
        )
        self._renderer = renderer or BriefingRenderer()
        self._archiver = archiver or MarkdownArchiver(archive_dir=archive_dir)
        self._email_sender = email_sender or create_email_sender(
            settings,
            preview_path=preview_path,
        )

    def run(
        self,
        *,
        edition_date: date | None = None,
        articles: list[RawArticle] | None = None,
        indicators: list[MarketIndicator] | None = None,
    ) -> PipelineResult:
        """Execute the full V3.5 briefing pipeline for the target edition date."""
        target_date = edition_date or resolve_edition_date(self._settings.briefing_timezone)
        effective_lookback_hours = resolve_effective_lookback_hours(
            self._settings.lookback_hours,
            target_date,
        )

        daily_sources = [s for s in self._sources_config.sources if s.cadence == "daily"]
        source_stats: list[SourceRunStat] = []
        if articles is not None:
            raw_articles = articles
            counts = Counter(a.source_id for a in raw_articles)
            source_lookup = {s.id: s for s in self._sources_config.sources}
            for sid, count in counts.items():
                cfg = source_lookup.get(sid)
                source_stats.append(
                    SourceRunStat(
                        source_id=sid,
                        source_name=cfg.name if cfg else sid,
                        tier=cfg.tier if cfg else 2,
                        status="ok",
                        fetched_count=count,
                    )
                )
        else:
            raw_articles, source_stats = self._rss_collector.collect_with_stats(
                daily_sources,
                lookback_hours=effective_lookback_hours,
            )

        market_indicators = (
            indicators
            if indicators is not None
            else self._market_collector.collect(
                self._sources_config.market_indicators,
                reference_date=target_date,
            )
        )

        recent_briefings = self._archiver.load_recent_briefings(
            target_date,
            days=self._settings.memory_lookback_days,
        )
        covered_urls: set[str] = set()
        recent_topics: list[dict[str, str]] = []
        recent_headlines: list[str] = []
        for previous in recent_briefings:
            for topic in previous.topics:
                recent_headlines.append(topic.title)
                recent_topics.append(
                    {
                        "date": previous.edition_date.isoformat(),
                        "title": topic.title,
                        "bluf": topic.bluf[:200],
                    }
                )
                for src in topic.sources:
                    if src.url:
                        covered_urls.add(normalize_url(src.url))
            for note in previous.radar:
                if note.url:
                    covered_urls.add(normalize_url(note.url))

        previously_covered_filtered = 0
        if covered_urls and raw_articles:
            fresh_articles = [
                art for art in raw_articles if normalize_url(art.url) not in covered_urls
            ]
            previously_covered_filtered = len(raw_articles) - len(fresh_articles)
            if previously_covered_filtered > 0:
                logger.info(
                    "Filtered %d previously covered article(s) from the last %d day(s)",
                    previously_covered_filtered,
                    self._settings.memory_lookback_days,
                )
            raw_articles = fresh_articles

        if not raw_articles:
            summary_msg = (
                (
                    f"Todos os artigos coletados ({previously_covered_filtered}) já foram "
                    "cobertos nos últimos dias sem novas URLs inéditas."
                )
                if previously_covered_filtered > 0
                else (
                    "Nenhum artigo elegível foi coletado das fontes configuradas nas "
                    f"últimas {effective_lookback_hours} horas."
                )
            )
            briefing = DailyBriefing(
                edition_type="daily",
                edition_date=target_date,
                headline=(
                    f"Sem novos eventos inéditos na janela de {effective_lookback_hours}h"
                ),
                executive_summary=[summary_msg],
                indicators=market_indicators,
                topics=[],
                radar=[],
                sources_consulted=0,
                articles_analyzed=0,
                estimated_read_minutes=1,
                source_stats=source_stats,
            )
            return self._finalize(
                target_date=target_date,
                briefing=briefing,
                source_stats=source_stats,
                raw_article_count=0,
                cluster_count=0,
                enriched_count=0,
                discarded_count=0,
                previously_covered_filtered=previously_covered_filtered,
                used_map_reduce=False,
            )

        # Stage 2: 2-stage Map-Reduce semantic triage.
        triage_outcome = self._triage_engine.triage(
            edition_date=target_date,
            articles=raw_articles,
            max_topics=self._settings.max_topics,
            max_radar_notes=self._settings.max_radar_notes,
            min_topic_score=self._settings.min_topic_score,
            recent_headlines=recent_headlines,
            recent_topics=recent_topics,
        )

        total_sources_consulted = len({a.source_id for a in raw_articles})

        if not triage_outcome.topics and not triage_outcome.radar:
            briefing = DailyBriefing(
                edition_type="daily",
                edition_date=target_date,
                headline="Nenhum evento atingiu o limiar editorial de relevância hoje",
                executive_summary=[
                    (
                        f"Foram triados {triage_outcome.total_candidates} artigos de "
                        f"{total_sources_consulted} fontes, todos classificados como ruído."
                    )
                ],
                indicators=market_indicators,
                topics=[],
                radar=[],
                sources_consulted=total_sources_consulted,
                articles_analyzed=triage_outcome.total_candidates,
                estimated_read_minutes=1,
                source_stats=source_stats,
            )
            return self._finalize(
                target_date=target_date,
                briefing=briefing,
                source_stats=source_stats,
                raw_article_count=len(raw_articles),
                cluster_count=0,
                enriched_count=0,
                discarded_count=triage_outcome.discarded_count,
                previously_covered_filtered=previously_covered_filtered,
                used_map_reduce=triage_outcome.used_map_reduce,
            )

        # Stage 3: Selective parallel full-text enrichment (skips RSS <content:encoded>).
        enriched_count = 0
        topic_bundles = triage_outcome.topics
        if self._settings.enable_article_enrichment and topic_bundles:
            flat_topic_articles = [
                article for bundle in topic_bundles for article in bundle.articles
            ]
            enriched_flat = self._enricher.enrich(flat_topic_articles)
            enriched_count = sum(1 for a in enriched_flat if a.content_source == "full_text")
            cursor = 0
            rebuilt_bundles: list[TriagedBundle] = []
            for bundle in topic_bundles:
                size = len(bundle.articles)
                rebuilt_bundles.append(
                    TriagedBundle(
                        event=bundle.event,
                        articles=enriched_flat[cursor : cursor + size],
                    )
                )
                cursor += size
            topic_bundles = rebuilt_bundles
        else:
            enriched_count = sum(
                1
                for bundle in topic_bundles
                for a in bundle.articles
                if a.content_source == "full_text"
            )

        # Stage 4: Parallel per-topic synthesis workers + radar worker.
        draft_briefing = self._synthesizer.synthesize_from_triage(
            edition_date=target_date,
            topic_bundles=topic_bundles,
            radar_bundles=triage_outcome.radar,
            indicators=market_indicators,
            total_sources_consulted=total_sources_consulted,
            total_articles_analyzed=triage_outcome.total_candidates,
            recent_topics=recent_topics,
        )

        # Stage 5: Clarity & Layman-Readability Editor.
        edit_warnings: list[str] = []
        if self._settings.enable_clarity_editor:
            refined_briefing, edit_warnings = self._refiner.refine(draft_briefing)
        else:
            refined_briefing = draft_briefing

        # Stage 6A: Surgical self-correction loop for critical temporal/factual/language issues.
        allowed_articles = [
            article
            for bundle in (*topic_bundles, *triage_outcome.radar)
            for article in bundle.articles
        ]
        allowed_by_url: dict[str, list[RawArticle]] = {}
        for article in allowed_articles:
            if article.url:
                allowed_by_url.setdefault(normalize_url(article.url), []).append(article)

        corrected_topics = list(refined_briefing.topics)
        any_corrected = False
        correction_warnings: list[str] = []
        for idx, topic in enumerate(corrected_topics):
            matched_sources: list[RawArticle] = []
            for citation in topic.sources:
                if citation.url:
                    matched_sources.extend(allowed_by_url.get(normalize_url(citation.url), []))
            issues = collect_topic_critical_issues(
                topic,
                target_date,
                matched_sources,
                refined_briefing.indicators,
            )
            if not issues:
                continue
            logger.info(
                "Attempting surgical self-correction for topic '%s' (%d issue(s))",
                topic.title,
                len(issues),
            )
            candidate = self._synthesizer.correct_topic(
                edition_date=target_date,
                topic=topic,
                source_articles=matched_sources,
                issues=issues,
                indicators=refined_briefing.indicators,
            )
            if candidate is None:
                continue
            new_issues = collect_topic_critical_issues(
                candidate,
                target_date,
                matched_sources,
                refined_briefing.indicators,
            )
            if len(new_issues) < len(issues):
                corrected_topics[idx] = candidate
                any_corrected = True
                logger.info(
                    "Self-corrected topic '%s' (issues %d -> %d)",
                    candidate.title,
                    len(issues),
                    len(new_issues),
                )
            else:
                msg = (
                    f"Self-correction did not reduce issues for '{topic.title}' "
                    f"({len(issues)} -> {len(new_issues)}); keeping draft."
                )
                logger.warning(msg)
                correction_warnings.append(msg)

        # Stage 6B re-runs full content checks, so drop stale pre-correction content warnings.
        _reaudited_prefixes = (
            "Temporal contradiction:",
            "Ungrounded number(s)",
            "Non-Portuguese (English)",
            "Boilerplate phrasing",
        )
        persistent_draft_warnings = [
            w for w in draft_briefing.quality_warnings if not w.startswith(_reaudited_prefixes)
        ]
        pre_audit_warnings = [
            *persistent_draft_warnings,
            *edit_warnings,
            *correction_warnings,
        ]
        summary_sync_needed = any_corrected or any(
            "reverted to grounded draft" in w for w in edit_warnings
        )
        final_summary = (
            [t.bluf or t.title for t in corrected_topics[:4]]
            if summary_sync_needed and corrected_topics
            else refined_briefing.executive_summary
        )

        # Stage 6B: Final grounded audit & telemetry stamp aligned with published items.
        briefing = audit_briefing(
            refined_briefing.model_copy(
                update={
                    "topics": corrected_topics,
                    "executive_summary": final_summary,
                    "quality_warnings": pre_audit_warnings,
                }
            ),
            allowed_articles,
        )

        url_to_source_id: dict[str, str] = {
            normalize_url(article.url): article.source_id
            for article in raw_articles
            if article.url
        }
        name_to_source_id: dict[str, str] = {
            stat.source_name.strip().lower(): stat.source_id for stat in source_stats
        }
        for article in raw_articles:
            name_to_source_id.setdefault(article.source_name.strip().lower(), article.source_id)

        topic_source_counts: Counter[str] = Counter()
        for topic in briefing.topics:
            for citation in topic.sources:
                sid = url_to_source_id.get(normalize_url(citation.url)) or name_to_source_id.get(
                    citation.source_name.strip().lower()
                )
                if sid:
                    topic_source_counts[sid] += 1

        radar_source_counts: Counter[str] = Counter()
        for note in briefing.radar:
            sid = url_to_source_id.get(normalize_url(note.url)) or name_to_source_id.get(
                note.source_name.strip().lower()
            )
            if sid:
                radar_source_counts[sid] += 1

        source_stats = [
            stat.model_copy(
                update={
                    "selected_topic_count": topic_source_counts.get(stat.source_id, 0),
                    "selected_radar_count": radar_source_counts.get(stat.source_id, 0),
                }
            )
            for stat in source_stats
        ]
        briefing = briefing.model_copy(update={"source_stats": source_stats})

        logger.info(
            "Pipeline edition %s complete: raw=%d | map_reduce=%s | triaged=%d | "
            "enriched=%d | discarded~=%d | read=%d min | warnings=%d",
            target_date.isoformat(),
            len(raw_articles),
            triage_outcome.used_map_reduce,
            len(topic_bundles) + len(triage_outcome.radar),
            enriched_count,
            triage_outcome.discarded_count,
            briefing.estimated_read_minutes,
            len(briefing.quality_warnings),
        )

        return self._finalize(
            target_date=target_date,
            briefing=briefing,
            source_stats=source_stats,
            raw_article_count=len(raw_articles),
            cluster_count=len(topic_bundles) + len(triage_outcome.radar),
            enriched_count=enriched_count,
            discarded_count=triage_outcome.discarded_count,
            previously_covered_filtered=previously_covered_filtered,
            used_map_reduce=triage_outcome.used_map_reduce,
        )

    def run_weekly(
        self,
        *,
        edition_date: date | None = None,
        daily_briefings: list[DailyBriefing] | None = None,
        weekly_articles: list[RawArticle] | None = None,
        indicators: list[MarketIndicator] | None = None,
    ) -> PipelineResult:
        """Execute the Phase 2 weekly edition pipeline (daily archive + slow-cycle sources)."""
        target_date = edition_date or resolve_edition_date(self._settings.briefing_timezone)
        week_end = target_date
        week_start = target_date - timedelta(days=6)

        selected_dailies = (
            daily_briefings
            if daily_briefings is not None
            else self._archiver.load_daily_briefings_for_week(target_date, days=7)
        )

        weekly_sources = [s for s in self._sources_config.sources if s.cadence == "weekly"]
        source_lookup = {s.id: s for s in self._sources_config.sources}
        source_stats: list[SourceRunStat] = []
        if weekly_articles is not None:
            raw_weekly = weekly_articles
            counts = Counter(a.source_id for a in raw_weekly)
            for sid, count in counts.items():
                cfg = source_lookup.get(sid)
                source_stats.append(
                    SourceRunStat(
                        source_id=sid,
                        source_name=cfg.name if cfg else sid,
                        tier=cfg.tier if cfg else 2,
                        status="ok",
                        fetched_count=count,
                    )
                )
        else:
            raw_weekly, source_stats = self._rss_collector.collect_with_stats(
                weekly_sources,
                lookback_hours=168,
            )

        # Cap each weekly source so prolific feeds don't crowd the synthesis context.
        per_source_counts: Counter[str] = Counter()
        capped_weekly: list[RawArticle] = []
        for article in raw_weekly:
            if per_source_counts[article.source_id] < 3:
                capped_weekly.append(article)
                per_source_counts[article.source_id] += 1

        balanced_weekly = balance_candidates_round_robin(
            capped_weekly,
            max_candidates=12,
            source_lookup=source_lookup,
        )
        enriched_count = 0
        if self._settings.enable_article_enrichment and balanced_weekly:
            balanced_weekly = self._enricher.enrich(balanced_weekly)
            enriched_count = sum(1 for a in balanced_weekly if a.content_source == "full_text")
        else:
            enriched_count = sum(1 for a in balanced_weekly if a.content_source == "full_text")

        weekly_indicators = (
            indicators
            if indicators is not None
            else self._market_collector.collect(
                self._sources_config.market_indicators,
                reference_date=target_date,
                weekly=True,
            )
        )

        if not selected_dailies and not balanced_weekly:
            empty_briefing = DailyBriefing(
                edition_type="weekly",
                edition_date=target_date,
                week_start=week_start,
                week_end=week_end,
                headline="Sem edições diárias ou artigos semanais suficientes nesta semana",
                executive_summary=[
                    "Nenhuma edição diária arquivada ou artigo de ciclo lento foi encontrado "
                    "na janela de 7 dias."
                ],
                indicators=weekly_indicators,
                topics=[],
                radar=[],
                next_week_agenda=[],
                daily_editions_synthesized=0,
                sources_consulted=0,
                articles_analyzed=0,
                estimated_read_minutes=1,
                source_stats=source_stats,
            )
            return self._finalize_weekly(
                target_date=target_date,
                briefing=empty_briefing,
                raw_article_count=0,
                enriched_count=0,
            )

        daily_source_names = {
            src.source_name.strip().lower()
            for daily in selected_dailies
            for topic in daily.topics
            for src in topic.sources
            if src.source_name
        }
        weekly_source_names = {a.source_name.strip().lower() for a in balanced_weekly}
        total_sources_consulted = len(daily_source_names | weekly_source_names)
        total_articles_analyzed = (
            sum(d.articles_analyzed for d in selected_dailies) + len(balanced_weekly)
        )

        draft_briefing, grounding_articles = self._synthesizer.synthesize_weekly(
            edition_date=target_date,
            week_start=week_start,
            week_end=week_end,
            daily_briefings=selected_dailies,
            weekly_articles=balanced_weekly,
            indicators=weekly_indicators,
            total_sources_consulted=total_sources_consulted,
            total_articles_analyzed=total_articles_analyzed,
        )

        edit_warnings: list[str] = []
        if self._settings.enable_clarity_editor:
            refined_briefing, edit_warnings = self._refiner.refine(draft_briefing)
        else:
            refined_briefing = draft_briefing

        allowed_by_url: dict[str, list[RawArticle]] = {}
        for article in grounding_articles:
            if article.url:
                allowed_by_url.setdefault(normalize_url(article.url), []).append(article)

        corrected_topics = list(refined_briefing.topics)
        any_corrected = False
        correction_warnings: list[str] = []
        for idx, topic in enumerate(corrected_topics):
            matched_sources: list[RawArticle] = []
            for citation in topic.sources:
                if citation.url:
                    matched_sources.extend(allowed_by_url.get(normalize_url(citation.url), []))
            issues = collect_topic_critical_issues(
                topic,
                target_date,
                matched_sources,
                refined_briefing.indicators,
            )
            if not issues:
                continue
            candidate = self._synthesizer.correct_topic(
                edition_date=target_date,
                topic=topic,
                source_articles=matched_sources,
                issues=issues,
                indicators=refined_briefing.indicators,
            )
            if candidate is None:
                continue
            new_issues = collect_topic_critical_issues(
                candidate,
                target_date,
                matched_sources,
                refined_briefing.indicators,
            )
            if len(new_issues) < len(issues):
                corrected_topics[idx] = candidate
                any_corrected = True
            else:
                msg = (
                    f"Self-correction did not reduce issues for weekly topic '{topic.title}' "
                    f"({len(issues)} -> {len(new_issues)}); keeping draft."
                )
                logger.warning(msg)
                correction_warnings.append(msg)

        _reaudited_prefixes = (
            "Temporal contradiction:",
            "Ungrounded number(s)",
            "Non-Portuguese (English)",
            "Boilerplate phrasing",
        )
        persistent_draft_warnings = [
            w for w in draft_briefing.quality_warnings if not w.startswith(_reaudited_prefixes)
        ]
        summary_sync_needed = any_corrected or any(
            "reverted to grounded draft" in w for w in edit_warnings
        )
        final_summary = (
            [t.bluf or t.title for t in corrected_topics[:4]]
            if summary_sync_needed and corrected_topics
            else refined_briefing.executive_summary
        )

        briefing = audit_briefing(
            refined_briefing.model_copy(
                update={
                    "topics": corrected_topics,
                    "executive_summary": final_summary,
                    "quality_warnings": [
                        *persistent_draft_warnings,
                        *edit_warnings,
                        *correction_warnings,
                    ],
                    "source_stats": source_stats,
                }
            ),
            grounding_articles,
        )
        return self._finalize_weekly(
            target_date=target_date,
            briefing=briefing,
            raw_article_count=len(balanced_weekly),
            enriched_count=enriched_count,
        )

    def _finalize_weekly(
        self,
        *,
        target_date: date,
        briefing: DailyBriefing,
        raw_article_count: int,
        enriched_count: int,
    ) -> PipelineResult:
        if briefing.edition_number is None:
            edition_number = self._archiver.compute_weekly_edition_number(target_date)
            briefing = briefing.model_copy(update={"edition_number": edition_number})

        html_body = self._renderer.render_html(briefing)
        markdown_body = self._renderer.render_markdown(briefing)
        text_body = self._renderer.render_plain_text(briefing)
        subject = self._renderer.build_subject(briefing)

        markdown_path = self._archiver.save_weekly(target_date, markdown_body, briefing=briefing)
        delivery = self._email_sender.send(
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            to_address=self._settings.email_to,
            from_address=self._settings.email_from,
        )
        return PipelineResult(
            briefing=briefing,
            markdown_path=markdown_path,
            html_preview_path=delivery.preview_path,
            metrics_path=None,
            delivery=delivery,
            raw_article_count=raw_article_count,
            cluster_count=len(briefing.topics) + len(briefing.radar),
            enriched_article_count=enriched_count,
            discarded_article_count=0,
            previously_covered_filtered=0,
            used_map_reduce=False,
        )

    def _finalize(
        self,
        *,
        target_date: date,
        briefing: DailyBriefing,
        source_stats: list[SourceRunStat],
        raw_article_count: int,
        cluster_count: int,
        enriched_count: int,
        discarded_count: int,
        previously_covered_filtered: int = 0,
        used_map_reduce: bool,
    ) -> PipelineResult:
        if briefing.edition_number is None:
            edition_number = self._archiver.compute_edition_number(target_date)
            briefing = briefing.model_copy(update={"edition_number": edition_number})

        html_body = self._renderer.render_html(briefing)
        markdown_body = self._renderer.render_markdown(briefing)
        text_body = self._renderer.render_plain_text(briefing)
        subject = self._renderer.build_subject(briefing)

        markdown_path = self._archiver.save(target_date, markdown_body, briefing=briefing)
        metrics_path = (
            self._archiver.update_source_metrics(target_date, source_stats)
            if source_stats
            else None
        )
        delivery = self._email_sender.send(
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            to_address=self._settings.email_to,
            from_address=self._settings.email_from,
        )

        return PipelineResult(
            briefing=briefing,
            markdown_path=markdown_path,
            html_preview_path=delivery.preview_path,
            metrics_path=metrics_path,
            delivery=delivery,
            raw_article_count=raw_article_count,
            cluster_count=cluster_count,
            enriched_article_count=enriched_count,
            discarded_article_count=discarded_count,
            previously_covered_filtered=previously_covered_filtered,
            used_map_reduce=used_map_reduce,
        )
