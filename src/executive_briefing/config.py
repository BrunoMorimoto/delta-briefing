"""Application settings and YAML source configuration loader."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from executive_briefing.models import ReaderProfileConfig, SourcesFileConfig


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    llm_provider: Literal["gemini", "openai", "anthropic", "mock"] = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    llm_triage_model: str = ""
    llm_synthesis_model: str = ""
    llm_editor_model: str = ""
    llm_fallback_model: str = ""
    gemini_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")

    email_provider: Literal["resend", "smtp", "dry_run"] = "dry_run"
    email_from: str = "Δ DELTA <briefing@yourdomain.com>"
    email_to: str = "you@yourdomain.com"

    resend_api_key: SecretStr = SecretStr("")

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(default=587, gt=0, le=65535)
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_use_tls: bool = True

    briefing_timezone: str = "America/Sao_Paulo"
    lookback_hours: int = Field(default=24, gt=0, le=168)
    max_topics: int = Field(default=6, ge=1, le=12)
    max_radar_notes: int = Field(default=5, ge=0, le=15)
    min_topic_score: float = Field(default=6.0, ge=0.0, le=10.0)
    enable_article_enrichment: bool = True
    enable_clarity_editor: bool = True
    memory_lookback_days: int = Field(default=7, ge=0, le=30)

    @property
    def effective_map_model(self) -> str:
        """Model identifier used for Stage 2A parallel per-pillar map triage."""
        return self.llm_model

    def _default_heavy_model(self) -> str:
        if self.llm_provider == "gemini" and self.llm_model == "gemini-3.5-flash-lite":
            return "gemini-3.5-flash"
        return self.llm_model

    @property
    def effective_triage_model(self) -> str:
        """Model identifier used for Stage 2B global editorial desk reduce triage."""
        return self.llm_triage_model.strip() or self._default_heavy_model()

    @property
    def effective_synthesis_model(self) -> str:
        """Model identifier used for Stage 4 parallel per-topic synthesis workers."""
        return self.llm_synthesis_model.strip() or self._default_heavy_model()

    @property
    def effective_editor_model(self) -> str:
        """Model identifier used for Stage 5 clarity and readability editing."""
        return self.llm_editor_model.strip() or self.effective_synthesis_model

    @property
    def effective_fallback_model(self) -> str:
        """Fallback model used automatically when a heavier Gemini model returns 503/429."""
        configured = self.llm_fallback_model.strip()
        if configured:
            return configured
        return self.llm_model if self.llm_provider == "gemini" else ""


def load_sources_config(path: Path) -> SourcesFileConfig:
    """Load and validate sources and indicators from a YAML file."""
    if not path.exists():
        raise FileNotFoundError(f"Sources configuration file not found: {path}")

    raw_data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw_data is None:
        return SourcesFileConfig()

    return SourcesFileConfig.model_validate(raw_data)


def load_reader_profile(path: Path) -> ReaderProfileConfig:
    """Load and validate an editorial reader profile YAML, or return defaults if absent."""
    if not path.exists():
        return ReaderProfileConfig()

    raw_data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw_data is None:
        return ReaderProfileConfig()

    return ReaderProfileConfig.model_validate(raw_data)
