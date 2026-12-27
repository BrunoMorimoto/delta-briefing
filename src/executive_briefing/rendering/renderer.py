"""Jinja2 and plain-text renderer for the Δ DELTA editorial briefing."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from jinja2 import Environment, FileSystemLoader

from executive_briefing.models import BriefingTopic, DailyBriefing, Pillar, PublicationConfig

DEFAULT_TEMPLATES_DIR = Path(__file__).parent / "templates"
_MAX_SUBJECT_HEADLINE_LEN = 140
_WORDS_PER_MINUTE = 190
_NUMBER_DOT_RE = re.compile(r"(\d+)\.(\d+)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_LEADING_WS_RE = re.compile(r"^[ \t]+", re.MULTILINE)
_TRAILING_WS_RE = re.compile(r"[ \t]+\n")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")

_WEEKDAYS_PT = (
    "Segunda-feira",
    "Terça-feira",
    "Quarta-feira",
    "Quinta-feira",
    "Sexta-feira",
    "Sábado",
    "Domingo",
)
_MONTHS_PT = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)

PILLAR_THEMES: dict[str, dict[str, str]] = {
    Pillar.MACRO_MARKETS.value: {"accent": "#1e3a8a", "bg": "#eff6ff", "text": "#1e40af"},
    Pillar.BUSINESS_MANAGEMENT.value: {"accent": "#0f766e", "bg": "#f0fdfa", "text": "#115e59"},
    Pillar.POLITICS_REGULATION.value: {"accent": "#9f1239", "bg": "#fff1f2", "text": "#9f1239"},
    Pillar.TECH_AI.value: {"accent": "#4f46e5", "bg": "#eef2ff", "text": "#3730a3"},
}
_DEFAULT_THEME: dict[str, str] = {"accent": "#334155", "bg": "#f1f5f9", "text": "#334155"}


def sanitize_url(url: str) -> str:
    """Return a stripped URL only if it uses http/https with a non-empty host."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return cleaned


def format_date_pt(value: date) -> str:
    """Format a date object in Brazilian DD/MM/YYYY notation."""
    return value.strftime("%d/%m/%Y")


def format_date_editorial_pt(value: date) -> str:
    """Format a date deterministically as 'Quarta-feira, 23 de dezembro de 2026'."""
    weekday = _WEEKDAYS_PT[value.weekday()]
    month = _MONTHS_PT[value.month - 1]
    return f"{weekday}, {value.day} de {month} de {value.year}"


def format_week_range_pt(week_start: date | None, week_end: date | None) -> str:
    """Format a week interval as '21 a 27 de dezembro de 2026'."""
    if not week_start or not week_end:
        return ""
    end_month = _MONTHS_PT[week_end.month - 1]
    if week_start.year == week_end.year and week_start.month == week_end.month:
        return f"{week_start.day} a {week_end.day} de {end_month} de {week_end.year}"
    start_month = _MONTHS_PT[week_start.month - 1][:3]
    end_month_short = end_month[:3]
    if week_start.year == week_end.year:
        return (
            f"{week_start.day} {start_month} a {week_end.day} {end_month_short} "
            f"de {week_end.year}"
        )
    return (
        f"{week_start.day} {start_month} {week_start.year} a "
        f"{week_end.day} {end_month_short} {week_end.year}"
    )


def format_indicator_value(value: float, unit: str) -> str:
    """Format a numeric indicator deterministically using Brazilian decimal rules."""
    normalized_unit = unit.strip()
    upper_unit = normalized_unit.upper()
    if upper_unit == "BRL":
        formatted_num = f"{value:,.4f}".replace(",", "_").replace(".", ",").replace("_", ".")
        return f"R$ {formatted_num}"
    if upper_unit == "USD":
        formatted_num = f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        return f"US$ {formatted_num}"
    if normalized_unit.lower() == "pts":
        if abs(value) >= 1000:
            formatted_int = f"{round(value):,}".replace(",", ".")
            return f"{formatted_int} pts"
        formatted_num = f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        return formatted_num
    formatted_num = f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    if normalized_unit.startswith("%"):
        return f"{formatted_num}{normalized_unit}"
    return f"{formatted_num} {normalized_unit}"


