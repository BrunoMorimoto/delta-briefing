"""Concrete HTTP-based LLM providers (Gemini, OpenAI, Anthropic) plus offline mock."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

import httpx

from executive_briefing.config import Settings
from executive_briefing.synthesis.base import LLMProvider, SynthesisError, parse_json_response

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRY_BACKOFF_SECONDS = (2.0, 5.0, 10.0)
_PRIMARY_WITH_FALLBACK_BACKOFF = (2.0, 5.0)
_TRANSIENT_ERROR_MARKERS = ("503", "429", "500", "502", "504", "timed out", "Timeout", "Connect")


class ModelCircuitBreaker:
    """Thread-safe session circuit breaker to skip throttled models temporarily."""

    def __init__(self, cooldown_seconds: float = 300.0) -> None:
        self._cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._open_until: dict[str, float] = {}

    def is_open(self, model: str) -> bool:
        """Return True while `model` is cooling down after persistent transient errors."""
        with self._lock:
            return time.monotonic() < self._open_until.get(model, 0.0)

    def trip(self, model: str) -> None:
        """Open the breaker for `model` for the configured cooldown period."""
        with self._lock:
            self._open_until[model] = time.monotonic() + self._cooldown_seconds


def _is_transient_synthesis_error(exc: SynthesisError) -> bool:
    message = str(exc)
    return any(marker in message for marker in _TRANSIENT_ERROR_MARKERS)


def _extract_gemini_text(data: dict[str, Any]) -> str:
    """Extract concatenated non-thought text parts from a Gemini generateContent response."""
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SynthesisError(f"Unexpected Gemini response structure: {exc}") from exc

    if not isinstance(parts, list) or not parts:
        raise SynthesisError("Gemini returned empty response parts.")

    text_parts = [
        str(part["text"])
        for part in parts
        if isinstance(part, dict) and not part.get("thought", False) and "text" in part
    ]
    if text_parts:
        return "".join(text_parts)

    last_part = parts[-1]
    if isinstance(last_part, dict) and "text" in last_part:
        return str(last_part["text"])
    raise SynthesisError("Gemini response did not contain any text part.")


class GeminiProvider:
    """Google Gemini generateContent provider using header-based authentication."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        fallback_model: str | None = None,
        circuit_breaker: ModelCircuitBreaker | None = None,
        client: httpx.Client | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        if not api_key:
            raise SynthesisError("GEMINI_API_KEY is required when LLM_PROVIDER=gemini.")
        self._api_key = api_key
        self._model = model
        cleaned_fallback = (fallback_model or "").strip()
        self._fallback_model = (
            cleaned_fallback if cleaned_fallback and cleaned_fallback != model else None
        )
        self._circuit_breaker = circuit_breaker
        self._client = client
        self._timeout_seconds = timeout_seconds

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 32768,
                "responseMimeType": "application/json",
            },
        }
        if (
            self._fallback_model
            and self._circuit_breaker is not None
            and self._circuit_breaker.is_open(self._model)
        ):
            logger.info(
                "Circuit breaker open for Gemini model '%s'; routing directly to '%s'",
                self._model,
                self._fallback_model,
            )
            return self._call_model(
                self._fallback_model,
                headers,
                payload,
                backoff_schedule=_RETRY_BACKOFF_SECONDS,
            )

        primary_backoff = (
            _PRIMARY_WITH_FALLBACK_BACKOFF if self._fallback_model else _RETRY_BACKOFF_SECONDS
        )
        try:
            return self._call_model(
                self._model,
                headers,
                payload,
                backoff_schedule=primary_backoff,
            )
        except SynthesisError as exc:
            if self._fallback_model and _is_transient_synthesis_error(exc):
                if self._circuit_breaker is not None:
                    self._circuit_breaker.trip(self._model)
                logger.warning(
                    "Primary Gemini model '%s' failed (%s); falling back to '%s'",
                    self._model,
                    type(exc).__name__,
                    self._fallback_model,
                )
                return self._call_model(
                    self._fallback_model,
                    headers,
                    payload,
                    backoff_schedule=_RETRY_BACKOFF_SECONDS,
                )
            raise

    def _call_model(
        self,
        model_name: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        backoff_schedule: tuple[float, ...] = _RETRY_BACKOFF_SECONDS,
    ) -> dict[str, Any]:
        url = f"{self.BASE_URL}/{model_name}:generateContent"
        data = _post_json(
            self._client,
            url,
            headers,
            payload,
            self._timeout_seconds,
            "Gemini",
            backoff_schedule=backoff_schedule,
        )
        text = _extract_gemini_text(data)
        try:
            return parse_json_response(text)
        except SynthesisError as exc:
            finish_reason = None
            candidates = data.get("candidates")
            if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
                finish_reason = candidates[0].get("finishReason")
            if finish_reason:
                raise SynthesisError(f"{exc} (finishReason={finish_reason})") from exc
            raise


