"""Tests for Δ DELTA editorial HTML, Markdown, plain-text rendering and helpers."""

from __future__ import annotations

from datetime import date

import yaml

from executive_briefing.demo import build_demo_indicators
from executive_briefing.models import (
    AgendaItem,
    BriefingTopic,
    DailyBriefing,
    Perspective,
    Pillar,
    RadarNote,
    SourceCitation,
)
from executive_briefing.rendering.renderer import (
    BriefingRenderer,
    estimate_topic_read_minutes,
    format_date_editorial_pt,
    format_delta_pt,
    format_indicator_value,
    format_week_range_pt,
    get_delta_color,
    get_pillar_theme,
    sanitize_url,
)


def _sample_briefing() -> DailyBriefing:
    return DailyBriefing(
        edition_type="daily",
        edition_number=2,
        edition_date=date(2026, 12, 22),
        headline='Copom & Fed: "juros" em pausa <script>alert(1)</script>',
        executive_summary=["Resumo objetivo com A & B."],
        indicators=build_demo_indicators(),
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                region="BR_GLOBAL",
                status="evolving",
                relevance_score=8.7,
                title="Decisão monetária <script>xss()</script>",
                bluf="Copom e Fed mantiveram taxas de juros básicas inalteradas.",
                facts=["Selic mantida em 13,75% a.a."],
                why_it_matters="Define o piso do custo de capital no Brasil e no exterior.",
                perspectives=[
                    Perspective(viewpoint="Institucional", argument="Foco em desinflação."),
                    Perspective(viewpoint="Mercado", argument="Pressão sobre crédito corporativo."),
                ],
                executive_implications=["Custo de crédito corporativo segue restritivo."],
                what_to_watch="Ata do Copom na próxima terça-feira.",
                sources=[
                    SourceCitation(
                        source_name="Safe Source",
                        title="Official Release",
                        url="https://example.com/release",
                    ),
                    SourceCitation(
                        source_name="Unsafe Source",
                        title="Malicious Link",
                        url="javascript:alert(1)",
                    ),
                ],
                confidence_note="Baseado em fonte única; aguardar confirmação independente.",
                full_text_enriched=True,
            ),
            BriefingTopic(
                pillar=Pillar.BUSINESS_MANAGEMENT,
                region="BR",
                status="new",
                relevance_score=8.2,
                title="Fusão no setor logístico",
                bluf="Operadoras anunciam combinação de ativos.",
                facts=["Acordo cobre quatro estados."],
            ),
        ],
        radar=[
            RadarNote(
                pillar=Pillar.TECH_AI,
                title="Nova norma de auditoria",
                summary="Fornecedores padronizam logs.",
                source_name="TechReview",
                url="https://technologyreview.com/audit",
            )
        ],
        sources_consulted=2,
        articles_analyzed=4,
        estimated_read_minutes=6,
    )


def test_sanitize_url() -> None:
    assert sanitize_url("https://example.com/path") == "https://example.com/path"
    assert sanitize_url(" http://example.com ") == "http://example.com"
    assert sanitize_url("javascript:alert(1)") == ""
    assert sanitize_url("data:text/html,<script>") == ""
    assert sanitize_url("") == ""


def test_format_dates_indicators_and_delta_pt() -> None:
    assert format_date_editorial_pt(date(2026, 12, 23)) == "Quarta-feira, 23 de dezembro de 2026"
    assert format_indicator_value(13.75, "% a.a.") == "13,75% a.a."
    assert format_indicator_value(5.6635, "BRL") == "R$ 5,6635"
    assert format_indicator_value(93.05, "USD") == "US$ 93,05"
    assert format_indicator_value(166987.44, "pts") == "166.987 pts"
    assert format_indicator_value(17.35, "pts") == "17,35"
    assert format_indicator_value(4.82, "% (12m)") == "4,82% (12m)"
    assert format_delta_pt("+0.63%") == "▲ +0,63%"
    assert format_delta_pt("-0.0124") == "▼ -0,0124"
    assert format_delta_pt("+0.19 p.p.") == "▲ +0,19 p.p."
    assert format_delta_pt("estável") == "• estável"
    assert format_delta_pt(None) == ""
    assert get_delta_color("+0.63%", "up_good") == "#0f766e"
    assert get_delta_color("-0.63%", "up_good") == "#b45309"
    assert get_delta_color("+0.35", "up_stress") == "#b45309"
    assert get_delta_color("-0.0067", "up_stress") == "#0f766e"
    assert get_delta_color("+1.13%", "neutral") == "#334155"
    assert get_delta_color("estável", "up_good") == "#64748b"