def format_delta_pt(delta: str | None) -> str:
    """Format indicator delta using Brazilian decimal comma and directional marker."""
    if not delta:
        return ""
    cleaned = delta.strip()
    if not cleaned:
        return ""
    localized = _NUMBER_DOT_RE.sub(r"\1,\2", cleaned)
    if localized.lower() == "estável":
        return f"• {localized}"
    if localized.startswith("+"):
        return f"▲ {localized}"
    if localized.startswith("-"):
        return f"▼ {localized}"
    return localized


def get_delta_color(delta: str | None, polarity: str = "neutral") -> str:
    """Return semantic editorial color for indicator deltas based on configured polarity."""
    if not delta:
        return "#64748b"
    cleaned = delta.strip()
    if not cleaned or cleaned.lower() == "estável":
        return "#64748b"
    is_up = cleaned.startswith("+")
    is_down = cleaned.startswith("-")
    if not is_up and not is_down:
        return "#64748b"
    if polarity == "up_good":
        return "#0f766e" if is_up else "#b45309"
    if polarity == "up_stress":
        return "#b45309" if is_up else "#0f766e"
    return "#334155"


def _compact_email_html(html: str) -> str:
    """Remove HTML comments and line indentation without stripping inline tag spacing."""
    without_comments = _HTML_COMMENT_RE.sub("", html)
    compacted = _LEADING_WS_RE.sub("", without_comments)
    compacted = _TRAILING_WS_RE.sub("\n", compacted)
    compacted = _MULTI_NEWLINE_RE.sub("\n", compacted)
    return compacted.strip()


def get_pillar_theme(pillar: str | Pillar) -> dict[str, str]:
    """Return accent, background, and text colors for an editorial pillar."""
    slug = pillar.value if isinstance(pillar, Pillar) else str(pillar)
    return PILLAR_THEMES.get(slug, _DEFAULT_THEME)


def estimate_topic_read_minutes(topic: BriefingTopic) -> int:
    """Estimate reading time in minutes for a single topic card."""
    chunks: list[str] = [topic.title, topic.bluf, *topic.facts, topic.why_it_matters]
    for perspective in topic.perspectives:
        chunks.append(perspective.viewpoint)
        chunks.append(perspective.argument)
    chunks.extend(topic.executive_implications)
    chunks.append(topic.what_to_watch)
    word_count = sum(len(chunk.split()) for chunk in chunks if chunk)
    return max(1, round(word_count / _WORDS_PER_MINUTE))


def format_score_pt(value: float) -> str:
    """Format a 0-10 editorial score using Brazilian decimal comma."""
    return f"{value:.1f}".replace(".", ",")


def render_frontmatter(briefing: DailyBriefing) -> str:
    """Render YAML frontmatter safely using yaml.safe_dump."""
    metadata: dict[str, object] = {
        "edition_type": briefing.edition_type,
        "date": briefing.edition_date.isoformat(),
        "headline": briefing.headline,
        "pillars": briefing.pillars_covered,
        "estimated_read_minutes": briefing.estimated_read_minutes,
        "sources_consulted": briefing.sources_consulted,
        "articles_analyzed": briefing.articles_analyzed,
    }
    if briefing.edition_number is not None:
        metadata["edition_number"] = briefing.edition_number
    if briefing.week_start is not None:
        metadata["week_start"] = briefing.week_start.isoformat()
    if briefing.week_end is not None:
        metadata["week_end"] = briefing.week_end.isoformat()
    dumped = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{dumped}\n---"


