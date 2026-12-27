"""Collector for primary macro & market indicators (BCB SGS, FRED, Yahoo Finance)."""

from __future__ import annotations

import csv
import io
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from executive_briefing.models import IndicatorConfig, MarketIndicator

logger = logging.getLogger(__name__)

BCB_SGS_URL_TEMPLATE = (
    "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{series_id}/dados"
    "?formato=json&dataInicial={start_date}&dataFinal={end_date}"
)
FRED_CSV_URL_TEMPLATE = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
YAHOO_CHART_URL_TEMPLATE = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d"
)
_DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; ExecutiveBriefing/0.4)"


def _parse_bcb_float(raw_value: Any) -> float:
    """Parse a numeric string returned by the BCB SGS API."""
    text = str(raw_value).strip().replace(",", ".")
    return float(text)


def _parse_bcb_date(raw_date: Any) -> datetime:
    """Parse a DD/MM/YYYY date string from the BCB SGS API for chronological sorting."""
    return datetime.strptime(str(raw_date).strip(), "%d/%m/%Y")


def _format_iso_to_br_date(iso_date: str) -> str:
    """Convert YYYY-MM-DD to DD/MM/YYYY when possible."""
    try:
        parsed = datetime.strptime(iso_date.strip(), "%Y-%m-%d")
        return parsed.strftime("%d/%m/%Y")
    except ValueError:
        return iso_date.strip()


def _format_delta(
    current: float,
    previous: float,
    unit: str,
    delta_mode: str = "abs",
) -> str:
    """Format the change between latest and previous observation."""
    diff = current - previous
    if abs(diff) < 1e-9:
        return "estável"
    if delta_mode == "pct" and abs(previous) > 1e-9:
        pct = (diff / previous) * 100.0
        sign = "+" if pct > 0 else ""
        return f"{sign}{pct:.2f}%"
    sign = "+" if diff > 0 else ""
    if "%" in unit:
        return f"{sign}{diff:.2f} p.p."
    if unit.strip().upper() == "BRL":
        return f"{sign}{diff:.4f}"
    return f"{sign}{diff:.2f}"


def _pick_comparison_value(
    dated_rows: list[tuple[date, float]],
    *,
    weekly: bool,
) -> float | None:
    """Select the prior value for daily (previous observation) or weekly (~5 days ago) deltas."""
    if len(dated_rows) < 2:
        return None
    if not weekly:
        return dated_rows[-2][1]
    target_date = dated_rows[-1][0] - timedelta(days=5)
    prior_candidates = [val for obs_date, val in dated_rows[:-1] if obs_date <= target_date]
    if prior_candidates:
        return prior_candidates[-1]
    return dated_rows[0][1]


