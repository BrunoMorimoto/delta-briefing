# Δ DELTA — Daily Executive Briefing (V3.5)

[![CI](https://github.com/BrunoMorimoto/delta-briefing/actions/workflows/ci.yml/badge.svg)](https://github.com/BrunoMorimoto/delta-briefing/actions/workflows/ci.yml)

> *"O que mudou de verdade no Brasil, nos mercados e em IA."*

Sistema diário de inteligência editorial (Brasil & Global) com arquitetura **V3.5** de **6 estágios** (**Map-Reduce + Orchestrator-Workers + Editor de Clareza + Auto-correção Cirúrgica + Auditoria Determinística**), mesa de indicadores ao vivo, memória de continuidade de 7 dias e saída responsiva para e-mail (Desktop & Mobile + Dark Mode) e arquivo Markdown/JSON.

> **Exemplo de edição real:** [archive/2026-12-24.md](archive/2026-12-24.md) · **Telemetria de fontes:** [archive/source_metrics.json](archive/source_metrics.json)

## Arquitetura V3.5 (6 estágios)

```mermaid
flowchart LR
    cron["Cloudflare Cron (05:55 BRT, seg-sex)"] --> gha["GitHub Actions (workflow_dispatch)"]
    gha --> collect["1. Coleta Paralela (25 RSS + BCB/FRED/Yahoo)"]
    collect --> triage["2. Triagem Map-Reduce (PT+EN, Tiers 1-3, 7d)"]
    triage --> enrich["3. Enriquecimento (full_text seletivo)"]
    enrich --> workers["4. Workers Paralelos (temas + radar + failover)"]
    workers --> editor["5. Editor de Clareza (rollback numérico)"]
    editor --> correct["6A. Auto-correção (temporal / lastro / idioma)"]
    correct --> audit["6B. Auditoria Final (URLs, selos, métricas)"]
    audit --> email["Resend / SMTP (HTML Desktop e Mobile)"]
    audit --> arch["Archive (Markdown + JSON)"]
```

1. **Coleta Paralela + Governança em 3 Tiers + Mesa de Abertura (9 indicadores ao vivo):**
   - **25 fontes diárias** em [config/sources.yaml](config/sources.yaml) (`T1=5, T2=15, T3=5`, além de 3 semanais preparadas para a Fase 2):
     - **Tier 1 (`1.0`):** bancos centrais e reguladores (Federal Reserve, BIS, ECB, BCB, CVM Legislação).
     - **Tier 2 (`0.78–0.90`):** jornalismo financeiro, corporativo e político (FT, Valor Investe, CNBC Finance/World/Top News, NPR Business, InfoMoney, Brazil Journal, NeoFeed, Exame Invest, BBC Business/World, Poder360, Agência Brasil).
     - **Tier 3 (`0.72–0.80`):** tecnologia e fronteira (MIT Technology Review, Wired AI, Ars Technica, TechCrunch, Hacker News Best).
   - Extração direta de `<content:encoded>` quando disponível e telemetria cumulativa por dia em `archive/source_metrics.json`.
   - **9 indicadores ao vivo** via **BCB SGS** (janela limitada até a data da edição e proteção anti-`304`), **FRED** e **Yahoo Finance**, organizados em **Pulso diário** (6 indicadores) e **Âncora macro** (3 indicadores), com `delta_polarity` (`up_good` / `up_stress` / `neutral`).
   - Janela automática expandida para **72h às segundas-feiras** (cobrindo sexta à noite e fim de semana).
2. **Triagem Semântica Map-Reduce ([config/reader_profile.yaml](config/reader_profile.yaml)):**
   - **Map (paralelo por pilar):** `gemini-3.5-flash-lite` agrupa fatos em PT+EN por evento concreto e elimina ruído óbvio por pilar.
   - **Reduce (Mesa Editorial Global):** `gemini-3.5-flash` calibra relevância com exemplos *few-shot*, respeita pesos por Tier e o teto `max_topics_per_pillar`, proíbe fusão indevida de matérias distintas do mesmo veículo, direciona fontes únicas atrás de paywall ou rumores Tier 3 preferencialmente ao **Radar rápido**, marca `Novo` vs. `Evolução` usando os últimos 7 dias em `archive/*.json` e bloqueia deterministicamente sobreposição entre `Em foco` e `Radar rápido`.
3. **Enriquecimento Seletivo Paralelo:** `ArticleEnricher` extrai o corpo limpo apenas dos artigos selecionados que ainda não vieram completos via RSS (com regra estrita de ancoragem em resumo para fontes fechadas por paywall).
4. **Redação Paralela (*Orchestrator-Workers*) + Failover:** um worker dedicado por tema + um worker para Radar Rápido, com `ModelCircuitBreaker` de sessão e fallback automático (`gemini-3.5-flash` → `gemini-3.5-flash-lite`) em picos de `429`/`503`/timeout.
5. **Editor de Clareza ("Teste do Leitor Inteligente"):** explica apenas siglas/jargões técnicos na primeira menção (preservando siglas triviais intactas) e revisa pt-BR com **rollback automático por tópico ou nota de radar** caso algum número seja omitido (permitindo ajuste de ano para corrigir contradição temporal).
6. **Auto-correção Cirúrgica + Auditoria Determinística (Quality Gate):**
   - **6A — Auto-correção Cirúrgica ([prompts/topic_corrector.md](prompts/topic_corrector.md)):** dispara uma passada focalizada por tópico apenas quando o auditor detecta **contradição temporal** (prazos/extensões futuras com data anterior à edição), **números sem lastro nas fontes/indicadores** ou **vazamento de inglês**, revalidando deterministicamente e sincronizando o resumo executivo quando há correção ou rollback.
   - **6B — Auditoria Final:** valida URLs contra a allowlist da rodada (com restauração automática de fontes verificadas se o modelo falhar), diferencia **`Fonte oficial`** (Tier 1 institucional) de **`Fonte única`** (demais temas com `< 2` fontes), limpa o selo em temas corroborados por 2+ fontes, sinaliza clichês genéricos, estima tempo de leitura e alinha a telemetria em `archive/source_metrics.json`.

## Estrutura do projeto

```text
.
├── config/                    # Fontes RSS (25 diárias + 3 semanais), indicadores e perfil editorial
├── prompts/                   # Prompts de Map-Reduce, redatores, radar, clareza e auto-correção
├── src/executive_briefing/
│   ├── collectors/            # RSS paralelo, extração full_text e BCB SGS / FRED / Yahoo
│   ├── processing/            # Deduplicação, normalização de URL e triagem Map-Reduce
│   ├── synthesis/             # Provedores LLM (circuit breaker), workers, refiner e auditor
│   ├── rendering/             # Templates Jinja2 (HTML Desktop/Mobile, Markdown e texto puro)
│   └── delivery/              # Envio Resend/SMTP e arquivamento + telemetria
├── infra/scheduler-worker/    # IaC do Cloudflare Worker (cron pontual 05:55 BRT)
├── archive/                   # Edições geradas (.md/.json) e source_metrics.json
└── tests/                     # 56 testes automatizados (pytest)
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

Modelos padrão recomendados:

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash-lite
LLM_TRIAGE_MODEL=gemini-3.5-flash
LLM_SYNTHESIS_MODEL=gemini-3.5-flash
LLM_EDITOR_MODEL=gemini-3.5-flash
```

## Uso

```bash
# Validar fontes, perfil editorial, indicadores e prompts
uv run executive-briefing validate-config

# Diagnóstico ao vivo dos 25 feeds RSS e 9 indicadores (sem gastar LLM)
uv run executive-briefing check-sources

# Demonstração ponta a ponta offline (sem rede e sem chave de API)
uv run executive-briefing run --offline-demo

# Coleta real + preview HTML sem disparar e-mail
uv run executive-briefing run --dry-run
```

O preview HTML é salvo em `archive/latest_preview.html` (ignorado pelo Git), validado em **Gmail Desktop e Mobile** (container fluido + dois blocos `<style>` isolados para `@media` mobile e Dark Mode, evitando remoção de regras pelo sanitizador do Gmail) e compacto (~50–60 KB, com folga frente ao limite de 102 KB do Gmail).

## Automação (Cloudflare Workers Cron + GitHub Actions)

Para evitar filas e atrasos do `schedule` nativo do GitHub Actions, o disparo é feito por um **Cloudflare Worker** ([infra/scheduler-worker/README.md](infra/scheduler-worker/README.md)):

- **Gatilho:** `55 8 * * MON-FRI` (`08:55 UTC` = **`05:55 America/Sao_Paulo`**, segunda a sexta — use sempre `MON-FRI` no Cloudflare, onde `1-5` significa domingo a quinta).
- **Execução:** o Worker chama `workflow_dispatch` em [.github/workflows/daily_briefing.yml](.github/workflows/daily_briefing.yml) (actions em Node 24, `timeout-minutes: 15`), que gera a edição, faz `git pull --rebase` e arquiva `archive/*.md` e `archive/*.json`, disparando via **Resend** ou **SMTP** (~05:58–06:00 BRT).
- **Secrets necessários:**
  - **GitHub Actions:** `GEMINI_API_KEY`, `EMAIL_FROM`, `EMAIL_TO`, `RESEND_API_KEY` (ou credenciais SMTP).
  - **Cloudflare Worker:** `GITHUB_DISPATCH_TOKEN` (Fine-grained PAT com permissão apenas de `Actions: Read and write` no repositório).

## Testes e qualidade

```bash
uv run ruff check .
uv run pytest -v
```

O workflow [.github/workflows/ci.yml](.github/workflows/ci.yml) executa `ruff`, `pytest` e `validate-config` automaticamente em cada push e pull request para `main` (ignorando commits automáticos em `archive/**`).

## Roadmap

- **Fase 1 — Edição Diária `Δ DELTA`:** concluída em produção (coleta, triagem, síntese, auditoria/auto-correção, layout Desktop/Mobile, Resend e disparo pontual via Cloudflare Workers).
- **Fase 2 — Edição Semanal `Δ DELTA`:** planejada (consolidação dos últimos 7 dias em `archive/*.json` + 3 fontes semanais já configuradas: *The Economist Finance*, *The Economist International* e *Stratechery*).

## Licença

Distribuído sob a licença [MIT](LICENSE).
