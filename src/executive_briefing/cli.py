"""Command-line interface for running and validating the V3.5 executive briefing pipeline."""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from executive_briefing.collectors.market_data import MarketDataCollector
from executive_briefing.collectors.rss import RSSCollector
from executive_briefing.config import Settings, load_reader_profile, load_sources_config
from executive_briefing.delivery.email import DeliveryError
from executive_briefing.demo import build_demo_articles, build_demo_indicators
from executive_briefing.pipeline import BriefingPipeline
from executive_briefing.processing.triage import (
    DEFAULT_TRIAGE_MAP_PROMPT_PATH,
    DEFAULT_TRIAGE_PROMPT_PATH,
)
from executive_briefing.synthesis.base import SynthesisError
from executive_briefing.synthesis.engine import (
    DEFAULT_CORRECTOR_PROMPT_PATH,
    DEFAULT_PROMPT_PATH,
    DEFAULT_RADAR_PROMPT_PATH,
    DEFAULT_TOPIC_PROMPT_PATH,
    DEFAULT_WEEKLY_PROMPT_PATH,
)
from executive_briefing.synthesis.refiner import DEFAULT_CLARITY_PROMPT_PATH

logger = logging.getLogger(__name__)

DEFAULT_READER_PROFILE_PATH = Path("config/reader_profile.yaml")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="executive-briefing",
        description="Daily anti-bias executive briefing generator and email dispatcher.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Execute the daily briefing pipeline.")
    run_parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/sources.yaml"),
        help="Path to the YAML sources configuration file.",
    )
    run_parser.add_argument(
        "--reader-profile",
        type=Path,
        default=DEFAULT_READER_PROFILE_PATH,
        help="Path to the YAML editorial reader profile file.",
    )
    run_parser.add_argument(
        "--prompt",
        type=Path,
        default=DEFAULT_PROMPT_PATH,
        help="Path to the legacy synthesis prompt Markdown file.",
    )
    run_parser.add_argument(
        "--triage-prompt",
        type=Path,
        default=DEFAULT_TRIAGE_PROMPT_PATH,
        help="Path to the Stage 2B Reduce triage rubric prompt Markdown file.",
    )
    run_parser.add_argument(
        "--archive-dir",
        type=Path,
        default=Path("archive"),
        help="Directory where Markdown, JSON editions, and telemetry are archived.",
    )
    run_parser.add_argument(
        "--preview-path",
        type=Path,
        default=Path("archive/latest_preview.html"),
        help="Output path for the HTML preview when running with dry_run email provider.",
    )
    run_parser.add_argument(
        "--provider",
        choices=["gemini", "openai", "anthropic", "mock"],
        default=None,
        help="Override LLM_PROVIDER from environment.",
    )
    run_parser.add_argument(
        "--triage-model",
        default=None,
        help="Override LLM_TRIAGE_MODEL from environment.",
    )
    run_parser.add_argument(
        "--synthesis-model",
        default=None,
        help="Override LLM_SYNTHESIS_MODEL from environment.",
    )
    run_parser.add_argument(
        "--editor-model",
        default=None,
        help="Override LLM_EDITOR_MODEL from environment.",
    )
    run_parser.add_argument(
        "--no-enrich",
        action="store_true",
        help="Disable full-text article enrichment for selected topics.",
    )
    run_parser.add_argument(
        "--no-clarity-edit",
        action="store_true",
        help="Disable Stage 5 Clarity & Layman-Readability Editor.",
    )
    run_parser.add_argument(
        "--email-provider",
        choices=["resend", "smtp", "dry_run"],
        default=None,
        help="Override EMAIL_PROVIDER from environment.",
    )
    run_parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=None,
        help="Override edition date (YYYY-MM-DD).",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry_run email delivery (writes HTML preview instead of sending email).",
    )
    run_parser.add_argument(
        "--offline-demo",
        action="store_true",
        help="Run fully offline using sample articles/indicators and mock LLM by default.",
    )
    run_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging verbosity level.",
    )

    weekly_parser = subparsers.add_parser(
        "weekly",
        help="Execute the Phase 2 weekly briefing pipeline (daily archive + slow-cycle sources).",
    )
    weekly_parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/sources.yaml"),
        help="Path to the YAML sources configuration file.",
    )
    weekly_parser.add_argument(
        "--reader-profile",
        type=Path,
        default=DEFAULT_READER_PROFILE_PATH,
        help="Path to the YAML editorial reader profile file.",
    )
    weekly_parser.add_argument(
        "--weekly-prompt",
        type=Path,
        default=DEFAULT_WEEKLY_PROMPT_PATH,
        help="Path to the weekly synthesis prompt Markdown file.",
    )
    weekly_parser.add_argument(
        "--archive-dir",
        type=Path,
        default=Path("archive"),
        help="Directory containing archived daily editions and weekly output.",
    )
    weekly_parser.add_argument(
        "--preview-path",
        type=Path,
        default=Path("archive/latest_weekly_preview.html"),
        help="Output path for the weekly HTML preview when running with dry_run.",
    )
    weekly_parser.add_argument(
        "--provider",
        choices=["gemini", "openai", "anthropic", "mock"],
        default=None,
        help="Override LLM_PROVIDER from environment.",
    )
    weekly_parser.add_argument(
        "--synthesis-model",
        default=None,
        help="Override LLM_SYNTHESIS_MODEL from environment.",
    )
    weekly_parser.add_argument(
        "--editor-model",
        default=None,
        help="Override LLM_EDITOR_MODEL from environment.",
    )
    weekly_parser.add_argument(
        "--no-enrich",
        action="store_true",
        help="Disable full-text article enrichment for weekly articles.",
    )
    weekly_parser.add_argument(
        "--no-clarity-edit",
        action="store_true",
        help="Disable Stage 5 Clarity & Layman-Readability Editor.",
    )
    weekly_parser.add_argument(
        "--email-provider",
        choices=["resend", "smtp", "dry_run"],
        default=None,
        help="Override EMAIL_PROVIDER from environment.",
    )
    weekly_parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=None,
        help="Override weekly edition date (YYYY-MM-DD).",
    )
    weekly_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry_run email delivery (writes HTML preview instead of sending email).",
    )
    weekly_parser.add_argument(
        "--offline-demo",
        action="store_true",
        help="Run fully offline using sample articles/indicators and mock LLM by default.",
    )
    weekly_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging verbosity level.",
    )

    validate_parser = subparsers.add_parser(
        "validate-config",
        help="Validate sources.yaml, reader_profile.yaml, and all prompt files.",
    )
    validate_parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/sources.yaml"),
        help="Path to the YAML sources configuration file.",
    )
    validate_parser.add_argument(
        "--reader-profile",
        type=Path,
        default=DEFAULT_READER_PROFILE_PATH,
        help="Path to the YAML editorial reader profile file.",
    )
    validate_parser.add_argument(
        "--prompt",
        type=Path,
        default=DEFAULT_PROMPT_PATH,
        help="Path to the legacy synthesis prompt Markdown file.",
    )
    validate_parser.add_argument(
        "--triage-prompt",
        type=Path,
        default=DEFAULT_TRIAGE_PROMPT_PATH,
        help="Path to the Stage 2B Reduce triage prompt Markdown file.",
    )
    validate_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging verbosity level.",
    )

    check_parser = subparsers.add_parser(
        "check-sources",
        help="Check live health of configured RSS feeds and market indicators (no LLM calls).",
    )
    check_parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/sources.yaml"),
        help="Path to the YAML sources configuration file.",
    )
    check_parser.add_argument(
        "--cadence",
        choices=["daily", "weekly", "all"],
        default="daily",
        help="Which source cadence group to probe.",
    )
    check_parser.add_argument(
        "--lookback-hours",
        type=int,
        default=24,
        help="Lookback window in hours for counting recent RSS items.",
    )
    check_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging verbosity level.",
    )

    return parser