class MarketDataCollector:
    """Fetches quantitative macro and market indicators directly from official APIs."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout_seconds: float = 12.0,
        timezone_name: str = "America/Sao_Paulo",
        max_workers: int = 6,
    ) -> None:
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._timezone_name = timezone_name
        self._max_workers = max_workers

    def _resolve_tz(self) -> ZoneInfo | type[UTC] | Any:
        try:
            return ZoneInfo(self._timezone_name)
        except ZoneInfoNotFoundError:
            return UTC

    def collect(
        self,
        configs: list[IndicatorConfig],
        *,
        reference_date: date | None = None,
        weekly: bool = False,
    ) -> list[MarketIndicator]:
        """Collect all enabled indicators, isolating per-series errors."""
        enabled = [config for config in configs if config.enabled]
        if not enabled:
            return []

        tz = self._resolve_tz()
        today = reference_date or datetime.now(tz=tz).date()

        if self._client is not None:
            indicators: list[MarketIndicator] = []
            for config in enabled:
                indicator = self._fetch_indicator(
                    self._client,
                    config,
                    today=today,
                    tz=tz,
                    weekly=weekly,
                )
                if indicator is not None:
                    indicators.append(indicator)
            return indicators

        with httpx.Client(
            timeout=self._timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": _DEFAULT_USER_AGENT,
                "Accept": "*/*",
                "Cache-Control": "no-cache",
            },
        ) as client:
            worker_count = max(1, min(self._max_workers, len(enabled)))
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                results = list(
                    executor.map(
                        lambda cfg: self._fetch_indicator(
                            client,
                            cfg,
                            today=today,
                            tz=tz,
                            weekly=weekly,
                        ),
                        enabled,
                    )
                )
        return [item for item in results if item is not None]

    def _fetch_indicator(
        self,
        client: httpx.Client,
        config: IndicatorConfig,
        *,
        today: date,
        tz: Any,
        weekly: bool = False,
    ) -> MarketIndicator | None:
        if config.provider == "fred":
            return self._fetch_fred_series(client, config, weekly=weekly)
        if config.provider == "yahoo":
            return self._fetch_yahoo_series(client, config, tz=tz, weekly=weekly)
        return self._fetch_bcb_series(client, config, today=today, weekly=weekly)

    def _fetch_bcb_series(
        self,
        client: httpx.Client,
        config: IndicatorConfig,
        *,
        today: date,
        weekly: bool = False,
    ) -> MarketIndicator | None:
        """Fetch recent observations for a single BCB SGS series bounded by today."""
        start_date = (today - timedelta(days=180)).strftime("%d/%m/%Y")
        end_date = today.strftime("%d/%m/%Y")
        base_url = BCB_SGS_URL_TEMPLATE.format(
            series_id=config.series_id,
            start_date=start_date,
            end_date=end_date,
        )
        payload: Any = None
        last_error: str | None = None

        for attempt in range(2):
            cache_buster = int(time.time()) + attempt
            url = f"{base_url}&_={cache_buster}"
            try:
                response = client.get(url)
                if response.status_code == 304 or response.status_code >= 500:
                    last_error = f"HTTP {response.status_code} for {base_url}"
                    if attempt == 0:
                        if self._client is None:
                            time.sleep(0.4)
                        continue
                    logger.warning(
                        "Failed to fetch BCB SGS series %s ('%s'): %s",
                        config.series_id,
                        config.id,
                        last_error,
                    )
                    return None
                response.raise_for_status()
                payload = response.json()
                break
            except (httpx.HTTPError, ValueError) as exc:
                last_error = str(exc)
                if attempt == 0:
                    if self._client is None:
                        time.sleep(0.4)
                    continue
                logger.warning(
                    "Failed to fetch BCB SGS series %s ('%s'): %s",
                    config.series_id,
                    config.id,
                    exc,
                )
                return None

        if payload is None:
            logger.warning(
                "Failed to fetch BCB SGS series %s ('%s'): %s",
                config.series_id,
                config.id,
                last_error or "no payload",
            )
            return None

        if not isinstance(payload, list) or not payload:
            logger.warning(
                "Empty BCB SGS payload for series %s ('%s')",
                config.series_id,
                config.id,
            )
            return None

        parsed_rows: list[tuple[datetime, str, float]] = []
        for item in payload:
            try:
                obs_date_str = str(item["data"]).strip()
                obs_date = _parse_bcb_date(obs_date_str)
                obs_value = _parse_bcb_float(item["valor"])
                parsed_rows.append((obs_date, obs_date_str, obs_value))
            except (KeyError, TypeError, ValueError):
                continue

        if not parsed_rows:
            logger.warning("No valid BCB SGS observations for '%s'", config.id)
            return None

        parsed_rows.sort(key=lambda row: row[0])
        eligible = [row for row in parsed_rows if row[0].date() <= today]
        rows = eligible if eligible else parsed_rows
        _, reference_date, latest_value = rows[-1]
        previous_value = _pick_comparison_value(
            [(obs_dt.date(), val) for obs_dt, _ds, val in rows],
            weekly=weekly,
        )
        delta: str | None = (
            _format_delta(latest_value, previous_value, config.unit, config.delta_mode)
            if previous_value is not None
            else None
        )

        return MarketIndicator(
            id=config.id,
            name=config.name,
            value=latest_value,
            unit=config.unit,
            reference_date=reference_date,
            delta=delta,
            display_tier=config.display_tier,
            delta_polarity=config.delta_polarity,
            source_name=config.source_name,
        )

    def _fetch_fred_series(
        self,
        client: httpx.Client,
        config: IndicatorConfig,
        *,
        weekly: bool = False,
    ) -> MarketIndicator | None:
        """Fetch the latest two valid observations from a FRED CSV graph endpoint."""
        url = FRED_CSV_URL_TEMPLATE.format(series_id=config.series_id)
        try:
            response = client.get(url)
            response.raise_for_status()
            csv_text = response.text
        except httpx.HTTPError as exc:
            logger.warning(
                "Failed to fetch FRED series %s ('%s'): %s",
                config.series_id,
                config.id,
                exc,
            )
            return None

        reader = csv.reader(io.StringIO(csv_text))
        next(reader, None)  # skip header row
        valid_rows: list[tuple[str, float]] = []
        for row in reader:
            if len(row) < 2:
                continue
            raw_date, raw_value = row[0].strip(), row[1].strip()
            if not raw_date or not raw_value or raw_value == ".":
                continue
            try:
                valid_rows.append((raw_date, float(raw_value)))
            except ValueError:
                continue

        if not valid_rows:
            logger.warning(
                "No valid FRED observations for series %s ('%s')",
                config.series_id,
                config.id,
            )
            return None

        latest_iso_date, latest_value = valid_rows[-1]
        dated_fred: list[tuple[date, float]] = []
        for raw_d, val in valid_rows:
            try:
                dated_fred.append((date.fromisoformat(raw_d), val))
            except ValueError:
                continue
        previous_value = _pick_comparison_value(dated_fred, weekly=weekly)
        delta: str | None = (
            _format_delta(latest_value, previous_value, config.unit, config.delta_mode)
            if previous_value is not None
            else None
        )

        return MarketIndicator(
            id=config.id,
            name=config.name,
            value=latest_value,
            unit=config.unit,
            reference_date=_format_iso_to_br_date(latest_iso_date),
            delta=delta,
            display_tier=config.display_tier,
            delta_polarity=config.delta_polarity,
            source_name=config.source_name,
        )

    def _fetch_yahoo_series(
        self,
        client: httpx.Client,
        config: IndicatorConfig,
        *,
        tz: Any = UTC,
        weekly: bool = False,
    ) -> MarketIndicator | None:
        """Fetch recent daily closes from Yahoo Finance chart JSON endpoint."""
        encoded = quote(str(config.series_id), safe="")
        url = YAHOO_CHART_URL_TEMPLATE.format(symbol=encoded)
        try:
            response = client.get(url)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Failed to fetch Yahoo series %s ('%s'): %s",
                config.series_id,
                config.id,
                exc,
            )
            return None

        try:
            result = payload["chart"]["result"][0]
            timestamps = result["timestamp"]
            closes = result["indicators"]["quote"][0]["close"]
        except (KeyError, IndexError, TypeError) as exc:
            logger.warning("Unexpected Yahoo chart payload for '%s': %s", config.id, exc)
            return None

        valid_pairs: list[tuple[int, float]] = [
            (int(ts), float(close))
            for ts, close in zip(timestamps, closes, strict=False)
            if close is not None
        ]
        if not valid_pairs:
            logger.warning("No valid Yahoo closes for '%s'", config.id)
            return None

        latest_ts, latest_value = valid_pairs[-1]
        reference_date = datetime.fromtimestamp(latest_ts, tz=tz).strftime("%d/%m/%Y")
        dated_yahoo = [
            (datetime.fromtimestamp(ts, tz=tz).date(), val) for ts, val in valid_pairs
        ]
        previous_value = _pick_comparison_value(dated_yahoo, weekly=weekly)
        delta: str | None = (
            _format_delta(latest_value, previous_value, config.unit, config.delta_mode)
            if previous_value is not None
            else None
        )

        return MarketIndicator(
            id=config.id,
            name=config.name,
            value=latest_value,
            unit=config.unit,
            reference_date=reference_date,
            delta=delta,
            display_tier=config.display_tier,
            delta_polarity=config.delta_polarity,
            source_name=config.source_name,
        )
