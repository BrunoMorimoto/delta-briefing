"""Offline demo dataset for smoke-testing the V2 pipeline without network calls."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from executive_briefing.models import MarketIndicator, Pillar, RawArticle


def build_demo_articles(reference_time: datetime | None = None) -> list[RawArticle]:
    """Return realistic sample articles across all four pillars including multi-source overlap."""
    now = reference_time or datetime.now(tz=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    return [
        RawArticle(
            source_id="fed-monetary",
            source_name="Federal Reserve Monetary Policy",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            source_type="institutional",
            title="Federal Reserve holds benchmark interest rate steady citing inflation progress",
            url="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261222a.htm",
            summary=(
                "The FOMC kept the target range unchanged and emphasized data-dependent "
                "guidance for the next meeting."
            ),
            published_at=now - timedelta(hours=3),
        ),
        RawArticle(
            source_id="financial-times",
            source_name="Financial Times",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            source_type="financial",
            title="Federal Reserve holds interest rate steady amid uneven inflation progress",
            url="https://www.ft.com/content/demo-fed-rate-decision",
            summary=(
                "Treasury yields moved modestly after the decision as investors reassessed "
                "the timing of future policy adjustments."
            ),
            published_at=now - timedelta(hours=2),
        ),
        RawArticle(
            source_id="bcb-noticias",
            source_name="Banco Central do Brasil",
            pillar=Pillar.MACRO_MARKETS,
            region="BR",
            source_type="institutional",
            title="Banco Central detalha cronograma de segurança cibernética para o Pix",
            url="https://www.bcb.gov.br/detalhenoticia/demo-pix-seguranca",
            summary=(
                "Novas exigências de monitoramento e resposta a incidentes entram em vigor "
                "para instituições participantes do arranjo de pagamentos instantâneos."
            ),
            published_at=now - timedelta(hours=4),
        ),
        RawArticle(
            source_id="brazil-journal",
            source_name="Brazil Journal",
            pillar=Pillar.BUSINESS_MANAGEMENT,
            region="BR",
            source_type="financial",
            title="Grandes bancos aceleram alocação em crédito corporativo estruturado",
            url="https://braziljournal.com/demo-credito-corporativo-bancos",
            summary=(
                "Originação em operações com garantias reais cresce acima da média do "
                "mercado diante da seletividade em emissores alavancados."
            ),
            published_at=now - timedelta(hours=5),
        ),
        RawArticle(
            source_id="bbc-business",
            source_name="BBC Business",
            pillar=Pillar.BUSINESS_MANAGEMENT,
            region="GLOBAL",
            source_type="wire",
            title="Major European logistics groups announce cross-border merger talks",
            url="https://www.bbc.com/news/business/demo-logistics-merger",
            summary=(
                "The proposed combination seeks to consolidate freight hubs across four "
                "countries and reduce corridor transit times."
            ),
            published_at=now - timedelta(hours=4),
        ),
        RawArticle(
            source_id="poder360",
            source_name="Poder360",
            pillar=Pillar.POLITICS_REGULATION,
            region="BR",
            source_type="wire",
            title="Congresso avança em votação de marco regulatório para energia limpa",
            url="https://www.poder360.com.br/demo-marco-energia-limpa",
            summary=(
                "Texto estabelece diretrizes de incentivo e governança para projetos de "
                "armazenamento e transmissão em alta tensão."
            ),
            published_at=now - timedelta(hours=6),
        ),
        RawArticle(
            source_id="mit-tech-review",
            source_name="MIT Technology Review",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            source_type="tech",
            title="Enterprise software vendors adopt standardized AI audit logs",
            url="https://www.technologyreview.com/demo-enterprise-ai-audit-logs",
            summary=(
                "Cloud providers and regulated industries are aligning on immutable event "
                "schemas to meet upcoming compliance mandates."
            ),
            published_at=now - timedelta(hours=7),
        ),
        RawArticle(
            source_id="techcrunch",
            source_name="TechCrunch",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            source_type="tech",
            title="Semiconductor packaging startup raises Series B for regional fabs",
            url="https://techcrunch.com/demo-packaging-series-b",
            summary=(
                "Funding will expand automated testing lines focused on industrial and "
                "automotive edge processors."
            ),
            published_at=now - timedelta(hours=8),
        ),
    ]


def build_demo_indicators() -> list[MarketIndicator]:
    """Return realistic sample BR + Global pulse and anchor indicators for offline runs."""
    return [
        MarketIndicator(
            id="ibovespa",
            name="Ibovespa",
            value=166987.44,
            unit="pts",
            reference_date="23/12/2026",
            delta="+0.63%",
            display_tier="pulse",
            delta_polarity="up_good",
            source_name="B3 / Yahoo (demo)",
        ),
        MarketIndicator(
            id="sp500",
            name="S&P 500",
            value=7378.44,
            unit="pts",
            reference_date="23/12/2026",
            delta="+0.83%",
            display_tier="pulse",
            delta_polarity="up_good",
            source_name="FRED (demo)",
        ),
        MarketIndicator(
            id="usd-brl-ptax",
            name="USD/BRL (PTAX)",
            value=5.6568,
            unit="BRL",
            reference_date="23/12/2026",
            delta="-0.0067",
            display_tier="pulse",
            delta_polarity="up_stress",
            source_name="BCB SGS (demo)",
        ),
        MarketIndicator(
            id="us-10y-treasury",
            name="US 10Y Treasury",
            value=5.02,
            unit="% a.a.",
            reference_date="22/12/2026",
            delta="estável",
            display_tier="pulse",
            delta_polarity="up_stress",
            source_name="FRED (demo)",
        ),
        MarketIndicator(
            id="brent-oil",
            name="Petróleo Brent",
            value=93.05,
            unit="USD",
            reference_date="22/12/2026",
            delta="+1.13%",
            display_tier="pulse",
            delta_polarity="neutral",
            source_name="FRED (demo)",
        ),
        MarketIndicator(
            id="vix",
            name="VIX (Risco)",
            value=17.35,
            unit="pts",
            reference_date="22/12/2026",
            delta="+0.35",
            display_tier="pulse",
            delta_polarity="up_stress",
            source_name="FRED (demo)",
        ),
        MarketIndicator(
            id="selic-meta",
            name="Selic Meta",
            value=13.75,
            unit="% a.a.",
            reference_date="22/12/2026",
            delta="estável",
            display_tier="anchor",
            delta_polarity="up_stress",
            source_name="BCB SGS (demo)",
        ),
        MarketIndicator(
            id="ipca-12m",
            name="IPCA 12m",
            value=4.82,
            unit="% (12m)",
            reference_date="01/11/2026",
            delta="+0.19 p.p.",
            display_tier="anchor",
            delta_polarity="up_stress",
            source_name="BCB SGS (demo)",
        ),
        MarketIndicator(
            id="fed-funds",
            name="Fed Funds",
            value=4.14,
            unit="% a.a.",
            reference_date="22/12/2026",
            delta="estável",
            display_tier="anchor",
            delta_polarity="up_stress",
            source_name="FRED (demo)",
        ),
    ]
