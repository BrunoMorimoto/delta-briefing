"""Tests for V3.5 Map-Reduce semantic triage, tier priority, and pillar diversity caps."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from executive_briefing.models import Pillar, RawArticle, ReaderProfileConfig, SourceConfig
from executive_briefing.processing.triage import TriageEngine, balance_candidates_round_robin
from executive_briefing.synthesis.base import SynthesisError
from executive_briefing.synthesis.providers import MockLLMProvider


def _art(
    source_id: str,
    title: str,
    url: str,
    *,
    pillar: Pillar = Pillar.MACRO_MARKETS,
    region: str = "BR",
) -> RawArticle:
    return RawArticle(
        source_id=source_id,
        source_name=source_id.upper(),
        pillar=pillar,
        region=region,  # type: ignore[arg-type]
        source_type="wire",
        title=title,
        url=url,
        summary=f"Resumo de {title}",
    )


def test_balance_candidates_prioritizes_tier_1_sources() -> None:
    sources = [
        SourceConfig(
            id="t3",
            name="Tier 3",
            url="https://t3.example.com/rss",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            source_type="tech",
            language="en",
            tier=3,
            authority_weight=0.72,
        ),
        SourceConfig(
            id="t1",
            name="Tier 1",
            url="https://t1.example.com/rss",
            pillar=Pillar.MACRO_MARKETS,
            region="BR",
            source_type="institutional",
            language="pt",
            tier=1,
            authority_weight=1.0,
        ),
    ]
    articles = [
        _art("t3", f"Tech {i}", f"https://t3.com/{i}", pillar=Pillar.TECH_AI) for i in range(5)
    ] + [_art("t1", f"BCB {i}", f"https://t1.com/{i}") for i in range(5)]
    balanced = balance_candidates_round_robin(
        articles,
        max_candidates=2,
        source_lookup={s.id: s for s in sources},
    )
    assert balanced[0].source_id == "t1"
    assert {item.source_id for item in balanced} == {"t1", "t3"}


def test_triage_engine_map_reduce_triggers_above_threshold() -> None:
    macro_titles = [
        "Copom mantém Selic estável",
        "Fed sinaliza cautela em juros",
        "Tesouro leilão prefixados LFT",
        "Câmbio PTAX recua frente dólar",
    ]
    biz_titles = [
        "Fusão entre varejistas nacionais",
        "Magalu alonga dívida bancária",
        "Petrobras revisa plano investimento",
        "Embraer amplia carteira pedidos",
    ]
    tech_titles = [
        "Nvidia lança arquitetura Blackwell",
        "OpenAI atualiza modelo corporativo",
        "TSMC expande fábrica semicondutores",
        "AWS anuncia data centers verdes",
    ]
    pol_titles = [
        "Senado vota reforma tributária",
        "STF julga marco fiscal",
        "União Europeia ajusta tarifas",
        "Congresso analisa energia limpa",
    ]
    articles = (
        [
            _art("bcb", t, f"https://bcb.gov.br/{i}", pillar=Pillar.MACRO_MARKETS)
            for i, t in enumerate(macro_titles)
        ]
        + [
            _art("bj", t, f"https://bj.com/{i}", pillar=Pillar.BUSINESS_MANAGEMENT)
            for i, t in enumerate(biz_titles)
        ]
        + [
            _art("ft", t, f"https://ft.com/{i}", pillar=Pillar.TECH_AI, region="GLOBAL")
            for i, t in enumerate(tech_titles)
        ]
        + [
            _art("p360", t, f"https://p360.com/{i}", pillar=Pillar.POLITICS_REGULATION)
            for i, t in enumerate(pol_titles)
        ]
    )

    engine = TriageEngine(
        provider=MockLLMProvider(),
        map_provider=MockLLMProvider(),
        prompt_path=Path("prompts/triage_rubric.md"),
        map_prompt_path=Path("prompts/triage_map.md"),
        reader_profile=ReaderProfileConfig(max_topics_per_pillar=2),
        map_threshold=10,
    )
    outcome = engine.triage(
        edition_date=date(2026, 12, 23),
        articles=articles,
        max_topics=6,
        max_radar_notes=5,
        min_topic_score=6.0,
    )
    assert outcome.used_map_reduce is True
    assert len(outcome.topics) == 6
    assert len(outcome.radar) == 5


def test_triage_engine_filters_hallucinated_ids_and_caps_pillar() -> None:
    captured_payload: dict[str, object] = {}

    class StubTriageProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt
            captured_payload.update(json.loads(user_prompt))
            return {
                "events": [
                    {
                        "event_id": "evt-1",
                        "pillar": "macro_markets",
                        "region": "BR",
                        "canonical_title": "Macro 1",
                        "article_ids": ["A001", "A999"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 9.0,
                            "persistence": 8.5,
                            "novelty": 8.0,
                            "breadth": 9.0,
                        },
                        "status": "evolving",
                    },
                    {
                        "event_id": "evt-2",
                        "pillar": "macro_markets",
                        "region": "BR",
                        "canonical_title": "Macro 2",
                        "article_ids": ["A002"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 8.5,
                            "persistence": 8.0,
                            "novelty": 8.0,
                            "breadth": 8.0,
                        },
                    },
                    {
                        "event_id": "evt-3",
                        "pillar": "macro_markets",
                        "region": "BR",
                        "canonical_title": "Macro 3",
                        "article_ids": ["A003"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 8.0,
                            "persistence": 7.5,
                            "novelty": 7.5,
                            "breadth": 7.5,
                        },
                    },
                    {
                        "event_id": "evt-bad",
                        "pillar": "tech_ai",
                        "region": "GLOBAL",
                        "canonical_title": "Alucinado",
                        "article_ids": ["A888"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 9.0,
                            "persistence": 9.0,
                            "novelty": 9.0,
                            "breadth": 9.0,
                        },
                    },
                ],
                "discarded_count": 1,
            }

    articles = [
        _art("bcb", "Macro 1", "https://bcb.gov.br/1"),
        _art("ft", "Macro 2", "https://ft.com/2"),
        _art("info", "Macro 3", "https://info.com/3"),
    ]
    engine = TriageEngine(
        provider=StubTriageProvider(),
        prompt_path=Path("prompts/triage_rubric.md"),
        reader_profile=ReaderProfileConfig(max_topics_per_pillar=2),
        map_threshold=50,
    )
    outcome = engine.triage(
        edition_date=date(2026, 12, 23),
        articles=articles,
        max_topics=2,
        max_radar_notes=5,
        min_topic_score=6.0,
        recent_headlines=["Decisão anterior"],
    )

    assert captured_payload["recent_headlines"] == ["Decisão anterior"]
    assert len(outcome.topics) == 2
    assert outcome.topics[0].event.article_ids == ["A001"]
    assert outcome.topics[0].event.status == "evolving"
    assert len(outcome.radar) == 1
    assert outcome.radar[0].event.event_id == "evt-3"
    assert outcome.discarded_count == 1


def test_triage_engine_blocks_topic_articles_and_overlapping_titles_in_radar() -> None:
    class OverlappingTriageProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return {
                "events": [
                    {
                        "event_id": "t1",
                        "pillar": "politics_regulation",
                        "region": "GLOBAL",
                        "canonical_title": "EUA e China prorrogam trégua comercial por seis meses",
                        "article_ids": ["A001"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 9.0,
                            "persistence": 8.5,
                            "novelty": 8.0,
                            "breadth": 9.0,
                        },
                    },
                    {
                        "event_id": "r-dup-id",
                        "pillar": "macro_markets",
                        "region": "GLOBAL",
                        "canonical_title": "Outro título completamente distinto",
                        "article_ids": ["A001"],
                        "selection_tier": "radar",
                        "score": {
                            "impact": 6.0,
                            "persistence": 6.0,
                            "novelty": 6.0,
                            "breadth": 6.0,
                        },
                    },
                    {
                        "event_id": "r-overlap-title",
                        "pillar": "tech_ai",
                        "region": "GLOBAL",
                        "canonical_title": (
                            "EUA e China prorrogam trégua comercial com foco em chips"
                        ),
                        "article_ids": ["A002"],
                        "selection_tier": "radar",
                        "score": {
                            "impact": 6.2,
                            "persistence": 6.0,
                            "novelty": 6.0,
                            "breadth": 6.0,
                        },
                    },
                    {
                        "event_id": "r-valid",
                        "pillar": "tech_ai",
                        "region": "GLOBAL",
                        "canonical_title": "Palo Alto Networks compra Terra Security",
                        "article_ids": ["A003"],
                        "selection_tier": "radar",
                        "score": {
                            "impact": 6.1,
                            "persistence": 6.0,
                            "novelty": 6.0,
                            "breadth": 6.0,
                        },
                    },
                ],
                "discarded_count": 0,
            }

    articles = [
        _art("ft", "US China extend trade truce", "https://ft.com/1", pillar=Pillar.MACRO_MARKETS),
        _art("ars", "US China truce chip limits", "https://ars.com/2", pillar=Pillar.TECH_AI),
        _art("tc", "Palo Alto acquires Terra Security", "https://tc.com/3", pillar=Pillar.TECH_AI),
    ]
    outcome = TriageEngine(
        provider=OverlappingTriageProvider(),
        prompt_path=Path("prompts/triage_rubric.md"),
        map_threshold=50,
    ).triage(
        edition_date=date(2026, 12, 23),
        articles=articles,
        max_topics=4,
        max_radar_notes=5,
        min_topic_score=6.0,
    )
    assert [b.event.event_id for b in outcome.topics] == ["t1"]
    assert [b.event.event_id for b in outcome.radar] == ["r-valid"]


def test_triage_reduce_normalizes_missing_canonical_title_from_alias_and_finalists() -> None:
    """Reproduce Dec 29 incident: flash-lite omitted canonical_title in Reduce."""
    articles = [
        _art(
            "bcb",
            "Copom mantém Selic estável",
            "https://bcb.gov.br/1",
            pillar=Pillar.MACRO_MARKETS,
        ),
        _art(
            "ft",
            "Global banks raise liquidity",
            "https://ft.com/1",
            pillar=Pillar.BUSINESS_MANAGEMENT,
        ),
    ]

    class MissingTitleReduceProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt
            payload = json.loads(user_prompt)
            if "triage_candidates" in payload:
                return {
                    "events": [
                        {
                            "event_id": "evt-01",
                            "pillar": "macro_markets",
                            "region": "BR",
                            "title": "Copom mantém taxa Selic inalterada",
                            "ids": ["A001"],
                            "tier": "topic",
                            "scores": {
                                "impact": 9.0,
                                "persistence": 8.0,
                                "novelty": 7.5,
                                "breadth": 8.5,
                            },
                        },
                        {
                            "event_id": "evt-02",
                            "pillar": "business_management",
                            "region": "GLOBAL",
                            "article_ids": ["A002"],
                            "selection_tier": "topic",
                            "score": 8.0,
                        },
                    ],
                    "discarded_count": 0,
                }
            return {"events": [], "discarded_count": 0}

    outcome = TriageEngine(
        provider=MissingTitleReduceProvider(),
        prompt_path=Path("prompts/triage_rubric.md"),
        map_threshold=50,
    ).triage(
        edition_date=date(2026, 12, 29),
        articles=articles,
        max_topics=4,
        max_radar_notes=2,
        min_topic_score=6.0,
    )
    titles = {b.event.canonical_title for b in outcome.topics}
    assert "Copom mantém taxa Selic inalterada" in titles
    assert "Global banks raise liquidity" in titles


def test_triage_reduce_retries_schema_error_before_falling_back() -> None:
    articles = [
        _art("bcb", "BCB publica regra de capital", "https://bcb.gov.br/cap"),
        _art("cvm", "CVM atualiza norma de fundos", "https://cvm.gov.br/fundos"),
    ]
    calls = 0

    class RetryThenOkProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            nonlocal calls
            del system_prompt
            calls += 1
            if calls == 1:
                assert "CRITICAL SCHEMA CORRECTION" not in user_prompt
                return {"events": [], "discarded_count": 0}
            assert "CRITICAL SCHEMA CORRECTION" in user_prompt
            return {
                "events": [
                    {
                        "event_id": "evt-01",
                        "pillar": "macro_markets",
                        "region": "BR",
                        "canonical_title": "BC publica nova regra de capital",
                        "article_ids": ["A001"],
                        "selection_tier": "topic",
                        "score": {
                            "impact": 8.5,
                            "persistence": 8.0,
                            "novelty": 8.0,
                            "breadth": 8.0,
                        },
                    }
                ],
                "discarded_count": 1,
            }

    outcome = TriageEngine(
        provider=RetryThenOkProvider(),
        prompt_path=Path("prompts/triage_rubric.md"),
        map_threshold=50,
    ).triage(
        edition_date=date(2026, 12, 29),
        articles=articles,
        max_topics=4,
        max_radar_notes=2,
        min_topic_score=6.0,
    )
    assert calls == 2
    assert [b.event.canonical_title for b in outcome.topics] == ["BC publica nova regra de capital"]


def test_triage_reduce_falls_back_deterministically_to_map_finalists_on_persistent_error() -> None:
    mock = MockLLMProvider()
    articles = [
        _art("bcb", f"BCB norma {i}", f"https://bcb.gov.br/{i}", pillar=Pillar.MACRO_MARKETS)
        for i in range(4)
    ] + [
        _art("tc", f"AI launch {i}", f"https://tc.com/{i}", pillar=Pillar.TECH_AI)
        for i in range(4)
    ]

    class BrokenReduceProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            raise SynthesisError("persistent 503 during reduce")

    outcome = TriageEngine(
        provider=BrokenReduceProvider(),
        map_provider=mock,
        prompt_path=Path("prompts/triage_rubric.md"),
        map_prompt_path=Path("prompts/triage_map.md"),
        map_threshold=2,
    ).triage(
        edition_date=date(2026, 12, 29),
        articles=articles,
        max_topics=4,
        max_radar_notes=3,
        min_topic_score=6.0,
    )
    assert outcome.used_map_reduce is True
    assert len(outcome.topics) >= 1