class OpenAIProvider:
    """OpenAI Chat Completions provider with JSON response format."""

    URL = "https://api.openai.com/v1/chat/completions"

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini",
        client: httpx.Client | None = None,
        timeout_seconds: float = 90.0,
    ) -> None:
        if not api_key:
            raise SynthesisError("OPENAI_API_KEY is required when LLM_PROVIDER=openai.")
        self._api_key = api_key
        self._model = model
        self._client = client
        self._timeout_seconds = timeout_seconds

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = _post_json(self._client, self.URL, headers, payload, self._timeout_seconds, "OpenAI")
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise SynthesisError(f"Unexpected OpenAI response structure: {exc}") from exc
        return parse_json_response(str(text))


class AnthropicProvider:
    """Anthropic Messages API provider."""

    URL = "https://api.anthropic.com/v1/messages"

    def __init__(
        self,
        api_key: str,
        model: str = "claude-3-5-sonnet-latest",
        client: httpx.Client | None = None,
        timeout_seconds: float = 90.0,
    ) -> None:
        if not api_key:
            raise SynthesisError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic.")
        self._api_key = api_key
        self._model = model
        self._client = client
        self._timeout_seconds = timeout_seconds

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._model,
            "max_tokens": 8192,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        data = _post_json(
            self._client,
            self.URL,
            headers,
            payload,
            self._timeout_seconds,
            "Anthropic",
        )
        try:
            text = data["content"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise SynthesisError(f"Unexpected Anthropic response structure: {exc}") from exc
        return parse_json_response(str(text))


class MockLLMProvider:
    """Deterministic offline provider supporting all V3.5 pipeline stages."""

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        del system_prompt
        payload = json.loads(user_prompt)
        if "triage_map_candidates" in payload:
            return self._mock_triage_list(
                payload["triage_map_candidates"],
                max_topics=int(payload.get("max_pillar_events", 6)),
                max_radar=0,
            )
        if "triage_reduce_candidates" in payload:
            return self._mock_reduce(payload)
        if "triage_candidates" in payload:
            return self._mock_triage_list(
                payload["triage_candidates"],
                max_topics=int(payload.get("max_topics", 6)),
                max_radar=int(payload.get("max_radar_notes", 5)),
            )
        if "single_topic_event" in payload:
            return self._mock_single_topic(payload["single_topic_event"])
        if "radar_events" in payload:
            return self._mock_radar(payload["radar_events"])
        if "clarity_draft" in payload:
            return self._mock_clarity_edit(payload["clarity_draft"])
        if "daily_editions" in payload or "weekly_articles" in payload:
            return self._mock_weekly_synthesis(payload)
        return self._mock_synthesis(payload)

    def _mock_triage_list(
        self,
        candidates: list[dict[str, Any]],
        *,
        max_topics: int,
        max_radar: int,
    ) -> dict[str, Any]:
        from executive_briefing.processing.clustering import tokenize

        groups: list[tuple[set[str], list[dict[str, Any]]]] = []
        for item in candidates:
            tokens = tokenize(item.get("title", ""))
            matched_idx: int | None = None
            best_score = 0.0
            for idx, (group_tokens, _items) in enumerate(groups):
                union_size = len(tokens | group_tokens)
                score = len(tokens & group_tokens) / union_size if union_size else 0.0
                if score >= 0.35 and score > best_score:
                    best_score = score
                    matched_idx = idx
            if matched_idx is not None:
                groups[matched_idx][0].update(tokens)
                groups[matched_idx][1].append(item)
            else:
                groups.append((set(tokens), [item]))

        groups.sort(
            key=lambda g: (len({x["source_name"] for x in g[1]}), len(g[1])),
            reverse=True,
        )

        events: list[dict[str, Any]] = []
        for idx, (_tokens, items) in enumerate(groups, start=1):
            lead = items[0]
            source_names = {x["source_name"] for x in items}
            regions = {x.get("region", "GLOBAL") for x in items}
            region = "BR_GLOBAL" if len(regions) > 1 else next(iter(regions))
            is_multi = len(source_names) >= 2
            score = (
                {"impact": 8.5, "persistence": 8.0, "novelty": 8.0, "breadth": 8.2}
                if is_multi
                else {"impact": 7.2, "persistence": 7.0, "novelty": 7.0, "breadth": 6.8}
            )
            if idx <= max_topics:
                tier = "topic"
            elif idx <= max_topics + max_radar:
                tier = "radar"
            else:
                tier = "discard"

            events.append(
                {
                    "event_id": f"evt-{idx:02d}",
                    "pillar": lead["pillar"],
                    "region": region,
                    "canonical_title": lead["title"],
                    "article_ids": [x["id"] for x in items],
                    "selection_tier": tier,
                    "score": score,
                    "rationale": f"Coberto por {len(source_names)} fonte(s) (triagem offline).",
                    "status": "new",
                }
            )

        return {
            "events": events,
            "discarded_count": max(0, len(groups) - (max_topics + max_radar)),
        }

    def _mock_reduce(self, payload: dict[str, Any]) -> dict[str, Any]:
        mapped: list[dict[str, Any]] = payload.get("triage_reduce_candidates", [])
        max_topics = int(payload.get("max_topics", 6))
        max_radar = int(payload.get("max_radar_notes", 5))
        ordered = sorted(
            mapped,
            key=lambda e: (len(e.get("article_ids", [])), float(e.get("score_overall", 0.0))),
            reverse=True,
        )
        events: list[dict[str, Any]] = []
        for idx, item in enumerate(ordered, start=1):
            if idx <= max_topics:
                tier = "topic"
            elif idx <= max_topics + max_radar:
                tier = "radar"
            else:
                tier = "discard"
            events.append(
                {
                    "event_id": f"red-{idx:02d}",
                    "pillar": item["pillar"],
                    "region": item.get("region", "GLOBAL"),
                    "canonical_title": item["canonical_title"],
                    "article_ids": item["article_ids"],
                    "selection_tier": tier,
                    "score": item.get(
                        "score",
                        {"impact": 7.5, "persistence": 7.2, "novelty": 7.0, "breadth": 7.0},
                    ),
                    "rationale": item.get("rationale", "Selecionado na consolidação offline."),
                    "status": item.get("status", "new"),
                }
            )
        return {"events": events, "discarded_count": int(payload.get("prior_discarded_count", 0))}

    def _mock_single_topic(self, entry: dict[str, Any]) -> dict[str, Any]:
        articles = entry.get("articles", [])
        lead = articles[0] if articles else {"source_name": "Fonte", "title": "Tema", "url": ""}
        source_count = int(entry.get("source_count", len(articles)))
        title = entry.get("canonical_title") or lead["title"]
        return {
            "pillar": entry["pillar"],
            "region": entry.get("region", lead.get("region", "GLOBAL")),
            "status": entry.get("status", "new"),
            "relevance_score": entry.get("relevance_score"),
            "title": title,
            "bluf": (lead.get("summary") or lead["title"])[:220],
            "facts": [
                f"{item['source_name']}: {(item.get('summary') or item['title'])[:240]}"
                for item in articles[:3]
            ]
            or [title],
            "why_it_matters": (
                "Sinal selecionado pela relevância no perfil editorial, com potencial de "
                "alterar decisões de capital, regulação ou estratégia no setor analisado."
            ),
            "perspectives": [
                {
                    "viewpoint": "Curto prazo",
                    "argument": f"Efeito imediato reportado por {source_count} fonte(s).",
                },
                {
                    "viewpoint": "Longo prazo",
                    "argument": "Depende de confirmação regulatória e reação de mercado.",
                },
            ],
            "executive_implications": [
                "Pode alterar condições de financiamento e alocação no setor afetado."
            ],
            "what_to_watch": "Acompanhar próximas comunicações oficiais e dados subsequentes.",
            "sources": [
                {
                    "source_name": item["source_name"],
                    "title": item["title"],
                    "url": item["url"],
                }
                for item in articles[:4]
            ],
            "confidence_note": (
                "Baseado em fonte única; aguardar confirmação independente."
                if source_count < 2
                else None
            ),
            "full_text_enriched": any(
                item.get("content_source") == "full_text" for item in articles
            ),
        }

    def _mock_radar(self, radar_entries: list[dict[str, Any]]) -> dict[str, Any]:
        notes: list[dict[str, Any]] = []
        for entry in radar_entries:
            articles = entry.get("articles", [])
            if not articles:
                continue
            lead = articles[0]
            notes.append(
                {
                    "pillar": entry["pillar"],
                    "title": entry.get("canonical_title") or lead["title"],
                    "summary": (lead.get("summary") or lead["title"])[:200],
                    "source_name": lead["source_name"],
                    "url": lead["url"],
                }
            )
        return {"radar": notes}

    def _mock_clarity_edit(self, draft: dict[str, Any]) -> dict[str, Any]:
        topics = draft.get("topics", [])
        summary = [topic.get("bluf") or topic.get("title", "") for topic in topics[:4]]
        headline = draft.get("headline", "Panorama executivo do dia")
        if topics:
            headline = f"Destaques do dia: {len(topics)} tema(s) sob foco no Brasil e no mundo"
        return {
            "headline": headline,
            "executive_summary": summary or draft.get("executive_summary", []),
            "topics": [
                {
                    "title": t.get("title", ""),
                    "bluf": t.get("bluf", ""),
                    "facts": t.get("facts", []),
                    "why_it_matters": t.get("why_it_matters", ""),
                    "perspectives": t.get("perspectives", []),
                    "executive_implications": t.get("executive_implications", []),
                    "what_to_watch": t.get("what_to_watch", ""),
                }
                for t in topics
            ],
            "radar": [
                {
                    "title": r.get("title", ""),
                    "summary": r.get("summary", ""),
                }
                for r in draft.get("radar", [])
            ],
        }

    def _mock_weekly_synthesis(self, payload: dict[str, Any]) -> dict[str, Any]:
        daily_editions: list[dict[str, Any]] = payload.get("daily_editions", [])
        weekly_articles: list[dict[str, Any]] = payload.get("weekly_articles", [])
        topics: list[dict[str, Any]] = []

        for edition in daily_editions:
            for item in edition.get("topics", [])[:2]:
                if len(topics) >= 3:
                    break
                topics.append(
                    {
                        "pillar": item.get("pillar", "macro_markets"),
                        "region": item.get("region", "GLOBAL"),
                        "status": "new",
                        "relevance_score": 8.6,
                        "title": item.get("title", "Tese estrutural da semana"),
                        "bluf": item.get("bluf") or item.get("title", ""),
                        "facts": item.get("facts") or ["Fato consolidado da semana."],
                        "why_it_matters": (
                            "Consolida tendências estruturais de crédito, juros e regulação "
                            "com reflexo nos próximos trimestres."
                        ),
                        "perspectives": [
                            {
                                "viewpoint": "Visão construtiva",
                                "argument": "Destaca ganhos de previsibilidade e eficiência.",
                            },
                            {
                                "viewpoint": "Visão cautelosa",
                                "argument": "Aponta riscos de execução e pressão sobre margens.",
                            },
                        ],
                        "executive_implications": [
                            "Pode influenciar alocação de capital e precificação de risco."
                        ],
                        "what_to_watch": (
                            item.get("what_to_watch")
                            or "Próximos comunicados oficiais citados na semana."
                        ),
                        "sources": item.get("sources", []),
                        "confidence_note": None,
                    }
                )

        if not topics and weekly_articles:
            art = weekly_articles[0]
            topics.append(
                {
                    "pillar": "macro_markets",
                    "region": art.get("region", "GLOBAL"),
                    "status": "new",
                    "relevance_score": 8.4,
                    "title": art.get("title", "Análise estrutural da semana"),
                    "bluf": (art.get("summary") or art.get("title", ""))[:180],
                    "facts": [(art.get("summary") or art.get("title", ""))[:220]],
                    "why_it_matters": (
                        "Sinalização relevante para decisões estratégicas de médio prazo."
                    ),
                    "perspectives": [],
                    "executive_implications": [],
                    "what_to_watch": "Publicações institucionais da próxima semana.",
                    "sources": [
                        {
                            "source_name": art.get("source_name", "Fonte"),
                            "title": art.get("title", "Artigo"),
                            "url": art.get("url", ""),
                        }
                    ],
                    "confidence_note": None,
                }
            )

        radar: list[dict[str, Any]] = []
        for art in weekly_articles[:3]:
            radar.append(
                {
                    "pillar": "tech_ai" if art.get("source_type") == "tech" else "macro_markets",
                    "title": art.get("title", "Leitura da semana"),
                    "summary": (art.get("summary") or art.get("title", ""))[:200],
                    "source_name": art.get("source_name", "Fonte"),
                    "url": art.get("url", ""),
                }
            )

        agenda: list[dict[str, Any]] = []
        for topic in topics[:2]:
            if topic.get("what_to_watch"):
                agenda.append(
                    {
                        "window": "Próxima semana",
                        "event": topic["title"][:90],
                        "why_it_matters": topic["what_to_watch"],
                        "pillar": topic["pillar"],
                    }
                )

        return {
            "headline": (
                f"Balanço da semana: {len(topics)} tese(s) estruturais e "
                f"{len(radar)} leitura(s) de ciclo lento"
            ),
            "executive_summary": [t["bluf"] or t["title"] for t in topics[:3]]
            or ["Síntese semanal consolidada."],
            "topics": topics,
            "radar": radar,
            "next_week_agenda": agenda,
        }

    def _mock_synthesis(self, payload: dict[str, Any]) -> dict[str, Any]:
        edition_date = payload["edition_date"]
        max_topics = int(payload.get("max_topics", 6))
        max_radar = int(payload.get("max_radar_notes", 5))
        clusters: list[dict[str, Any]] = payload.get("clusters", [])
        topic_entries = clusters[:max_topics]
        radar_entries = clusters[max_topics : max_topics + max_radar]

        topics = [
            self._mock_single_topic(entry) for entry in topic_entries if entry.get("articles")
        ]
        radar = self._mock_radar(radar_entries)["radar"]
        executive_summary = [topic["title"] for topic in topics]
        headline = (
            f"Panorama executivo de {edition_date}: "
            f"{len(topics)} tema(s) principais e {len(radar)} nota(s) de radar"
        )
        return {
            "edition_type": "daily",
            "edition_date": edition_date,
            "headline": headline,
            "executive_summary": executive_summary or ["Sem eventos relevantes no período."],
            "indicators": payload.get("indicators", []),
            "topics": topics,
            "radar": radar,
            "sources_consulted": int(payload.get("sources_consulted", 0)),
            "articles_analyzed": int(payload.get("articles_analyzed", 0)),
        }


def _execute_with_retry(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    provider_name: str,
    *,
    sleep_enabled: bool,
    backoff_schedule: tuple[float, ...] = _RETRY_BACKOFF_SECONDS,
) -> dict[str, Any]:
    max_attempts = len(backoff_schedule) + 1
    for attempt in range(max_attempts):
        try:
            response = client.post(url, headers=headers, json=payload)
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_attempts - 1:
                delay = backoff_schedule[attempt]
                retry_after_raw = response.headers.get("retry-after", "").strip()
                if retry_after_raw:
                    try:
                        delay = min(10.0, max(0.0, float(retry_after_raw)))
                    except ValueError:
                        pass
                logger.warning(
                    "%s API returned HTTP %d (attempt %d/%d); retrying in %.1fs",
                    provider_name,
                    response.status_code,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                if sleep_enabled:
                    time.sleep(delay)
                continue
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise SynthesisError(f"{provider_name} API returned a non-object JSON payload.")
            return data
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:300].strip()
            raise SynthesisError(f"{provider_name} API request failed: {exc} ({detail})") from exc
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            if attempt < max_attempts - 1:
                delay = backoff_schedule[attempt]
                logger.warning(
                    "%s API network error (%s, attempt %d/%d); retrying in %.1fs",
                    provider_name,
                    type(exc).__name__,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                if sleep_enabled:
                    time.sleep(delay)
                continue
            raise SynthesisError(f"{provider_name} API request failed: {exc}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise SynthesisError(f"{provider_name} API request failed: {exc}") from exc

    raise SynthesisError(f"{provider_name} API request failed after retries.")


def _post_json(
    client: httpx.Client | None,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: float,
    provider_name: str,
    *,
    backoff_schedule: tuple[float, ...] = _RETRY_BACKOFF_SECONDS,
) -> dict[str, Any]:
    """Execute a JSON POST request with exponential backoff retry on transient errors."""
    if client is not None:
        return _execute_with_retry(
            client,
            url,
            headers,
            payload,
            provider_name,
            sleep_enabled=False,
            backoff_schedule=backoff_schedule,
        )
    with httpx.Client(timeout=timeout_seconds) as temp_client:
        return _execute_with_retry(
            temp_client,
            url,
            headers,
            payload,
            provider_name,
            sleep_enabled=True,
            backoff_schedule=backoff_schedule,
        )


def create_llm_provider(
    settings: Settings,
    *,
    model_override: str | None = None,
    circuit_breaker: ModelCircuitBreaker | None = None,
) -> LLMProvider:
    """Instantiate the configured LLM provider with an optional model override."""
    provider = settings.llm_provider
    model = (model_override or settings.llm_model).strip()
    if provider == "mock":
        return MockLLMProvider()
    if provider == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=model,
            fallback_model=settings.effective_fallback_model,
            circuit_breaker=circuit_breaker,
        )
    if provider == "openai":
        return OpenAIProvider(
            api_key=settings.openai_api_key.get_secret_value(),
            model=model,
        )
    if provider == "anthropic":
        return AnthropicProvider(
            api_key=settings.anthropic_api_key.get_secret_value(),
            model=model,
        )
    raise SynthesisError(f"Unsupported LLM provider: {provider}")
