"""Domain models for configuration, ingestion, triage, clustering, and briefing synthesis."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class Pillar(StrEnum):
    """Editorial pillars covered in the executive briefing."""

    MACRO_MARKETS = "macro_markets"
    BUSINESS_MANAGEMENT = "business_management"
    POLITICS_REGULATION = "politics_regulation"
    TECH_AI = "tech_ai"


PILLAR_LABELS_PT: dict[Pillar, str] = {
    Pillar.MACRO_MARKETS: "Macro & Mercados",
    Pillar.BUSINESS_MANAGEMENT: "Negócios & Gestão",
    Pillar.POLITICS_REGULATION: "Política, Regulação & Geopolítica",
    Pillar.TECH_AI: "Tecnologia & IA",
}

REGION_LABELS_PT: dict[str, str] = {
    "BR": "Brasil",
    "GLOBAL": "Global",
    "BR_GLOBAL": "Brasil & Global",
}


class PublicationConfig(BaseModel):
    """Editorial brand identity displayed across email, Markdown, and plain text."""

    symbol: str = "Δ"
    name: str = "DELTA"
    tagline: str = "O que mudou de verdade no Brasil, nos mercados e em IA."
    colophon: str = (
        "Fatos primeiro, forças em tensão e implicações práticas. "
        "Fontes originais linkadas para verificação direta."
    )
    daily_label: str = "Edição Diária"
    weekly_label: str = "Edição Semanal"


class SourceConfig(BaseModel):
    """Configuration for a single RSS news source."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    pillar: Pillar
    region: Literal["BR", "GLOBAL"]
    source_type: Literal["wire", "financial", "institutional", "tech"]
    language: Literal["pt", "en"]
    cadence: Literal["daily", "weekly"] = "daily"
    tier: Literal[1, 2, 3] = 2
    authority_weight: float = Field(default=0.85, ge=0.1, le=1.0)
    noise_prone: bool = False
    enabled: bool = True


class ReaderProfileConfig(BaseModel):
    """Editorial profile guiding Stage 1 Map-Reduce triage and diversity caps."""

    role_summary: str = (
        "Executivo corporativo de grande banco no Brasil com visão ampla (Brasil e Global)."
    )
    high_priority_themes: list[str] = Field(default_factory=list)
    medium_priority_themes: list[str] = Field(default_factory=list)
    deprioritize_or_discard: list[str] = Field(default_factory=list)
    max_topics_per_pillar: int = Field(default=2, ge=1, le=6)
    editorial_guidelines: list[str] = Field(default_factory=list)


class SourceRunStat(BaseModel):
    """Per-source health and editorial yield telemetry for a single run."""

    source_id: str
    source_name: str
    tier: int = 2
    status: Literal["ok", "error"] = "ok"
    fetched_count: int = 0
    selected_topic_count: int = 0
    selected_radar_count: int = 0
    error_message: str | None = None