def _configure_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        force=True,
    )


def _handle_validate_config(args: argparse.Namespace) -> int:
    sources_config = load_sources_config(args.config)
    reader_profile = load_reader_profile(args.reader_profile)
    required_prompts = (
        ("synthesis", args.prompt),
        ("triage_reduce", args.triage_prompt),
        ("triage_map", DEFAULT_TRIAGE_MAP_PROMPT_PATH),
        ("topic_worker", DEFAULT_TOPIC_PROMPT_PATH),
        ("radar_worker", DEFAULT_RADAR_PROMPT_PATH),
        ("topic_corrector", DEFAULT_CORRECTOR_PROMPT_PATH),
        ("weekly_synthesis", DEFAULT_WEEKLY_PROMPT_PATH),
        ("clarity_editor", DEFAULT_CLARITY_PROMPT_PATH),
    )
    for label, prompt_path in required_prompts:
        if not prompt_path.exists():
            raise FileNotFoundError(f"{label} prompt file not found: {prompt_path}")
        if not prompt_path.read_text(encoding="utf-8").strip():
            raise ValueError(f"{label} prompt file is empty: {prompt_path}")

    enabled_sources = [source for source in sources_config.sources if source.enabled]
    daily_sources = [source for source in enabled_sources if source.cadence == "daily"]
    weekly_count = len(enabled_sources) - len(daily_sources)
    by_pillar = Counter(source.pillar.value for source in daily_sources)
    by_tier = Counter(f"T{source.tier}" for source in daily_sources)

    enabled_indicators = [ind for ind in sources_config.market_indicators if ind.enabled]
    ind_providers = Counter(ind.provider for ind in enabled_indicators)

    logger.info(
        "Configuration valid: %d daily (%s) + %d weekly source(s) (%s), "
        "%d indicator(s) (%s), profile max_topics_per_pillar=%d",
        len(daily_sources),
        ", ".join(f"{tier}={count}" for tier, count in sorted(by_tier.items())) or "none",
        weekly_count,
        ", ".join(f"{pillar}={count}" for pillar, count in sorted(by_pillar.items())) or "none",
        len(enabled_indicators),
        ", ".join(f"{prov}={cnt}" for prov, cnt in sorted(ind_providers.items())) or "none",
        reader_profile.max_topics_per_pillar,
    )
    return 0


