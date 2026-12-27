# Δ DELTA — Executive Intelligence Briefing (V3.5 + Weekly)

[![CI](https://github.com/BrunoMorimoto/delta-briefing/actions/workflows/ci.yml/badge.svg)](https://github.com/BrunoMorimoto/delta-briefing/actions/workflows/ci.yml)

> *"O que mudou de verdade no Brasil, nos mercados e em IA."*

Sistema automatizado de inteligência editorial (Brasil & Global) em duas cadências complementares — **Edição Diária (seg–sáb, 06h BRT)** e **Edição Semanal (domingo, 08h BRT)** — com arquitetura **V3.5** de **6 estágios** (**Map-Reduce + Orchestrator-Workers + Editor de Clareza + Auto-correção Cirúrgica + Auditoria Determinística**), mesa de indicadores ao vivo, memória de continuidade de 7 dias e entrega responsiva em e-mail (Desktop & Mobile + Dark Mode) e arquivo Markdown/JSON.

> **Exemplo de edição diária real:** [archive/2026-12-24.md](archive/2026-12-24.md) · **Telemetria de fontes:** [archive/source_metrics.json](archive/source_metrics.json)

## Preview da Edição Diária

![Preview da edição diária do Δ DELTA](docs/assets/daily-briefing-preview.png)

## Arquitetura (Diária + Semanal)

```mermaid
flowchart LR
    cronD["Cloudflare Cron Diário (05:55 BRT, seg-sáb)"] --> ghaD["GitHub Actions (daily_briefing.yml)"]
    cronW["Cloudflare Cron Semanal (07:55 BRT, dom)"] --> ghaW["GitHub Actions (weekly_briefing.yml)"]
    ghaD --> collect["1. Coleta (29 RSS + BCB/FRED/Yahoo)"]
    collect --> triage["2. Map-Reduce (PT+EN, Tiers 1-3, 7d)"]
    triage --> enrich["3. Enriquecimento (full_text seletivo)"]
    enrich --> workers["4. Workers Paralelos (temas + radar + failover)"]
    workers --> editor["5. Editor de Clareza (rollback numérico)"]
    editor --> correct["6A. Auto-correção (temporal / lastro / idioma)"]
    correct --> audit["6B. Auditoria Final (URLs, selos, métricas)"]
    audit --> email["Resend / SMTP (HTML Desktop e Mobile)"]
    audit --> arch["Archive diário (archive/YYYY-MM-DD)"]
    arch --> ghaW
    ghaW --> wsrc["8 fontes analíticas semanais + balanço 5 pregões"]
    wsrc --> wsynth["Síntese Semanal + Clareza + Auditoria"]
    wsynth --> email
    wsynth --> warch["Archive semanal (archive/weekly/YYYY-Www)"]
```

### Estágios da Edição Diária (seg–sáb, 06h BRT)
1. **Coleta Paralela + Governança em 3 Tiers + Mesa de Abertura (9 indicadores ao vivo):**
   - **29 fontes diárias** em [config/sources.yaml](config/sources.yaml) (`T1=7, T2=17, T3=5`), com **28/29 abertas em `full_text`** (e `financial-times` restrito a sensor/Radar por paywall):
     - **Tier 1 (`1.0`):** bancos centrais e reguladores/Legislativo (Federal Reserve, BIS, ECB, Bank of England, BCB, CVM Legislação, Câmara dos Deputados Economia).
     - **Tier 2 (`0.78–0.90`):** jornalismo financeiro, corporativo, jurídico-tributário, energia e política (FT, Valor Investe, Pipeline Valor, Finsiders Brasil, JOTA, OilPrice, CNBC Finance/World, InfoMoney, Brazil Journal, NeoFeed, Exame Invest, BBC Business/World, Poder360, Agência Brasil).
     - **Tier 3 (`0.72–0.80`):** tecnologia e fronteira (MIT Technology Review, Wired AI, Ars Technica, TechCrunch, Hacker News Best).
   - Fontes de uso misto (`poder360`, `ars-technica`, `hn-best`, `agencia-brasil-*`) marcadas com `noise_prone: true` para filtragem rigorosa no Map.
   - **9 indicadores ao vivo** via **BCB SGS** (janela limitada até a data da edição e proteção anti-`304`), **FRED** e **Yahoo Finance**, em **Pulso diário** (6) e **Âncora macro** (3), com `delta_polarity` (`up_good` / `up_stress` / `neutral`).
   - Janela automática de **48h às segundas-feiras** (cobrindo sábado à tarde e domingo, quando sai apenas a Edição Semanal).
2. **Triagem Semântica Map-Reduce ([config/reader_profile.yaml](config/reader_profile.yaml)):**
   - **Map (paralelo por pilar):** `gemini-3.5-flash-lite` agrupa fatos em PT+EN por evento concreto e elimina ruído por pilar (`max_candidates=220`).
   - **Reduce (Mesa Editorial Global):** `gemini-3.5-flash` calibra relevância com *few-shot*, respeita pesos por Tier e `max_topics_per_pillar`, proíbe fusão indevida de matérias distintas do mesmo veículo, direciona fontes únicas com paywall/rumor Tier 3 ao **Radar rápido**, marca `Novo` vs. `Evolução` com base nos últimos 7 dias e bloqueia sobreposição entre `Em foco` e `Radar rápido`.
3. **Enriquecimento Seletivo Paralelo:** `ArticleEnricher` extrai o corpo limpo apenas dos artigos selecionados ainda sem `<content:encoded>`.
4. **Redação Paralela (*Orchestrator-Workers*) + Failover:** um worker dedicado por tema + Radar Rápido, com `ModelCircuitBreaker` e fallback automático (`gemini-3.5-flash` → `gemini-3.5-flash-lite`).
5. **Editor de Clareza:** explica jargões técnicos na primeira menção (preservando siglas triviais) com **rollback numérico automático** por tópico ou nota de radar.
6. **Auto-correção Cirúrgica + Auditoria Determinística:**
   - **6A ([prompts/topic_corrector.md](prompts/topic_corrector.md)):** passada focalizada quando há contradição temporal, números sem lastro ou vazamento de inglês, com revalidação determinística.
   - **6B:** validação de URLs contra allowlist, selo **`Fonte oficial`** (Tier 1 institucional) vs. **`Fonte única`** (`< 2` fontes), remoção em temas corroborados, clichês, tempo de leitura e telemetria alinhada em `archive/source_metrics.json`.

### Edição Semanal (Fase 2 — dom, 08h BRT)
Consolida **6 edições diárias arquivadas (`archive/*.json`)** + **8 fontes analíticas abertas em `full_text`** (`T1=4, T2=1, T3=3`: *BIS FSI*, *BIS Central Bank Speeches*, *BIS Working Papers*, *NY Fed Liberty Street Economics*, *Foreign Policy*, *Stratechery*, *One Useful Thing*, *Interconnects*) + **balanço semanal dos 9 indicadores (~5 pregões)** para entregar:
- **3 a 4 Grandes Teses da Semana** (conexões estruturais 30–90 dias).
- **Leituras e Sinais da Semana** (estudos, discursos de bancos centrais e ensaios de ciclo lento).
- **Agenda da Próxima Semana** (estritamente ancorada nos gatilhos `what_to_watch` e datas citadas nas fontes).
- Arquivamento isolado em `archive/weekly/YYYY-Www.{md,json}`.

## Estrutura do projeto

```text
.
├── config/                    # Fontes RSS (29 diárias + 8 semanais), indicadores e perfil editorial
├── prompts/                   # Prompts de Map-Reduce, redatores, radar, clareza, corrector e semanal
├── src/executive_briefing/
│   ├── collectors/            # RSS paralelo, extração full_text e BCB SGS / FRED / Yahoo (diário + semanal)
│   ├── processing/            # Deduplicação, normalização de URL e triagem Map-Reduce
│   ├── synthesis/             # Provedores LLM (circuit breaker), workers, semanal, refiner e auditor
│   ├── rendering/             # Templates Jinja2 (HTML Desktop/Mobile, Markdown e texto puro)
│   └── delivery/              # Envio Resend/SMTP, arquivamento diário/semanal e telemetria
├── infra/scheduler-worker/    # IaC do Cloudflare Worker (roteia seg–sáb diária e dom semanal)
├── archive/                   # Edições diárias (.md/.json), weekly/ e source_metrics.json
└── tests/                     # Testes automatizados (pytest)
```

## Configuração

Requer Python 3.12+ e [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync

# macOS / Linux
cp .env.example .env

# Windows (PowerShell)
Copy-Item .env.example .env
```

Preencha apenas a chave do provedor escolhido no `.env` (`GEMINI_API_KEY`, `OPENAI_API_KEY` ou `ANTHROPIC_API_KEY`). Nunca versione o `.env`.

## Uso

```bash
# Validar fontes, perfil editorial, indicadores e prompts
uv run executive-briefing validate-config

# Diagnóstico ao vivo de todas as 37 fontes RSS (29 diárias + 8 semanais) e 9 indicadores
uv run executive-briefing check-sources --cadence all --lookback-hours 168

# Demonstração ponta a ponta offline (diária e semanal)
uv run executive-briefing run --offline-demo
uv run executive-briefing weekly --offline-demo

# Coleta real + preview HTML sem disparar e-mail
uv run executive-briefing run --dry-run
uv run executive-briefing weekly --dry-run
```

Os previews HTML são salvos em `archive/latest_preview.html` e `archive/latest_weekly_preview.html` (ignorados pelo Git), validados em **Gmail Desktop e Mobile** (container fluido + blocos `<style>` isolados para `@media` mobile e Dark Mode, ~50–60 KB frente ao limite de 102 KB do Gmail).

## Automação (Cloudflare Workers Cron + GitHub Actions)

Um único **Cloudflare Worker** ([infra/scheduler-worker/README.md](infra/scheduler-worker/README.md)) dispara pontualmente ambos os workflows via `workflow_dispatch`:
- **`55 8 * * MON-SAT`** (`05:55 BRT`, seg–sáb) → [.github/workflows/daily_briefing.yml](.github/workflows/daily_briefing.yml)
- **`55 10 * * SUN`** (`07:55 BRT`, domingo → ~08:00 BRT) → [.github/workflows/weekly_briefing.yml](.github/workflows/weekly_briefing.yml)

**Secrets necessários:**
- **GitHub Actions:** `GEMINI_API_KEY`, `EMAIL_FROM`, `EMAIL_TO`, `RESEND_API_KEY` (ou credenciais SMTP).
- **Cloudflare Worker:** `GITHUB_DISPATCH_TOKEN` (Fine-grained PAT com permissão apenas de `Actions: Read and write`).

## Testes e qualidade

```bash
uv run ruff check .
uv run pytest -v
```

O workflow [.github/workflows/ci.yml](.github/workflows/ci.yml) executa `ruff`, `pytest` e `validate-config` em cada push e pull request para `main` (ignorando commits automáticos em `archive/**`).

## Roadmap

- **Fase 1 — Edição Diária `Δ DELTA`:** concluída em produção.
- **Fase 2 — Edição Semanal `Δ DELTA`:** concluída (`executive-briefing weekly`, fontes analíticas abertas, balanço semanal de indicadores, agenda grounded e workflow dominical).

## Licença

Distribuído sob a licença [MIT](LICENSE).
