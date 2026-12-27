"""End-to-end V2 pipeline and CLI tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from executive_briefing import cli
from executive_briefing.config import Settings, load_sources_config
from executive_briefing.demo import build_demo_articles, build_demo_indicators
from executive_briefing.pipeline import BriefingPipeline, resolve_effective_lookback_hours
from executive_briefing.synthesis.engine import BriefingSynthesizer


def test_pipeline_end_to_end_with_demo_data(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        llm_provider="mock",
        email_provider="dry_run",
        enable_article_enrichment=False,
    )
    sources_config = load_sources_config(Path("config/sources.yaml"))
    archive_dir = tmp_path / "archive"
    preview_path = tmp_path / "preview.html"

    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=sources_config,
        archive_dir=archive_dir,
        preview_path=preview_path,
    )
    result = pipeline.run(
        edition_date=date(2026, 12, 22),
        articles=build_demo_articles(),
        indicators=build_demo_indicators(),
    )

    assert result.markdown_path.exists()
    assert result.markdown_path.name == "2026-12-22.md"
    assert (archive_dir / "2026-12-22.json").exists()
    assert (archive_dir / "source_metrics.json").exists()
    assert result.metrics_path == archive_dir / "source_metrics.json"
    assert result.html_preview_path == preview_path
    assert preview_path.exists()
    assert result.raw_article_count == 8
    assert result.cluster_count >= 5
    assert len(result.briefing.indicators) == 9
    assert len(result.briefing.topics) == settings.max_topics
    assert result.briefing.topics[0].bluf != ""


def test_pipeline_skips_llm_when_no_articles(tmp_path: Path) -> None:
    class FailingProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            raise AssertionError("LLM must not be called when there are no articles.")

    settings = Settings(
        _env_file=None,
        llm_provider="mock",
        email_provider="dry_run",
        enable_article_enrichment=False,
    )
    sources_config = load_sources_config(Path("config/sources.yaml"))
    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=sources_config,
        archive_dir=tmp_path / "archive",
        preview_path=tmp_path / "preview.html",
        synthesizer=BriefingSynthesizer(provider=FailingProvider()),
    )

    result = pipeline.run(
        edition_date=date(2026, 12, 22),
        articles=[],
        indicators=build_demo_indicators(),
    )
    assert result.briefing.topics == []
    assert result.briefing.radar == []
    assert result.briefing.sources_consulted == 0
    assert result.markdown_path.exists()


def test_cli_validate_config_and_errors(tmp_path: Path) -> None:
    assert cli.main(["validate-config"]) == 0
    assert cli.main(["validate-config", "--config", str(tmp_path / "missing.yaml")]) == 1


def test_daily_lookback_and_check_sources_empty_config(tmp_path: Path) -> None:
    # Mon expands to 48h (covers Saturday afternoon + Sunday since Sunday is Weekly-only).
    assert resolve_effective_lookback_hours(24, date(2026, 12, 21)) == 48  # Monday
    assert resolve_effective_lookback_hours(24, date(2026, 12, 22)) == 24  # Tuesday
    assert resolve_effective_lookback_hours(24, date(2026, 12, 26)) == 24  # Saturday
    assert resolve_effective_lookback_hours(72, date(2026, 12, 21)) == 72  # Explicit override

    empty_cfg = tmp_path / "empty_sources.yaml"
    empty_cfg.write_text("sources: []\nmarket_indicators: []\n", encoding="utf-8")
    assert cli.main(["check-sources", "--config", str(empty_cfg)]) == 0


def test_cli_run_offline_demo(tmp_path: Path) -> None:
    archive_dir = tmp_path / "archive"
    preview_path = tmp_path / "preview.html"
    exit_code = cli.main(
        [
            "run",
            "--offline-demo",
            "--archive-dir",
            str(archive_dir),
            "--preview-path",
            str(preview_path),
            "--date",
            "2026-12-22",
        ]
    )
    assert exit_code == 0
    assert (archive_dir / "2026-12-22.md").exists()
    assert (archive_dir / "2026-12-22.json").exists()
    assert (archive_dir / "source_metrics.json").exists()
    assert preview_path.exists()


def test_pipeline_filters_previously_covered_urls_from_recent_memory(tmp_path: Path) -> None:
    from executive_briefing.delivery.archive import MarkdownArchiver
    from executive_briefing.models import BriefingTopic, DailyBriefing, Pillar, SourceCitation

    archive_dir = tmp_path / "archive"
    demo_articles = build_demo_articles()
    already_seen_url = demo_articles[0].url

    archiver = MarkdownArchiver(archive_dir=archive_dir)
    yesterday = DailyBriefing(
        edition_date=date(2026, 12, 22),
        headline="Edição anterior",
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                title="Fed anterior",
                bluf="Fed manteve juros.",
                facts=["Taxa inalterada."],
                sources=[
                    SourceCitation(
                        source_name="Fed",
                        title="Anterior",
                        url=f"{already_seen_url}?utm_source=rss",
                    )
                ],
            )
        ],
    )
    archiver.save(date(2026, 12, 22), "# Ontem\n", briefing=yesterday)

    settings = Settings(
        _env_file=None,
        llm_provider="mock",
        email_provider="dry_run",
        enable_article_enrichment=False,
    )
    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=load_sources_config(Path("config/sources.yaml")),
        archive_dir=archive_dir,
        preview_path=tmp_path / "preview.html",
    )
    result = pipeline.run(
        edition_date=date(2026, 12, 23),
        articles=demo_articles[:2],
        indicators=build_demo_indicators(),
    )
    assert result.previously_covered_filtered == 1
    assert result.raw_article_count == 1
    emitted_urls = [
        src.url for topic in result.briefing.topics for src in topic.sources
    ]
    assert already_seen_url not in emitted_urls


def test_pipeline_self_corrects_temporal_contradiction_before_delivery(tmp_path: Path) -> None:
    import json

    from executive_briefing.models import Pillar, RawArticle
    from executive_briefing.synthesis.providers import MockLLMProvider

    articles = [
        RawArticle(
            source_id="cnbc-world",
            source_name="CNBC World",
            pillar=Pillar.POLITICS_REGULATION,
            region="GLOBAL",
            source_type="wire",
            title="US and China extend trade truce through July 10",
            url="https://www.cnbc.com/2026/12/23/trade-truce-test.html",
            summary="Agreement set to expire Jan 10 extended six months through July 10.",
        )
    ]

    mock = MockLLMProvider()

    class TemporalErrorProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            payload = json.loads(user_prompt)
            if "single_topic_event" in payload:
                base = mock.generate_json(system_prompt, user_prompt)
                base["bluf"] = "EUA e China prorrogaram o acordo até 10 de julho de 2026."
                base["facts"] = ["Acordo estendido até 10 de julho de 2026."]
                return base
            if "detected_issues" in payload:
                fixed = dict(payload["draft_topic"])
                fixed["bluf"] = "EUA e China prorrogaram o acordo até 10 de julho de 2027."
                fixed["facts"] = ["Acordo estendido até 10 de julho de 2027."]
                return fixed
            return mock.generate_json(system_prompt, user_prompt)

    provider = TemporalErrorProvider()
    settings = Settings(
        _env_file=None,
        llm_provider="mock",
        email_provider="dry_run",
        enable_article_enrichment=False,
        enable_clarity_editor=False,
    )
    pipeline = BriefingPipeline(
        settings=settings,
        sources_config=load_sources_config(Path("config/sources.yaml")),
        archive_dir=tmp_path / "archive",
        preview_path=tmp_path / "preview.html",
        synthesizer=BriefingSynthesizer(provider=provider),
    )
    result = pipeline.run(
        edition_date=date(2026, 12, 24),
        articles=articles,
        indicators=build_demo_indicators(),
    )
    assert "10 de julho de 2027" in result.briefing.topics[0].bluf
    assert "10 de julho de 2027" in result.briefing.executive_summary[0]
    assert not any("Temporal contradiction" in w for w in result.briefing.quality_warnings)


def test_cli_weekly_offline_demo_and_archived_dailies(tmp_path: Path) -> None:
    archive_dir = tmp_path / "archive"
    preview_path = tmp_path / "weekly_preview.html"
    # First seed a daily edition in the archive.
    assert (
        cli.main(
            [
                "run",
                "--offline-demo",
                "--archive-dir",
                str(archive_dir),
                "--preview-path",
                str(tmp_path / "daily.html"),
                "--date",
                "2026-12-24",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "weekly",
                "--offline-demo",
                "--archive-dir",
                str(archive_dir),
                "--preview-path",
                str(preview_path),
                "--date",
                "2026-12-27",
            ]
        )
        == 0
    )
    assert (archive_dir / "weekly" / "2026-W52.md").exists()
    assert (archive_dir / "weekly" / "2026-W52.json").exists()
    assert preview_path.exists()
    html = preview_path.read_text(encoding="utf-8")
    assert "Edição Semanal" in html
    assert "Grandes teses da semana" in html
