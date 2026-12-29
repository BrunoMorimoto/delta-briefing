"""Tests for LLM retry, parallel workers, Clarity Editor, and Quality Auditor."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from executive_briefing.demo import build_demo_articles, build_demo_indicators
from executive_briefing.models import (
    AgendaItem,
    BriefingTopic,
    DailyBriefing,
    EditorialScore,
    Pillar,
    RadarNote,
    RawArticle,
    SourceCitation,
    TriagedEvent,
)
from executive_briefing.processing.clustering import cluster_articles
from executive_briefing.processing.triage import TriagedBundle
from executive_briefing.synthesis.auditor import (
    audit_briefing,
    check_number_preservation,
    detect_temporal_contradictions,
    detect_ungrounded_numbers,
)
from executive_briefing.synthesis.base import SynthesisError, parse_json_response
from executive_briefing.synthesis.engine import BriefingSynthesizer
from executive_briefing.synthesis.providers import (
    AnthropicProvider,
    GeminiProvider,
    MockLLMProvider,
    ModelCircuitBreaker,
    OpenAIProvider,
)
from executive_briefing.synthesis.refiner import EditorialRefiner


def test_parse_json_response_raw_and_fenced() -> None:
    assert parse_json_response('{"ok": true}') == {"ok": True}
    assert parse_json_response('```json\n{"ok": 1}\n```') == {"ok": 1}
    with pytest.raises(SynthesisError):
        parse_json_response("not valid json")
    with pytest.raises(SynthesisError):
        parse_json_response("[1, 2, 3]")


def test_gemini_provider_filters_thought_parts_and_retries_503() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert "secret-test-key" not in str(request.url)
        assert request.headers.get("x-goog-api-key") == "secret-test-key"
        if attempts == 1:
            return httpx.Response(503, text="temporary overload")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal reasoning...", "thought": True},
                                {"text": '{"headline": "ok"}'},
                            ]
                        }
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(api_key="secret-test-key", client=client)
        result = provider.generate_json("sys", "user")

    assert attempts == 2
    assert result == {"headline": "ok"}


def test_gemini_provider_does_not_retry_404() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(404, text="model not found")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SynthesisError) as exc_info:
            GeminiProvider(api_key="k", client=client).generate_json("s", "u")
    assert attempts == 1
    assert "model not found" in str(exc_info.value)


def test_gemini_provider_falls_back_on_persistent_503() -> None:
    called_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        called_urls.append(url)
        if "gemini-3.5-flash:" in url:
            return httpx.Response(503, text="high demand")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"fallback": true}'}]}}]},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(
            api_key="k",
            model="gemini-3.5-flash",
            fallback_model="gemini-3.5-flash-lite",
            client=client,
        )
        result = provider.generate_json("s", "u")

    assert result == {"fallback": True}
    assert any("gemini-3.5-flash:" in u for u in called_urls)
    assert any("gemini-3.5-flash-lite:" in u for u in called_urls)


def test_gemini_provider_circuit_breaker_skips_tripped_primary_model() -> None:
    called_urls: list[str] = []
    breaker = ModelCircuitBreaker(cooldown_seconds=300.0)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        called_urls.append(url)
        if "gemini-3.5-flash:" in url:
            return httpx.Response(429, text="rate limit")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first_provider = GeminiProvider(
            api_key="k",
            model="gemini-3.5-flash",
            fallback_model="gemini-3.5-flash-lite",
            circuit_breaker=breaker,
            client=client,
        )
        assert first_provider.generate_json("s", "u") == {"ok": True}
        first_call_primary_hits = sum("gemini-3.5-flash:" in u for u in called_urls)
        assert first_call_primary_hits == 3
        assert breaker.is_open("gemini-3.5-flash") is True

        called_urls.clear()
        second_provider = GeminiProvider(
            api_key="k",
            model="gemini-3.5-flash",
            fallback_model="gemini-3.5-flash-lite",
            circuit_breaker=breaker,
            client=client,
        )
        assert second_provider.generate_json("s", "u") == {"ok": True}
        assert not any("gemini-3.5-flash:" in u for u in called_urls)
        assert called_urls and "gemini-3.5-flash-lite:" in called_urls[0]


def test_openai_and_anthropic_providers_and_error_handling() -> None:
    with pytest.raises(SynthesisError):
        GeminiProvider(api_key="")
    with pytest.raises(SynthesisError):
        OpenAIProvider(api_key="")
    with pytest.raises(SynthesisError):
        AnthropicProvider(api_key="")

    def openai_ok(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer openai-key"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"status": "openai"}'}}]},
        )

    def anthropic_err(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "anthropic-key"
        return httpx.Response(400, text="bad request")

    with httpx.Client(transport=httpx.MockTransport(openai_ok)) as client:
        assert OpenAIProvider(api_key="openai-key", client=client).generate_json("s", "u") == {
            "status": "openai"
        }

    with httpx.Client(transport=httpx.MockTransport(anthropic_err)) as client:
        with pytest.raises(SynthesisError) as exc_info:
            AnthropicProvider(api_key="anthropic-key", client=client).generate_json("s", "u")
        assert "bad request" in str(exc_info.value)


def test_parallel_topic_workers_isolate_single_worker_failure() -> None:
    articles = build_demo_articles()[:2]
    bundles = [
        TriagedBundle(
            event=TriagedEvent(
                event_id="e1",
                pillar=Pillar.MACRO_MARKETS,
                region="GLOBAL",
                canonical_title="Valid Topic",
                article_ids=["A001"],
                selection_tier="topic",
                score=EditorialScore(impact=9, persistence=8, novelty=8, breadth=8),
            ),
            articles=[articles[0]],
        ),
        TriagedBundle(
            event=TriagedEvent(
                event_id="e2",
                pillar=Pillar.MACRO_MARKETS,
                region="GLOBAL",
                canonical_title="Broken Topic",
                article_ids=["A002"],
                selection_tier="topic",
                score=EditorialScore(impact=8, persistence=8, novelty=7, breadth=7),
            ),
            articles=[articles[1]],
        ),
    ]

    mock = MockLLMProvider()

    class FlakyWorkerProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            if "Broken Topic" in user_prompt:
                raise SynthesisError("simulated worker failure")
            return mock.generate_json(system_prompt, user_prompt)

    synth = BriefingSynthesizer(provider=FlakyWorkerProvider())
    briefing = synth.synthesize_from_triage(
        edition_date=date(2026, 12, 23),
        topic_bundles=bundles,
        radar_bundles=[],
        indicators=build_demo_indicators(),
        total_sources_consulted=2,
        total_articles_analyzed=2,
    )
    assert len(briefing.topics) == 1
    assert briefing.topics[0].title == "Valid Topic"
    assert any("Broken Topic" in w for w in briefing.quality_warnings)


def test_topic_worker_restores_bundle_sources_when_llm_returns_unverified_urls() -> None:
    articles = build_demo_articles()[:1]
    bundle = TriagedBundle(
        event=TriagedEvent(
            event_id="e1",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            canonical_title="Source Recovery Topic",
            article_ids=["A001"],
            selection_tier="topic",
            score=EditorialScore(impact=9, persistence=8, novelty=8, breadth=8),
        ),
        articles=articles,
    )

    class BadSourceProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return {
                "pillar": "macro_markets",
                "title": "Source Recovery Topic",
                "bluf": "Resumo.",
                "facts": ["Fato."],
                "sources": [
                    {
                        "source_name": "Invented",
                        "title": "Fake",
                        "url": "https://fake.example.com/404",
                    }
                ],
            }

    briefing = BriefingSynthesizer(provider=BadSourceProvider()).synthesize_from_triage(
        edition_date=date(2026, 12, 23),
        topic_bundles=[bundle],
        radar_bundles=[],
        indicators=[],
        total_sources_consulted=1,
        total_articles_analyzed=1,
    )
    assert len(briefing.topics[0].sources) == 1
    assert briefing.topics[0].sources[0].url == articles[0].url
    assert any("Restored verified bundle sources" in w for w in briefing.quality_warnings)


def test_editorial_refiner_preserves_urls_and_flags_dropped_numbers() -> None:
    original_url = "https://www.bcb.gov.br/detalhenoticia/pix"
    draft = DailyBriefing(
        edition_date=date(2026, 12, 23),
        headline="Rascunho",
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                region="BR",
                title="Lei do DTA-PDD",
                bluf="Nova lei libera R$ 160 bi em DTA-PDD para bancos.",
                facts=["Valor estimado supera R$ 160 bilhões em 2026."],
                sources=[SourceCitation(source_name="BCB", title="Nota", url=original_url)],
            )
        ],
    )

    class EditingProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return {
                "headline": "Manchete polida pelo editor",
                "executive_summary": ["Resumo revisado com clareza."],
                "topics": [
                    {
                        "title": "Lei libera créditos fiscais de bancos",
                        "bluf": "Nova lei libera DTA-PDD (créditos fiscais de provisão).",
                        "facts": ["Valor estimado supera bilhões em 2026."],  # dropped 160!
                    }
                ],
                "radar": [],
            }

    refined, warnings = EditorialRefiner(provider=EditingProvider()).refine(draft)
    assert refined.headline == "Manchete polida pelo editor"
    assert refined.topics[0].sources[0].url == original_url
    assert any("160" in w and "reverted" in w for w in warnings)
    # Topic should be reverted to the grounded draft so "160" is preserved.
    assert "160" in refined.topics[0].bluf
    assert check_number_preservation(draft.topics[0], refined.topics[0]) == []


def test_editorial_refiner_reverts_radar_note_on_dropped_numbers() -> None:
    draft = DailyBriefing(
        edition_date=date(2026, 12, 23),
        headline="Rascunho",
        radar=[
            RadarNote(
                pillar=Pillar.MACRO_MARKETS,
                title="Dólar cai",
                summary="Dólar recua para R$ 5,64 no pregão.",
                source_name="Agência Brasil",
                url="https://agenciabrasil.ebc.com.br/dolar",
            )
        ],
    )

    class RadarDroppingEditor:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return {
                "headline": "Rascunho",
                "executive_summary": [],
                "topics": [],
                "radar": [
                    {
                        "title": "Dólar cai",
                        "summary": "Dólar recua no pregão.",  # dropped 5,64!
                    }
                ],
            }

    refined, warnings = EditorialRefiner(provider=RadarDroppingEditor()).refine(draft)
    assert "5,64" in refined.radar[0].summary
    assert any("radar" in w.lower() and "reverted" in w for w in warnings)


def test_editorial_refiner_falls_back_gracefully_on_error() -> None:
    draft = DailyBriefing(
        edition_date=date(2026, 12, 23),
        headline="Original",
        topics=[
            BriefingTopic(
                pillar=Pillar.TECH_AI,
                title="Original Topic",
                facts=["Fato"],
            )
        ],
    )

    class BrokenEditor:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            raise SynthesisError("editor outage")

    result, warnings = EditorialRefiner(provider=BrokenEditor()).refine(draft)
    assert result.headline == "Original"
    assert len(warnings) == 1


def test_audit_briefing_strips_hallucinated_urls_and_flags_boilerplate() -> None:
    allowed = build_demo_articles()[:1]
    briefing = DailyBriefing(
        edition_date=date(2026, 12, 23),
        headline="Teste auditoria",
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                title="Tema auditado",
                bluf="Resumo curto.",
                facts=["Fato verificável."],
                why_it_matters="Este cenário exige monitoramento constante.",
                sources=[
                    SourceCitation(source_name="Valid", title="Valid", url=allowed[0].url),
                    SourceCitation(
                        source_name="Fake",
                        title="Invented",
                        url="https://hallucinated.example.com/nope",
                    ),
                ],
                confidence_note=None,
            )
        ],
        radar=[
            RadarNote(
                pillar=Pillar.TECH_AI,
                title="Radar fake",
                summary="Inventado.",
                source_name="Fake",
                url="https://hallucinated.example.com/radar",
            )
        ],
    )
    audited = audit_briefing(briefing, allowed)
    assert len(audited.topics[0].sources) == 1
    assert audited.topics[0].confidence_note is not None
    assert audited.radar == []
    assert any("unverified URL" in w for w in audited.quality_warnings)
    assert any("Boilerplate" in w for w in audited.quality_warnings)


def test_audit_briefing_detects_english_leak_without_false_positives() -> None:
    briefing = DailyBriefing(
        edition_date=date(2026, 12, 24),
        headline="Teste de idioma",
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                title="Federal Reserve holds benchmark rate steady",
                bluf="The central bank said that inflation progress with rates will remain slow.",
                facts=["Officials from the committee were cautious after the latest data."],
            ),
            BriefingTopic(
                pillar=Pillar.TECH_AI,
                title="Federal Reserve e Financial Times apontam efeito dos data centers nos EUA",
                bluf=(
                    "O relatório do Financial Times mostra que investimentos em data centers "
                    "pressionam o rendimento do Treasury e exigem planejamento para o setor."
                ),
                facts=[
                    "Analistas do Federal Reserve avaliaram o impacto sobre a energia nos EUA "
                    "entre 2026 e 2027, com expansão de contratos para grandes empresas."
                ],
            ),
        ],
    )
    audited = audit_briefing(briefing, allowed_articles=[])
    lang_warnings = [w for w in audited.quality_warnings if "Non-Portuguese" in w]
    assert len(lang_warnings) == 1
    assert "Federal Reserve holds benchmark rate steady" in lang_warnings[0]


def test_detect_temporal_contradictions_catches_past_extensions_and_ignores_past_metrics() -> None:
    ed_date = date(2026, 12, 24)
    bad = (
        "Os EUA e a China prorrogaram o acordo comercial até 10 de julho de 2026. "
        "A votação está prevista para agosto de 2026."
    )
    issues = detect_temporal_contradictions(bad, ed_date)
    assert len(issues) == 2

    good = (
        "A inflação acumulada até novembro de 2026 ficou em 4,82%. "
        "O acordo foi prorrogado até 10 de julho de 2027 e o leilão está marcado para 28/01/2027. "
        "Vigência prevista para dezembro de 2026."
    )
    assert detect_temporal_contradictions(good, ed_date) == []


def test_detect_ungrounded_numbers_flags_invented_figures_and_allows_rounding() -> None:
    source = build_demo_articles()[:1][0].model_copy(
        update={
            "title": "Minimum wage rises to R$ 1,743 in 2027",
            "summary": "Adjustment of 7.53% injects R$ 97.9 billion into the economy.",
            "content": "",
        }
    )
    topic = BriefingTopic(
        pillar=Pillar.MACRO_MARKETS,
        title="Reajuste do mínimo",
        bluf="Salário sobe para R$ 1.743 (+7,53%) e injeta R$ 98 bilhões em 2027.",
        facts=["Outro valor não citado é R$ 245 milhões e alta inventada de 19,4%."],
    )
    ungrounded = detect_ungrounded_numbers(topic, [source], indicators=[])
    assert "19,4%" in ungrounded
    assert "245" in ungrounded
    assert "1.743" not in ungrounded
    assert "7,53%" not in ungrounded
    assert "98" not in ungrounded


def test_editorial_refiner_allows_year_fix_when_resolving_temporal_contradiction() -> None:
    draft = DailyBriefing(
        edition_date=date(2026, 12, 24),
        headline="Trégua EUA-China",
        topics=[
            BriefingTopic(
                pillar=Pillar.POLITICS_REGULATION,
                region="GLOBAL",
                title="EUA e China estendem trégua",
                bluf="Países prorrogaram o acordo até 10 de julho de 2026.",
                facts=["Acordo estendido até 10 de julho de 2026."],
            )
        ],
    )

    class YearFixingEditor:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return {
                "headline": "Trégua EUA-China até 2027",
                "executive_summary": ["Acordo estendido até 10 de julho de 2027."],
                "topics": [
                    {
                        "title": "EUA e China estendem trégua",
                        "bluf": "Países prorrogaram o acordo até 10 de julho de 2027.",
                        "facts": ["Acordo estendido até 10 de julho de 2027."],
                    }
                ],
                "radar": [],
            }

    refined, warnings = EditorialRefiner(provider=YearFixingEditor()).refine(draft)
    assert "10 de julho de 2027" in refined.topics[0].bluf
    assert warnings == []


def test_synthesizer_legacy_errors_on_missing_prompt_and_bad_schema(tmp_path: Path) -> None:
    clusters = cluster_articles(build_demo_articles())
    missing_synth = BriefingSynthesizer(
        provider=MockLLMProvider(),
        prompt_path=tmp_path / "nope.md",
    )
    with pytest.raises(SynthesisError):
        missing_synth.synthesize(
            edition_date=date(2026, 12, 23),
            clusters=clusters,
            indicators=[],
        )

    class BrokenProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            del system_prompt, user_prompt
            return json.loads('{"headline": 123}')

    bad_synth = BriefingSynthesizer(
        provider=BrokenProvider(),
        prompt_path=Path("prompts/anti_bias_briefing.md"),
    )
    with pytest.raises(SynthesisError):
        bad_synth.synthesize(
            edition_date=date(2026, 12, 23),
            clusters=clusters,
            indicators=[],
        )


def test_audit_briefing_confidence_note_official_vs_single_vs_corroborated() -> None:
    inst_article = RawArticle(
        source_id="bcb-noticias",
        source_name="Banco Central do Brasil",
        pillar=Pillar.MACRO_MARKETS,
        region="BR",
        source_type="institutional",
        title="Nota técnica sobre liquidez",
        url="https://www.bcb.gov.br/detalhenoticia/1",
        summary="Banco Central publica regra de liquidez.",
    )
    wire_article = RawArticle(
        source_id="bbc-business",
        source_name="BBC Business",
        pillar=Pillar.BUSINESS_MANAGEMENT,
        region="GLOBAL",
        source_type="wire",
        title="Imperial Brands bid update",
        url="https://www.bbc.co.uk/news/articles/1",
        summary="Consortium submits offer.",
    )
    second_article = RawArticle(
        source_id="guardian-business",
        source_name="The Guardian Business",
        pillar=Pillar.BUSINESS_MANAGEMENT,
        region="GLOBAL",
        source_type="financial",
        title="Imperial Brands board considers offer",
        url="https://www.theguardian.com/business/1",
        summary="Board weighs proposal.",
    )
    briefing = DailyBriefing(
        edition_date=date(2026, 12, 24),
        headline="Resumo do dia",
        executive_summary=["Item 1"],
        topics=[
            BriefingTopic(
                pillar=Pillar.MACRO_MARKETS,
                region="BR",
                status="new",
                relevance_score=8.5,
                title="BC publica nota técnica de liquidez",
                bluf="Banco Central divulgou nova regra de liquidez.",
                facts=["Regra publicada pelo Banco Central."],
                sources=[
                    SourceCitation(
                        source_name="Banco Central do Brasil",
                        title="Nota técnica sobre liquidez",
                        url="https://www.bcb.gov.br/detalhenoticia/1",
                    )
                ],
                confidence_note="Baseado em fonte única; aguardar confirmação independente.",
            ),
            BriefingTopic(
                pillar=Pillar.BUSINESS_MANAGEMENT,
                region="GLOBAL",
                status="new",
                relevance_score=8.0,
                title="Oferta pela Imperial Brands",
                bluf="Consórcio apresentou proposta pela fabricante britânica.",
                facts=["Consórcio formalizou proposta de compra."],
                sources=[
                    SourceCitation(
                        source_name="BBC Business",
                        title="Imperial Brands bid update",
                        url="https://www.bbc.co.uk/news/articles/1",
                    )
                ],
                confidence_note=None,
            ),
            BriefingTopic(
                pillar=Pillar.BUSINESS_MANAGEMENT,
                region="GLOBAL",
                status="new",
                relevance_score=8.4,
                title="Conselho avalia proposta pela Imperial Brands",
                bluf="Duas fontes confirmam que conselho avalia oferta.",
                facts=["Conselho avalia os termos da oferta."],
                sources=[
                    SourceCitation(
                        source_name="BBC Business",
                        title="Imperial Brands bid update",
                        url="https://www.bbc.co.uk/news/articles/1",
                    ),
                    SourceCitation(
                        source_name="The Guardian Business",
                        title="Imperial Brands board considers offer",
                        url="https://www.theguardian.com/business/1",
                    ),
                ],
                confidence_note="Baseado em fonte única; aguardar confirmação independente.",
            ),
        ],
    )
    audited = audit_briefing(briefing, [inst_article, wire_article, second_article])
    assert audited.topics[0].confidence_note == "Fonte oficial primária."
    assert (
        audited.topics[1].confidence_note
        == "Baseado em fonte única; aguardar confirmação independente."
    )
    assert audited.topics[2].confidence_note is None


def test_audit_and_synthesize_weekly_with_agenda_checks() -> None:
    daily = DailyBriefing(
        edition_date=date(2026, 12, 24),
        headline="EUA e China prorrogam trégua",
        topics=[
            BriefingTopic(
                pillar=Pillar.POLITICS_REGULATION,
                region="GLOBAL",
                status="new",
                relevance_score=8.9,
                title="Trégua EUA-China até 2027",
                bluf="Países prorrogaram trégua até 10 de julho de 2027.",
                facts=["Extensão anunciada até 10 de julho de 2027."],
                what_to_watch="Decisão sobre projeto de chips de IA.",
                sources=[
                    SourceCitation(
                        source_name="BBC Business",
                        title="US and China extend truce",
                        url="https://www.bbc.co.uk/news/truce",
                    )
                ],
            )
        ],
    )
    weekly_art = RawArticle(
        source_id="bis-fsi",
        source_name="BIS Financial Stability Institute",
        pillar=Pillar.BUSINESS_MANAGEMENT,
        region="GLOBAL",
        source_type="institutional",
        title="Stablecoin 101 across regulators",
        url="https://www.bis.org/fsi/stablecoin-101",
        summary="Comparativo regulatório de stablecoins.",
    )
    synth = BriefingSynthesizer(provider=MockLLMProvider())
    briefing, _grounding = synth.synthesize_weekly(
        edition_date=date(2026, 12, 27),
        week_start=date(2026, 12, 21),
        week_end=date(2026, 12, 27),
        daily_briefings=[daily],
        weekly_articles=[weekly_art],
        indicators=build_demo_indicators(),
        total_sources_consulted=2,
        total_articles_analyzed=10,
    )
    assert briefing.edition_type == "weekly"
    assert briefing.daily_editions_synthesized == 1
    assert briefing.topics and briefing.radar and briefing.next_week_agenda

    bad_agenda_briefing = briefing.model_copy(
        update={
            "next_week_agenda": [
                AgendaItem(
                    window="Até 10 de julho de 2026",
                    event="Prorrogação do acordo comercial até 10 de julho de 2026",
                    why_it_matters="The central bank said that this will affect markets.",
                    pillar=Pillar.POLITICS_REGULATION,
                )
            ]
        }
    )
    audited = audit_briefing(bad_agenda_briefing, [weekly_art])
    assert any("Temporal contradiction:" in w and "agenda" in w for w in audited.quality_warnings)
    assert any("Non-Portuguese" in w and "agenda" in w for w in audited.quality_warnings)


def test_synthesize_weekly_normalizes_aliases_and_retries_schema_error() -> None:
    weekly_art = RawArticle(
        source_id="bis-fsi",
        source_name="BIS Financial Stability Institute",
        pillar=Pillar.BUSINESS_MANAGEMENT,
        region="GLOBAL",
        source_type="institutional",
        title="Stablecoin 101 across regulators",
        url="https://www.bis.org/fsi/stablecoin-101",
        summary="Comparativo regulatório de stablecoins.",
    )
    attempts = 0

    class FlakyWeeklyProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            nonlocal attempts
            del system_prompt
            attempts += 1
            if attempts == 1:
                assert "CRITICAL SCHEMA CORRECTION" not in user_prompt
                return {"topics": []}
            assert "CRITICAL SCHEMA CORRECTION" in user_prompt
            return {
                "title": "Regulação global de stablecoins avança",
                "summary": ["BIS compara regimes regulatórios de stablecoins."],
                "topics": [
                    {
                        "pillar": "business_management",
                        "region": "GLOBAL",
                        "canonical_title": "BIS compara regimes de stablecoins",
                        "summary": "Estudo analisa impacto nos balanços bancários.",
                        "sources": [
                            {
                                "source_name": "BIS Financial Stability Institute",
                                "title": "Stablecoin 101 across regulators",
                                "url": "https://www.bis.org/fsi/stablecoin-101",
                            }
                        ],
                    }
                ],
                "next_week_agenda": [
                    {
                        "date": "Próximos dias",
                        "title": "Reunião de supervisores financeiros",
                        "summary": "Acompanhamento de regras de reserva.",
                        "pillar": "macro_markets",
                    }
                ],
            }

    briefing, _grounding = BriefingSynthesizer(provider=FlakyWeeklyProvider()).synthesize_weekly(
        edition_date=date(2026, 12, 27),
        week_start=date(2026, 12, 21),
        week_end=date(2026, 12, 27),
        daily_briefings=[],
        weekly_articles=[weekly_art],
        indicators=build_demo_indicators(),
        total_sources_consulted=1,
        total_articles_analyzed=1,
    )
    assert attempts == 2
    assert briefing.headline == "Regulação global de stablecoins avança"
    assert briefing.topics[0].title == "BIS compara regimes de stablecoins"
    assert briefing.topics[0].facts == ["Estudo analisa impacto nos balanços bancários."]
    assert briefing.next_week_agenda[0].window == "Próximos dias"
    assert briefing.next_week_agenda[0].event == "Reunião de supervisores financeiros"


def test_parse_json_response_recovers_extra_data_leading_text_and_trailing_commas() -> None:
    assert parse_json_response('{"ok": true}}\nextra') == {"ok": True}
    assert parse_json_response('Result follows:\n{"a": 1, "items": [1, 2,],}') == {
        "a": 1,
        "items": [1, 2],
    }
    with pytest.raises(SynthesisError):
        parse_json_response("completely invalid text without braces")


def test_topic_and_radar_workers_retry_invalid_json_and_normalize_aliases() -> None:
    articles = build_demo_articles()[:2]
    topic_bundle = TriagedBundle(
        event=TriagedEvent(
            event_id="t1",
            pillar=Pillar.MACRO_MARKETS,
            region="BR",
            canonical_title="Decisão sobre liquidez",
            article_ids=["A001"],
            selection_tier="topic",
            score=EditorialScore(impact=9, persistence=8, novelty=8, breadth=8),
        ),
        articles=[articles[0]],
    )
    radar_bundle = TriagedBundle(
        event=TriagedEvent(
            event_id="r1",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            canonical_title="Atualização de IA",
            article_ids=["A002"],
            selection_tier="radar",
            score=EditorialScore(impact=6, persistence=6, novelty=6, breadth=6),
        ),
        articles=[articles[1]],
    )
    topic_calls = 0

    class RetryAliasProvider:
        def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
            nonlocal topic_calls
            del system_prompt
            if "single_topic_event" in user_prompt:
                topic_calls += 1
                if topic_calls == 1:
                    raise SynthesisError("LLM returned invalid JSON: Expecting ',' delimiter")
                return {
                    "headline": "BC ajusta regra de liquidez",
                    "summary": "Nova medida amplia exigência de reserva.",
                    "sources": [
                        {
                            "source_name": articles[0].source_name,
                            "title": articles[0].title,
                            "url": articles[0].url,
                        }
                    ],
                }
            if "radar_events" in user_prompt:
                return {
                    "notes": [
                        {"title": "Incomplete item dropped"},
                        {
                            "pillar": "tech_ai",
                            "title": "Nova atualização de modelo",
                            "bluf": "Reduz latência em operações corporativas.",
                            "source": articles[1].source_name,
                            "url": articles[1].url,
                        },
                    ]
                }
            return {}

    briefing = BriefingSynthesizer(provider=RetryAliasProvider()).synthesize_from_triage(
        edition_date=date(2026, 12, 29),
        topic_bundles=[topic_bundle],
        radar_bundles=[radar_bundle],
        indicators=build_demo_indicators(),
        total_sources_consulted=2,
        total_articles_analyzed=2,
    )
    assert topic_calls == 2
    assert briefing.topics[0].title == "BC ajusta regra de liquidez"
    assert briefing.topics[0].facts == ["Nova medida amplia exigência de reserva."]
    assert len(briefing.radar) == 1
    assert briefing.radar[0].title == "Nova atualização de modelo"