class BriefingRenderer:
    """Renders DailyBriefing editions into HTML, Markdown, and plain text."""

    def __init__(
        self,
        templates_dir: Path | None = None,
        publication: PublicationConfig | None = None,
    ) -> None:
        self._templates_dir = templates_dir or DEFAULT_TEMPLATES_DIR
        self._publication = publication or PublicationConfig()
        self._html_env = Environment(
            loader=FileSystemLoader(str(self._templates_dir)),
            autoescape=True,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._md_env = Environment(
            loader=FileSystemLoader(str(self._templates_dir)),
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        for env in (self._html_env, self._md_env):
            env.filters["safe_url"] = sanitize_url
            env.filters["fmt_date_pt"] = format_date_pt
            env.filters["fmt_date_editorial_pt"] = format_date_editorial_pt
            env.filters["fmt_week_range_pt"] = format_week_range_pt
            env.filters["fmt_indicator"] = format_indicator_value
            env.filters["fmt_delta_pt"] = format_delta_pt
            env.filters["delta_color"] = get_delta_color
            env.filters["fmt_score_pt"] = format_score_pt
            env.filters["pillar_theme"] = get_pillar_theme
            env.filters["topic_read_minutes"] = estimate_topic_read_minutes

    def render_html(self, briefing: DailyBriefing) -> str:
        """Render the modern Δ DELTA HTML edition compacted for email clients."""
        template = self._html_env.get_template("email.html.j2")
        return _compact_email_html(template.render(briefing=briefing, pub=self._publication))

    def render_markdown(self, briefing: DailyBriefing) -> str:
        """Render a Markdown edition with safe YAML frontmatter."""
        template = self._md_env.get_template("archive.md.j2")
        frontmatter = render_frontmatter(briefing)
        return (
            template.render(briefing=briefing, frontmatter=frontmatter, pub=self._publication)
            .strip()
            + "\n"
        )

    def render_plain_text(self, briefing: DailyBriefing) -> str:
        """Render a clean plain-text fallback suitable for multipart emails."""
        is_weekly = briefing.edition_type == "weekly"
        edition_label = (
            self._publication.weekly_label if is_weekly else self._publication.daily_label
        )
        number_part = f" · Edição nº {briefing.edition_number}" if briefing.edition_number else ""
        date_display = (
            format_week_range_pt(briefing.week_start, briefing.week_end)
            if is_weekly and briefing.week_start and briefing.week_end
            else format_date_editorial_pt(briefing.edition_date)
        )
        lines: list[str] = [
            f"{self._publication.symbol} {self._publication.name} — {edition_label}{number_part}",
            self._publication.tagline,
            f"{date_display} · ~{briefing.estimated_read_minutes} min de leitura",
            "=" * 64,
            briefing.headline,
            f"{briefing.sources_consulted} fontes independentes · {len(briefing.topics)} temas",
            "",
        ]

        if briefing.indicators:
            pulse = [ind for ind in briefing.indicators if ind.display_tier == "pulse"]
            anchors = [ind for ind in briefing.indicators if ind.display_tier == "anchor"]
            lines.append(
                "BALANÇO DA SEMANA · VARIAÇÃO SEMANAL"
                if is_weekly
                else "MESA DE ABERTURA · PULSO DIÁRIO"
            )
            lines.append("-" * 64)
            for ind in pulse or briefing.indicators:
                formatted_delta = format_delta_pt(ind.delta)
                delta_part = f" ({formatted_delta})" if formatted_delta else ""
                formatted_val = format_indicator_value(ind.value, ind.unit)
                lines.append(
                    f"- {ind.name}: {formatted_val}{delta_part} "
                    f"[{ind.reference_date} | {ind.source_name}]"
                )
            if anchors and pulse:
                anchor_items = [
                    f"{ind.name} {format_indicator_value(ind.value, ind.unit)}"
                    for ind in anchors
                ]
                lines.append(f"Âncora macro: {' · '.join(anchor_items)}")
            lines.append("")

        if briefing.topics:
            lines.append("EM 60 SEGUNDOS")
            lines.append("-" * 64)
            for idx, topic in enumerate(briefing.topics, start=1):
                read_min = estimate_topic_read_minutes(topic)
                summary_line = f" — {topic.bluf}" if topic.bluf else ""
                lines.append(
                    f"{idx}. [{topic.pillar_label} | {topic.region_label} | ~{read_min} min] "
                    f"{topic.title}{summary_line}"
                )
            lines.append("")
        elif briefing.executive_summary:
            lines.append("RESUMO DA EDIÇÃO")
            lines.append("-" * 64)
            for bullet in briefing.executive_summary:
                lines.append(f"* {bullet}")
            lines.append("")

        if briefing.topics:
            lines.append("GRANDES TESES DA SEMANA" if is_weekly else "EM FOCO")
            lines.append("-" * 64)
            for idx, topic in enumerate(briefing.topics, start=1):
                meta_parts = [topic.pillar_label, topic.region_label]
                if topic.status == "evolving":
                    meta_parts.append(topic.status_label)
                lines.append(f"{idx}. [{' | '.join(meta_parts)}] {topic.title}")
                lines.append("   O que aconteceu:")
                for fact in topic.facts:
                    lines.append(f"   - {fact}")
                if topic.why_it_matters:
                    lines.append(f"   Por que mexe o ponteiro: {topic.why_it_matters}")
                if topic.perspectives:
                    lines.append("   Forças em tensão:")
                    for perspective in topic.perspectives:
                        lines.append(f"   - {perspective.viewpoint}: {perspective.argument}")
                if topic.executive_implications:
                    lines.append("   Implicações práticas:")
                    for implication in topic.executive_implications:
                        lines.append(f"   - {implication}")
                if topic.what_to_watch:
                    lines.append(f"   O que observar a seguir: {topic.what_to_watch}")
                if topic.sources:
                    lines.append("   Fontes:")
                    for source in topic.sources:
                        safe_href = sanitize_url(source.url)
                        if safe_href:
                            lines.append(
                                f"   - {source.source_name} — {source.title} ({safe_href})"
                            )
                        else:
                            lines.append(f"   - {source.source_name} — {source.title}")
                    if topic.confidence_note:
                        lines.append(f"   ({topic.confidence_note})")
                lines.append("")

        if briefing.next_week_agenda:
            lines.append("AGENDA DA PRÓXIMA SEMANA")
            lines.append("-" * 64)
            for item in briefing.next_week_agenda:
                detail = f" — {item.why_it_matters}" if item.why_it_matters else ""
                lines.append(f"- [{item.window}] {item.event}{detail}")
            lines.append("")

        if briefing.radar:
            lines.append("LEITURAS E SINAIS DA SEMANA" if is_weekly else "RADAR RÁPIDO")
            lines.append("-" * 64)
            for note in briefing.radar:
                safe_href = sanitize_url(note.url)
                suffix = f" ({safe_href})" if safe_href else ""
                lines.append(
                    f"- [{note.pillar_label}] {note.title}: {note.summary} "
                    f"[{note.source_name}]{suffix}"
                )
            lines.append("")

        lines.append("-" * 64)
        lines.append(
            f"{self._publication.symbol} {self._publication.name} — {self._publication.colophon}"
        )
        return "\n".join(lines).strip() + "\n"

    def build_subject(self, briefing: DailyBriefing) -> str:
        """Build an unmistakable editorial inbox subject line."""
        headline = briefing.headline.strip()
        if len(headline) > _MAX_SUBJECT_HEADLINE_LEN:
            headline = headline[: _MAX_SUBJECT_HEADLINE_LEN - 1].rstrip() + "…"
        if briefing.edition_type == "weekly":
            if briefing.week_start and briefing.week_end:
                if briefing.week_start.month == briefing.week_end.month:
                    week_short = (
                        f"{briefing.week_start.day:02d}–{briefing.week_end.strftime('%d/%m')}"
                    )
                else:
                    week_short = (
                        f"{briefing.week_start.strftime('%d/%m')}–"
                        f"{briefing.week_end.strftime('%d/%m')}"
                    )
            else:
                week_short = briefing.edition_date.strftime("%d/%m")
            return (
                f"{self._publication.symbol} {self._publication.name.title()} Semanal | "
                f"{week_short} — {headline}"
            )
        short_date = briefing.edition_date.strftime("%d/%m")
        return (
            f"{self._publication.symbol} {self._publication.name.title()} | "
            f"{short_date} — {headline}"
        )