def _handle_check_sources(args: argparse.Namespace) -> int:
    sources_config = load_sources_config(args.config)
    selected_sources = [
        source
        for source in sources_config.sources
        if source.enabled and (args.cadence == "all" or source.cadence == args.cadence)
    ]
    _articles, stats = RSSCollector().collect_with_stats(
        selected_sources,
        lookback_hours=args.lookback_hours,
    )
    enabled_indicators = [ind for ind in sources_config.market_indicators if ind.enabled]
    indicators = MarketDataCollector().collect(enabled_indicators)

    feed_errors = [stat for stat in stats if stat.status == "error"]
    empty_feeds = [stat for stat in stats if stat.status == "ok" and stat.fetched_count == 0]
    for stat in stats:
        detail = (
            f"{stat.fetched_count} items"
            if stat.status == "ok"
            else f"ERROR: {stat.error_message}"
        )
        logger.info(
            "RSS [T%d] %-28s | %-5s | %s",
            stat.tier,
            stat.source_id,
            stat.status.upper(),
            detail,
        )
    for ind in indicators:
        logger.info(
            "IND %-16s | %-12s | %s | ref=%s",
            ind.id,
            f"{ind.value} {ind.unit}",
            ind.delta or "-",
            ind.reference_date,
        )

    logger.info(
        "Health summary: feeds=%d ok (%d empty), %d error(s) | indicators=%d/%d ok",
        len(stats) - len(feed_errors),
        len(empty_feeds),
        len(feed_errors),
        len(indicators),
        len(enabled_indicators),
    )
    return 0 if not feed_errors and len(indicators) == len(enabled_indicators) else 1