class IndicatorConfig(BaseModel):
    """Configuration for a primary macro indicator from BCB SGS, FRED, or Yahoo."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    provider: Literal["bcb_sgs", "fred", "yahoo"] = "bcb_sgs"
    series_id: str | int
    unit: str = Field(min_length=1)
    display_tier: Literal["pulse", "anchor"] = "pulse"
    delta_mode: Literal["abs", "pct"] = "abs"
    delta_polarity: Literal["up_good", "up_stress", "neutral"] = "neutral"
    source_name: str = "BCB SGS"
    enabled: bool = True

    @field_validator("series_id")
    @classmethod
    def validate_series_id(cls, value: str | int) -> str | int:
        if isinstance(value, int):
            if value <= 0:
                raise ValueError("Numeric series_id must be positive.")
            return value
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("String series_id must not be empty.")
        return cleaned


class SourcesFileConfig(BaseModel):
    """Top-level schema for config/sources.yaml."""

    sources: list[SourceConfig] = Field(default_factory=list)
    market_indicators: list[IndicatorConfig] = Field(default_factory=list)


class RawArticle(BaseModel):
    """Normalized article fetched from a feed collector and optionally enriched."""

    source_id: str
    source_name: str
    pillar: Pillar
    region: Literal["BR", "GLOBAL"]
    source_type: Literal["wire", "financial", "institutional", "tech"]
    title: str
    url: str
    summary: str = ""
    published_at: datetime | None = None
    content: str = ""
    content_source: Literal["rss", "full_text"] = "rss"


class MarketIndicator(BaseModel):
    """Primary quantitative indicator displayed before narrative news."""

    id: str
    name: str
    value: float
    unit: str
    reference_date: str
    delta: str | None = None
    display_tier: Literal["pulse", "anchor"] = "pulse"
    delta_polarity: Literal["up_good", "up_stress", "neutral"] = "neutral"
    source_name: str


class ArticleCluster(BaseModel):
    """Group of articles describing the same underlying event across sources."""

    cluster_id: str
    pillar: Pillar
    representative_title: str
    articles: list[RawArticle]

    @property
    def source_count(self) -> int:
        """Number of distinct sources covering this cluster."""
        return len({article.source_id for article in self.articles})

    @property
    def source_types(self) -> list[str]:
        """Sorted list of distinct source types present in this cluster."""
        return sorted({article.source_type for article in self.articles})


class EditorialScore(BaseModel):
    """Multi-dimensional relevance score produced during editorial triage."""

    impact: float = Field(ge=0.0, le=10.0)
    persistence: float = Field(ge=0.0, le=10.0)
    novelty: float = Field(ge=0.0, le=10.0)
    breadth: float = Field(ge=0.0, le=10.0)

    @property
    def overall(self) -> float:
        """Weighted overall materiality score (0 to 10)."""
        return round(
            0.35 * self.impact
            + 0.30 * self.persistence
            + 0.20 * self.breadth
            + 0.15 * self.novelty,
            1,
        )


class TriagedEvent(BaseModel):
    """Single semantically grouped event evaluated in Stage 1 triage."""

    event_id: str = Field(min_length=1)
    pillar: Pillar
    region: Literal["BR", "GLOBAL", "BR_GLOBAL"] = "GLOBAL"
    canonical_title: str = Field(min_length=1)
    article_ids: list[str] = Field(min_length=1)
    selection_tier: Literal["topic", "radar", "discard"]
    score: EditorialScore
    rationale: str = ""
    status: Literal["new", "evolving"] = "new"


class TriagePlan(BaseModel):
    """Structured output returned by the Stage 1 semantic triage engine."""

    events: list[TriagedEvent] = Field(default_factory=list)
    discarded_count: int = Field(default=0, ge=0)


class SourceCitation(BaseModel):
    """Auditable citation referencing an input article."""

    source_name: str
    title: str
    url: str


class Perspective(BaseModel):
    """A single analytical angle or stakeholder viewpoint."""

    viewpoint: str
    argument: str


class BriefingTopic(BaseModel):
    """Structured anti-bias Smart Brevity topic card for the daily briefing."""

    pillar: Pillar
    region: Literal["BR", "GLOBAL", "BR_GLOBAL"] = "GLOBAL"
    status: Literal["new", "evolving"] = "new"
    relevance_score: float | None = None
    title: str
    bluf: str = ""
    facts: list[str] = Field(min_length=1)
    why_it_matters: str = ""
    perspectives: list[Perspective] = Field(default_factory=list)
    executive_implications: list[str] = Field(default_factory=list)
    what_to_watch: str = ""
    sources: list[SourceCitation] = Field(default_factory=list)
    confidence_note: str | None = None
    full_text_enriched: bool = False

    @property
    def pillar_label(self) -> str:
        """Localized Portuguese label for the topic pillar."""
        return PILLAR_LABELS_PT[self.pillar]

    @property
    def region_label(self) -> str:
        """Localized Portuguese label for the topic geography."""
        return REGION_LABELS_PT.get(self.region, self.region)

    @property
    def status_label(self) -> str:
        """Localized Portuguese continuity status label."""
        return "Evolução" if self.status == "evolving" else "Novo"


class RadarNote(BaseModel):
    """Short one-sentence radar note for secondary developments."""

    pillar: Pillar
    title: str
    summary: str
    source_name: str
    url: str

    @property
    def pillar_label(self) -> str:
        """Localized Portuguese label for the radar pillar."""
        return PILLAR_LABELS_PT[self.pillar]


class AgendaItem(BaseModel):
    """Concrete upcoming trigger or milestone for the weekly edition agenda."""

    window: str = Field(min_length=1)
    event: str = Field(min_length=1)
    why_it_matters: str = ""
    pillar: Pillar = Pillar.MACRO_MARKETS

    @property
    def pillar_label(self) -> str:
        """Localized Portuguese label for the agenda pillar."""
        return PILLAR_LABELS_PT[self.pillar]


class DailyBriefing(BaseModel):
    """Complete structured edition of the daily or weekly executive briefing."""

    edition_type: Literal["daily", "weekly"] = "daily"
    edition_number: int | None = None
    edition_date: date
    week_start: date | None = None
    week_end: date | None = None
    headline: str
    executive_summary: list[str] = Field(default_factory=list)
    indicators: list[MarketIndicator] = Field(default_factory=list)
    topics: list[BriefingTopic] = Field(default_factory=list)
    radar: list[RadarNote] = Field(default_factory=list)
    next_week_agenda: list[AgendaItem] = Field(default_factory=list)
    daily_editions_synthesized: int = 0
    sources_consulted: int = 0
    articles_analyzed: int = 0
    estimated_read_minutes: int = 5
    quality_warnings: list[str] = Field(default_factory=list)
    source_stats: list[SourceRunStat] = Field(default_factory=list)

    @property
    def pillars_covered(self) -> list[str]:
        """Unique pillar slugs covered in this edition."""
        seen: list[str] = []
        for topic in self.topics:
            if topic.pillar.value not in seen:
                seen.append(topic.pillar.value)
        return seen
