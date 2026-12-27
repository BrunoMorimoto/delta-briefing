"""Tests for parallel RSS, BCB SGS/FRED collectors, and selective ArticleEnricher."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime

import httpx

from executive_briefing.collectors.enrichment import ArticleEnricher, extract_article_text
from executive_briefing.collectors.market_data import MarketDataCollector
from executive_briefing.collectors.rss import RSSCollector, strip_html
from executive_briefing.models import IndicatorConfig, Pillar, RawArticle, SourceConfig


def test_strip_html_cleans_tags_and_entities() -> None:
    raw = "<p>Inflation &amp; <b>rates</b>   rose&nbsp;slightly</p>"
    assert strip_html(raw) == "Inflation & rates rose slightly"


def test_rss_collector_extracts_content_encoded_and_returns_stats() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    recent_pub = format_datetime(now - timedelta(hours=2), usegmt=True)
    old_pub = format_datetime(now - timedelta(hours=48), usegmt=True)
    rich_body = "Detailed central bank policy context with concrete numbers. " * 8

    valid_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel><title>Test Feed</title>
        <item>
          <title><![CDATA[Central Bank &amp; <i>Markets</i>]]></title>
          <link>https://example.com/recent</link>
          <description><![CDATA[<p>Fresh update on rates.</p>]]></description>
          <content:encoded><![CDATA[<p>{rich_body}</p>]]></content:encoded>
          <pubDate>{recent_pub}</pubDate>
        </item>
        <item>
          <title>Old Item</title>
          <link>https://example.com/old</link>
          <description>Should be excluded.</description>
          <pubDate>{old_pub}</pubDate>
        </item>
      </channel>
    </rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "valid" in str(request.url):
            return httpx.Response(200, text=valid_xml)
        if "error" in str(request.url):
            return httpx.Response(500, text="Internal error")
        return httpx.Response(200, text="<<<not xml>>>")

    sources = [
        SourceConfig(
            id="ok",
            name="OK Feed",
            url="https://example.com/valid.xml",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            source_type="institutional",
            language="en",
            tier=1,
            authority_weight=1.0,
            enabled=True,
        ),
        SourceConfig(
            id="err",
            name="Error Feed",
            url="https://example.com/error.xml",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            source_type="wire",
            language="en",
            enabled=True,
        ),
        SourceConfig(
            id="bad",
            name="Malformed Feed",
            url="https://example.com/bad.xml",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            source_type="tech",
            language="en",
            tier=3,
            enabled=True,
        ),
        SourceConfig(
            id="off",
            name="Disabled Feed",
            url="https://example.com/disabled.xml",
            pillar=Pillar.TECH_AI,
            region="GLOBAL",
            source_type="tech",
            language="en",
            enabled=False,
        ),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = RSSCollector(client=client)
        articles, stats = collector.collect_with_stats(
            sources,
            lookback_hours=24,
            reference_time=now,
        )

    assert len(articles) == 1
    assert articles[0].title == "Central Bank & Markets"
    assert articles[0].summary == "Fresh update on rates."
    assert articles[0].content_source == "full_text"
    assert "concrete numbers" in articles[0].content
    assert [s.source_id for s in stats] == ["ok", "err", "bad"]
    assert stats[0].status == "ok" and stats[0].fetched_count == 1 and stats[0].tier == 1
    assert stats[1].status == "error"
    assert stats[2].status == "error"


def test_market_data_collector_sorts_bcb_retries_304_and_parses_fred() -> None:
    ipca_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ipca_calls
        url = str(request.url)
        if "sgs.432" in url:
            assert "dataInicial=" in url and "dataFinal=23/12/2026" in url
            return httpx.Response(
                200,
                json=[
                    {"data": "27/01/2027", "valor": "13,25"},
                    {"data": "22/12/2026", "valor": "13,75"},
                    {"data": "21/12/2026", "valor": "14,00"},
                ],
            )
        if "sgs.1/" in url or "sgs.1?" in url:
            return httpx.Response(
                200,
                json=[
                    {"data": "21/12/2026", "valor": "5.6759"},
                    {"data": "22/12/2026", "valor": "5.6635"},
                ],
            )
        if "sgs.13522" in url:
            ipca_calls += 1
            if ipca_calls == 1:
                return httpx.Response(304, text="")
            return httpx.Response(
                200,
                json=[
                    {"data": "01/10/2026", "valor": "4,63"},
                    {"data": "01/11/2026", "valor": "4,82"},
                ],
            )
        if "id=DGS10" in url:
            return httpx.Response(
                200,
                text=(
                    "observation_date,DGS10\n"
                    "2026-12-18,4.98\n"
                    "2026-12-19,.\n"
                    "2026-12-21,5.02\n"
                ),
            )
        if "id=VIXCLS" in url:
            return httpx.Response(
                200,
                text=(
                    "observation_date,VIXCLS\n"
                    "2026-12-19,17.00\n"
                    "2026-12-22,17.35\n"
                ),
            )
        if "finance.yahoo.com" in url:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "timestamp": [1797969600, 1798056000],
                                "indicators": {"quote": [{"close": [165945.0, 166987.44]}]},
                            }
                        ]
                    }
                },
            )
        return httpx.Response(502, text="Bad gateway")

    configs = [
        IndicatorConfig(
            id="ibov",
            name="Ibovespa",
            provider="yahoo",
            series_id="^BVSP",
            unit="pts",
            display_tier="pulse",
            delta_mode="pct",
            delta_polarity="up_good",
            source_name="B3 / Yahoo",
        ),
        IndicatorConfig(
            id="selic",
            name="Selic",
            series_id=432,
            unit="% a.a.",
            display_tier="anchor",
            delta_polarity="up_stress",
        ),
        IndicatorConfig(
            id="ptax",
            name="USD/BRL",
            series_id=1,
            unit="BRL",
            delta_polarity="up_stress",
        ),
        IndicatorConfig(id="ipca", name="IPCA 12m", series_id=13522, unit="% (12m)"),
        IndicatorConfig(
            id="us10y",
            name="US 10Y Treasury",
            provider="fred",
            series_id="DGS10",
            unit="% a.a.",
            source_name="FRED",
        ),
        IndicatorConfig(
            id="vix",
            name="VIX (Risco)",
            provider="fred",
            series_id="VIXCLS",
            unit="pts",
            delta_polarity="up_stress",
            source_name="FRED",
        ),
        IndicatorConfig(id="fail", name="Fail", series_id=999, unit="%"),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = MarketDataCollector(client=client)
        indicators = collector.collect(configs, reference_date=date(2026, 12, 23))

    assert ipca_calls == 2
    assert [item.id for item in indicators] == ["ibov", "selic", "ptax", "ipca", "us10y", "vix"]
    by_id = {item.id: item for item in indicators}
    assert by_id["ibov"].delta == "+0.63%"
    assert by_id["ibov"].display_tier == "pulse"
    assert by_id["ibov"].delta_polarity == "up_good"
    assert by_id["selic"].display_tier == "anchor"
    assert by_id["selic"].reference_date == "22/12/2026"
    assert by_id["selic"].value == 13.75
    assert by_id["selic"].delta == "-0.25 p.p."
    assert by_id["ptax"].delta == "-0.0124"
    assert by_id["vix"].delta == "+0.35"
    assert by_id["vix"].delta_polarity == "up_stress"
    assert by_id["ipca"].value == 4.82
    assert by_id["us10y"].delta == "+0.04 p.p."


def test_extract_article_text_prioritizes_article_and_skips_chrome() -> None:
    html = """
    <html><body>
      <nav><p>Menu item that should be completely ignored even if somewhat long.</p></nav>
      <script>var secret = "ignore me please even when longer than forty chars";</script>
      <article>
        <p>First paragraph of the main financial report detailing interest rate guidance.</p>
        <p>Second paragraph describing credit spreads, capital allocation, and regulatory shifts
           across Brazilian and international banking markets in detail for executives.</p>
        <p>Third paragraph adding forward catalysts for the next monetary policy committee date.</p>
      </article>
      <footer><p>Copyright footer disclaimer text that should never appear in output.</p></footer>
    </body></html>
    """
    extracted = extract_article_text(html, max_chars=2000)
    assert "Menu item" not in extracted
    assert "secret" not in extracted
    assert "Copyright footer" not in extracted
    assert "forward catalysts" in extracted


def test_article_enricher_skips_existing_full_text_and_handles_paywall() -> None:
    called_urls: list[str] = []
    long_html = (
        "<html><body><article>"
        + "<p>"
        + ("Detailed market analysis with verified figures. " * 10)
        + "</p></article></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        if "open" in str(request.url):
            return httpx.Response(200, text=long_html, headers={"content-type": "text/html"})
        return httpx.Response(403, text="Subscribe")

    articles = [
        RawArticle(
            source_id="rss-full",
            source_name="Full RSS",
            pillar=Pillar.MACRO_MARKETS,
            region="BR",
            source_type="financial",
            title="Already Full",
            url="https://example.com/already",
            content="Pre-populated from RSS content:encoded.",
            content_source="full_text",
        ),
        RawArticle(
            source_id="a",
            source_name="A",
            pillar=Pillar.MACRO_MARKETS,
            region="BR",
            source_type="wire",
            title="Open Story",
            url="https://example.com/open",
        ),
        RawArticle(
            source_id="b",
            source_name="B",
            pillar=Pillar.MACRO_MARKETS,
            region="GLOBAL",
            source_type="financial",
            title="Paywall Story",
            url="https://example.com/paywall",
        ),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        enricher = ArticleEnricher(client=client)
        result = enricher.enrich(articles)

    assert "https://example.com/already" not in called_urls
    assert result[0].content_source == "full_text"
    assert result[1].content_source == "full_text"
    assert result[2].content_source == "rss"


def test_market_data_collector_weekly_deltas_across_providers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "sgs.1" in url:
            return httpx.Response(
                200,
                json=[
                    {"data": "18/12/2026", "valor": "5.5000"},
                    {"data": "21/12/2026", "valor": "5.6000"},
                    {"data": "22/12/2026", "valor": "5.6500"},
                    {"data": "23/12/2026", "valor": "5.6600"},
                    {"data": "24/12/2026", "valor": "5.6779"},
                ],
            )
        if "id=SP500" in url:
            return httpx.Response(
                200,
                text=(
                    "observation_date,SP500\n"
                    "2026-12-18,7000.0\n"
                    "2026-12-22,7300.0\n"
                    "2026-12-23,7350.0\n"
                ),
            )
        if "range=1mo" in url:
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "timestamp": [1797552000, 1797897600, 1797984000],
                                "indicators": {"quote": [{"close": [100.0, 108.0, 110.0]}]},
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404)

    configs = [
        IndicatorConfig(
            id="usd-brl-ptax",
            name="USD/BRL",
            provider="bcb_sgs",
            series_id=1,
            unit="BRL",
            delta_mode="abs",
        ),
        IndicatorConfig(
            id="sp500",
            name="S&P 500",
            provider="fred",
            series_id="SP500",
            unit="pts",
            delta_mode="pct",
        ),
        IndicatorConfig(
            id="ibovespa",
            name="Ibovespa",
            provider="yahoo",
            series_id="^BVSP",
            unit="pts",
            delta_mode="pct",
        ),
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        weekly = MarketDataCollector(client=client).collect(
            configs,
            reference_date=date(2026, 12, 27),
            weekly=True,
        )
    by_id = {ind.id: ind for ind in weekly}
    assert by_id["usd-brl-ptax"].delta == "+0.1779"
    assert by_id["sp500"].delta == "+5.00%"
    assert by_id["ibovespa"].delta == "+10.00%"