def _handle_run(args: argparse.Namespace) -> int:
    base_settings = Settings()
    updates: dict[str, object] = {}

    if args.offline_demo:
        updates["llm_provider"] = args.provider or "mock"
        updates["email_provider"] = args.email_provider or "dry_run"
        updates["enable_article_enrichment"] = False
    else:
        if args.provider is not None:
            updates["llm_provider"] = args.provider
        if args.email_provider is not None:
            updates["email_provider"] = args.email_provider

    if args.triage_model is not None:
        updates["llm_triage_model"] = args.triage_model
    if args.synthesis_model is not None:
        updates["llm_synthesis_model"] = args.synthesis_model
    if args.editor_model is not None:
        updates["llm_editor_model"] = args.editor_model
    if args.no_enrich:
        updates["enable_article_enrichment"] = False
    if args.no_clarity_edit:
        updates["enable_clarity_editor"] = False
    if args.dry_run:
        updates["email_provider"] = "dry_run"

    settings = base_settings.model_copy(update=updates) if updates else base_settings
    sources_config = load_sources_config(args.config)
    reader_profile = load_reader_profile(args.reader_profile)

    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=sources_config,
        reader_profile=reader_profile,
        prompt_path=args.prompt,
        triage_prompt_path=args.triage_prompt,
        archive_dir=args.archive_dir,
        preview_path=args.preview_path,
    )

    demo_articles = build_demo_articles() if args.offline_demo else None
    demo_indicators = build_demo_indicators() if args.offline_demo else None

    result = pipeline.run(
        edition_date=args.date,
        articles=demo_articles,
        indicators=demo_indicators,
    )

    logger.info(
        "Completed edition %s | map_reduce=%s | topics=%d | radar=%d | enriched=%d | "
        "read=%d min | warnings=%d | archive=%s | delivery=%s (delivered=%s)",
        result.briefing.edition_date.isoformat(),
        result.used_map_reduce,
        len(result.briefing.topics),
        len(result.briefing.radar),
        result.enriched_article_count,
        result.briefing.estimated_read_minutes,
        len(result.briefing.quality_warnings),
        result.markdown_path,
        result.delivery.provider,
        result.delivery.delivered,
    )
    if result.html_preview_path is not None:
        logger.info("HTML preview available at %s", result.html_preview_path)
    return 0


def _handle_weekly(args: argparse.Namespace) -> int:
    base_settings = Settings()
    updates: dict[str, object] = {}

    if args.offline_demo:
        updates["llm_provider"] = args.provider or "mock"
        updates["email_provider"] = args.email_provider or "dry_run"
        updates["enable_article_enrichment"] = False
    else:
        if args.provider is not None:
            updates["llm_provider"] = args.provider
        if args.email_provider is not None:
            updates["email_provider"] = args.email_provider

    if args.synthesis_model is not None:
        updates["llm_synthesis_model"] = args.synthesis_model
    if args.editor_model is not None:
        updates["llm_editor_model"] = args.editor_model
    if args.no_enrich:
        updates["enable_article_enrichment"] = False
    if args.no_clarity_edit:
        updates["enable_clarity_editor"] = False
    if args.dry_run:
        updates["email_provider"] = "dry_run"

    settings = base_settings.model_copy(update=updates) if updates else base_settings
    sources_config = load_sources_config(args.config)
    reader_profile = load_reader_profile(args.reader_profile)

    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=sources_config,
        reader_profile=reader_profile,
        weekly_prompt_path=args.weekly_prompt,
        archive_dir=args.archive_dir,
        preview_path=args.preview_path,
    )

    demo_articles = build_demo_articles() if args.offline_demo else None
    demo_indicators = build_demo_indicators() if args.offline_demo else None

    result = pipeline.run_weekly(
        edition_date=args.date,
        daily_briefings=[] if args.offline_demo else None,
        weekly_articles=demo_articles,
        indicators=demo_indicators,
    )

    logger.info(
        "Completed weekly edition %s | dailies=%d | topics=%d | radar=%d | agenda=%d | "
        "enriched=%d | read=%d min | warnings=%d | archive=%s | delivery=%s (delivered=%s)",
        result.briefing.edition_date.isoformat(),
        result.briefing.daily_editions_synthesized,
        len(result.briefing.topics),
        len(result.briefing.radar),
        len(result.briefing.next_week_agenda),
        result.enriched_article_count,
        result.briefing.estimated_read_minutes,
        len(result.briefing.quality_warnings),
        result.markdown_path,
        result.delivery.provider,
        result.delivery.delivered,
    )
    if result.html_preview_path is not None:
        logger.info("Weekly HTML preview available at %s", result.html_preview_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning a POSIX exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    try:
        if args.command == "validate-config":
            return _handle_validate_config(args)
        if args.command == "check-sources":
            return _handle_check_sources(args)
        if args.command == "run":
            return _handle_run(args)
        if args.command == "weekly":
            return _handle_weekly(args)
        raise ValueError(f"Unknown command: {args.command}")
    except (FileNotFoundError, ValidationError, SynthesisError, DeliveryError, ValueError) as exc:
        logger.error("Execution failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