def test_pillar_themes_and_topic_read_minutes() -> None:
    assert get_pillar_theme(Pillar.MACRO_MARKETS)["accent"] == "#1e3a8a"
    assert get_pillar_theme(Pillar.BUSINESS_MANAGEMENT)["accent"] == "#0f766e"
    assert get_pillar_theme(Pillar.POLITICS_REGULATION)["accent"] == "#9f1239"
    assert get_pillar_theme(Pillar.TECH_AI)["accent"] == "#4f46e5"
    assert estimate_topic_read_minutes(_sample_briefing().topics[0]) >= 1


def test_render_html_delta_identity_and_security() -> None:
    renderer = BriefingRenderer()
    html = renderer.render_html(_sample_briefing())
    assert "DELTA" in html
    assert "Δ" in html
    assert "Nº 2" in html
    assert "Terça-feira, 22 de dezembro de 2026" in html
    assert "O que mudou de verdade no Brasil, nos mercados e em IA." in html
    assert "#f8fafc" in html
    assert "ui-monospace" in html
    assert "tabular-nums" in html
    assert "Âncora macro" in html
    assert "Ibovespa" in html
    assert "S&amp;P 500" in html
    assert "Petróleo Brent" in html
    assert "VIX (Risco)" in html
    assert "166.987 pts" in html
    assert "US$ 93,05" in html
    assert "17,35" in html
    assert "@media screen and (max-width: 640px)" in html
    assert html.count("<style") == 2
    assert 'width="680"' not in html
    assert "email-container" in html
    assert 'name="color-scheme" content="light dark"' in html
    assert "@media (prefers-color-scheme: dark)" in html
    assert "mso-hide:all;" in html
    assert "Em 60 segundos" in html
    assert "Em 1 frase:" not in html
    assert 'href="#topic-1"' in html
    assert 'id="topic-1"' in html
    assert 'href="#top"' in html
    assert "#0f766e" in html
    assert "▼ -0,0067" in html
    assert "1/2" in html
    assert "Evolução" in html
    assert "Fonte única" in html
    assert "aguardar confirmação independente" in html
    # Regression: inline tag spacing must never be stripped by HTML compaction.
    assert "<strong>Selic Meta</strong>&nbsp;<span" in html
    assert "<strong>Selic Meta</strong><span" not in html
    assert "<strong>Fontes:</strong> " in html
    assert "<strong>Fontes:</strong><a" not in html
    # Regression: equal-height side-by-side cards with spacer columns.
    assert "stack-card" in html
    assert "stack-gap" in html
    assert "border-collapse:separate" in html
    # No backend/algorithm jargon exposed to the reader.
    assert "anti-viés" not in html.lower()
    assert "triagem semântica" not in html.lower()
    assert "enriquecimento de texto" not in html.lower()
    assert "Relevância 8,7/10" not in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert 'href="https://example.com/release"' in html
    assert "javascript:alert(1)" not in html


def test_render_html_full_edition_stays_well_under_gmail_clip_limit() -> None:
    sample_topic = _sample_briefing().topics[0]
    topics = [
        sample_topic.model_copy(
            update={
                "title": f"Tema estratégico {idx}: decisão relevante de mercado e regulação",
                "bluf": f"Resumo direto de uma frase para o tema {idx} com números verificados.",
                "facts": [
                    "Primeiro fato objetivo com impacto mensurável em 2026 e 2027."
                    for _ in range(4)
                ],
                "executive_implications": [
                    "Implicação prática objetiva para crédito, capital ou estratégia corporativa."
                    for _ in range(2)
                ],
            }
        )
        for idx in range(1, 7)
    ]
    radar = [
        RadarNote(
            pillar=Pillar.TECH_AI,
            title=f"Nota de radar {idx}",
            summary="Resumo objetivo de uma frase sobre sinal secundário relevante.",
            source_name="MIT Technology Review",
            url=f"https://technologyreview.com/radar-{idx}",
        )
        for idx in range(1, 6)
    ]
    full_briefing = _sample_briefing().model_copy(update={"topics": topics, "radar": radar})
    html = BriefingRenderer().render_html(full_briefing)
    assert len(html.encode("utf-8")) < 65_000


def test_render_markdown_delta_identity_and_frontmatter() -> None:
    renderer = BriefingRenderer()
    md = renderer.render_markdown(_sample_briefing())
    assert md.startswith("---\n")
    _, frontmatter_raw, body = md.split("---", 2)
    parsed = yaml.safe_load(frontmatter_raw)
    assert parsed["date"] == "2026-12-22"
    assert parsed["edition_type"] == "daily"
    assert parsed["edition_number"] == 2
    assert parsed["estimated_read_minutes"] == 6
    assert parsed["pillars"] == ["macro_markets", "business_management"]
    assert "**Δ DELTA**" in body
    assert "Edição nº 2" in body
    assert "Terça-feira, 22 de dezembro de 2026" in body
    assert "Copom & Fed" in body
    assert "## Em 60 segundos" in body
    assert "**Em 1 frase:**" not in body
    assert "**Âncora macro:**" in body
    assert "166.987 pts" in body
    assert "▼ -0,0067" in body
    assert "anti-viés" not in body.lower()
    assert "triagem semântica" not in body.lower()
    assert "Relevância 8,7/10" not in body
    assert "&amp;" not in body
    assert "#### Por que mexe o ponteiro" in body
    assert "**O que observar a seguir:**" in body
    assert "javascript:alert(1)" not in body
    assert "[Safe Source — Official Release](https://example.com/release)" in body


