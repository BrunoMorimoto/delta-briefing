"""Tests for settings and YAML sources configuration loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from executive_briefing.config import Settings, load_reader_profile, load_sources_config
from executive_briefing.models import Pillar


def test_load_real_sources_yaml() -> None:
    config = load_sources_config(Path("config/sources.yaml"))
    assert len(config.sources) >= 4
    pillars = {source.pillar for source in config.sources if source.enabled}
    assert pillars == {
        Pillar.MACRO_MARKETS,
        Pillar.BUSINESS_MANAGEMENT,
        Pillar.POLITICS_REGULATION,
        Pillar.TECH_AI,
    }
    assert len(config.market_indicators) == 5 + 4
    providers = {ind.provider for ind in config.market_indicators}
    assert providers == {"bcb_sgs", "fred", "yahoo"}
    cadences = {source.cadence for source in config.sources if source.enabled}
    assert cadences == {"daily", "weekly"}
    tiers = {source.tier for source in config.sources if source.enabled}
    assert tiers == {1, 2, 3}
    daily_sources = [s for s in config.sources if s.enabled and s.cadence == "daily"]
    weekly_sources = [s for s in config.sources if s.enabled and s.cadence == "weekly"]
    assert len(daily_sources) == 29
    assert len(weekly_sources) == 8
    assert sum(1 for s in daily_sources if s.tier == 1) == 7
    assert sum(1 for s in daily_sources if s.tier == 2) == 17
    assert sum(1 for s in daily_sources if s.tier == 3) == 5
    assert sum(1 for s in weekly_sources if s.tier == 1) == 4
    assert sum(1 for s in weekly_sources if s.tier == 2) == 1
    assert sum(1 for s in weekly_sources if s.tier == 3) == 3
    source_ids = {source.id for source in config.sources if source.enabled}
    for removed in (
        "wsj-markets",
        "cnbc-top",
        "npr-business",
        "economist-finance",
        "economist-international",
    ):
        assert removed not in source_ids
    assert {
        "cvm-legislacao",
        "boe-news",
        "camara-noticias",
        "jota",
        "pipeline-valor",
        "fintechs-brasil",
        "oilprice",
        "valor-investe",
        "exame-invest",
        "wired-ai",
        "hn-best",
        "bis-fsi",
        "bis-speeches",
        "bis-research",
        "nyfed-liberty",
        "foreign-policy",
        "stratechery",
        "one-useful-thing",
        "interconnects",
    }.issubset(source_ids)


def test_load_real_reader_profile_and_missing_default(tmp_path: Path) -> None:
    profile = load_reader_profile(Path("config/reader_profile.yaml"))
    assert len(profile.high_priority_themes) >= 3
    assert profile.max_topics_per_pillar == 2
    default_profile = load_reader_profile(tmp_path / "missing.yaml")
    assert default_profile.max_topics_per_pillar == 2


def test_load_sources_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_sources_config(tmp_path / "missing.yaml")


def test_load_sources_empty_yaml(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("", encoding="utf-8")
    config = load_sources_config(empty_file)
    assert config.sources == []
    assert config.market_indicators == []


def test_settings_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    default_gemini = Settings(_env_file=None, llm_provider="gemini")
    assert default_gemini.email_from.startswith("Δ DELTA ")
    assert default_gemini.effective_map_model == "gemini-3.5-flash-lite"
    assert default_gemini.effective_triage_model == "gemini-3.5-flash"
    assert default_gemini.effective_synthesis_model == "gemini-3.5-flash"
    assert default_gemini.effective_editor_model == "gemini-3.5-flash"

    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("EMAIL_PROVIDER", "dry_run")
    monkeypatch.setenv("MAX_TOPICS", "4")
    monkeypatch.setenv("LOOKBACK_HOURS", "12")
    settings = Settings(_env_file=None)
    assert settings.llm_provider == "mock"
    assert settings.email_provider == "dry_run"
    assert settings.max_topics == 4
    assert settings.lookback_hours == 12
    assert settings.briefing_timezone == "America/Sao_Paulo"