def test_render_plain_text_and_subject() -> None:
    renderer = BriefingRenderer()
    briefing = _sample_briefing()
    plain = renderer.render_plain_text(briefing)
    assert "Δ DELTA — Edição Diária · Edição nº 2" in plain
    assert "MESA DE ABERTURA · PULSO DIÁRIO" in plain
    assert "Âncora macro:" in plain
    assert "EM 60 SEGUNDOS" in plain
    assert "Em 1 frase:" not in plain
    assert "▼ -0,0067" in plain
    assert "anti-viés" not in plain.lower()
    assert "https://example.com/release" in plain
    assert "javascript:alert(1)" not in plain
    subject = renderer.build_subject(briefing)
    assert subject.startswith("Δ Delta | 22/12 — ")


def test_render_html_distinguishes_official_primary_and_single_source_badges() -> None:
    briefing = _sample_briefing()
    official_topic = briefing.topics[0].model_copy(
        update={
            "title": "Comunicado oficial do Banco Central",
            "confidence_note": "Fonte oficial primária.",
        }
    )
    single_topic = briefing.topics[1].model_copy(
        update={
            "title": "Exclusivo de mercado",
            "confidence_note": "Baseado em fonte única; aguardar confirmação independente.",
        }
    )
    renderer = BriefingRenderer()
    html_official_only = renderer.render_html(
        briefing.model_copy(update={"topics": [official_topic]})
    )
    assert "Fonte oficial" in html_official_only
    assert "aguardar confirmação independente" not in html_official_only
    assert "Fonte única" not in html_official_only

    html_both = renderer.render_html(
        briefing.model_copy(update={"topics": [official_topic, single_topic]})
    )
    assert "Fonte oficial" in html_both
    assert "Fonte única" in html_both
    assert "aguardar confirmação independente" in html_both


def test_render_weekly_edition_html_markdown_plain_and_subject() -> None:
    assert (
        format_week_range_pt(date(2026, 12, 21), date(2026, 12, 27))
        == "21 a 27 de dezembro de 2026"
    )
    assert (
        format_week_range_pt(date(2026, 12, 28), date(2027, 1, 3))
        == "28 dez 2026 a 3 jan 2027"
    )
    weekly = _sample_briefing().model_copy(
        update={
            "edition_type": "weekly",
            "edition_number": 1,
            "edition_date": date(2026, 12, 27),
            "week_start": date(2026, 12, 21),
            "week_end": date(2026, 12, 27),
            "headline": "Juros altos e corrida de IA dominam o fechamento do ano",
            "next_week_agenda": [
                AgendaItem(
                    window="Até 10/01/2027",
                    event="Decisão sobre controle de exportação de chips",
                    why_it_matters="Define risco de retaliação sobre minerais críticos.",
                    pillar=Pillar.POLITICS_REGULATION,
                ),
                AgendaItem(
                    window="Janeiro de 2027",
                    event="Publicação do balanço auditado",
                    why_it_matters="Esclarece provisões contábeis.",
                    pillar=Pillar.MACRO_MARKETS,
                ),
            ],
        }
    )
    renderer = BriefingRenderer()
    html = renderer.render_html(weekly)
    assert "Edição Semanal" in html
    assert "21 a 27 de dezembro de 2026" in html
    assert "Balanço da semana" in html
    assert "Grandes teses da semana" in html
    assert "Agenda da próxima semana" in html
    assert "Até 10/01/2027" in html
    assert "Leituras e sinais da semana" in html

    md = renderer.render_markdown(weekly)
    assert "week_start: '2026-12-21'" in md or "week_start: 2026-12-21" in md
    assert "## Grandes teses da semana" in md
    assert "## Agenda da próxima semana" in md
    assert "minerais críticos.\n\n- **[Janeiro de 2027]" in md

    plain = renderer.render_plain_text(weekly)
    assert "BALANÇO DA SEMANA · VARIAÇÃO SEMANAL" in plain
    assert "AGENDA DA PRÓXIMA SEMANA" in plain

    subject = renderer.build_subject(weekly)
    assert subject.startswith("Δ Delta Semanal | 21–27/12 — ")
