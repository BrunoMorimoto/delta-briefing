# Δ DELTA — Daily Executive Briefing (V3.5)

> *"O que mudou de verdade no Brasil, nos mercados e em IA."*

Sistema diário de inteligência editorial (Brasil & Global) com arquitetura **V3.5** de **6 estágios** (**Map-Reduce + Orchestrator-Workers + Editor de Clareza + Auditoria Determinística**), mesa de indicadores ao vivo, memória de continuidade de 7 dias e saída pronta para e-mail (HTML responsivo com Dark Mode + texto puro) e arquivo Markdown/JSON.

## Arquitetura V3.5 (6 estágios)

1. **Coleta Paralela + Governança em 3 Tiers + Mesa de Abertura (9 indicadores ao vivo):**
   - **23 fontes diárias** em `config/sources.yaml` (além de 3 semanais preparadas para a Fase 2):
     - **Tier 1 (`1.0`):** bancos centrais e reguladores (Federal Reserve, BIS, ECB, BCB, CVM Legislação).
     - **Tier 2 (`0.78–0.90`):** jornalismo financeiro, corporativo e político (FT, Valor Investe, CNBC, InfoMoney, Brazil Journal, NeoFeed, Exame Invest, BBC, Poder360, Agência Brasil).
     - **Tier 3 (`0.72–0.80`):** tecnologia e fronteira (MIT Technology Review, Wired AI, Ars Technica, TechCrunch, Hacker News Best).
   - Extração direta de `<content:encoded>` quando disponível e telemetria cumulativa por dia em `archive/source_metrics.json`.
   - **9 indicadores ao vivo** via **BCB SGS** (com janela limitada até a data da edição e proteção anti-`304`), **FRED** e **Yahoo Finance**, organizados em **Pulso diário** (6 indicadores) e **Âncora macro** (3 indicadores), com `delta_polarity` (`up_good` / `up_stress` / `neutral`).
   - Janela automática expandida para **72h às segundas-feiras** (cobrindo sexta à noite e fim de semana).
2. **Triagem Semântica Map-Reduce (`config/reader_profile.yaml`):**
   - **Map (paralelo por pilar):** `gemini-3.5-flash-lite` agrupa fatos em PT+EN e elimina ruído óbvio por pilar.
   - **Reduce (Mesa Editorial Global):** `gemini-3.5-flash` calibra relevância com exemplos *few-shot*, respeita pesos por Tier e o teto `max_topics_per_pillar`, marca `Novo` vs. `Evolução` usando os últimos 7 dias em `archive/*.json` e bloqueia deterministicamente vazamento/sobreposição entre `Em foco` e `Radar rápido`.
3. **Enriquecimento Seletivo Paralelo:** `ArticleEnricher` extrai o corpo limpo apenas dos artigos selecionados que ainda não vieram completos via RSS.
4. **Redação Paralela (*Orchestrator-Workers*) + Failover:** um worker dedicado por tema + um worker para Radar Rápido, com `ModelCircuitBreaker` de sessão e fallback automático (`gemini-3.5-flash` → `gemini-3.5-flash-lite`) em picos de `429`/`503`/timeout.
5. **Editor de Clareza ("Teste do Leitor Inteligente"):** explica apenas siglas/jargões técnicos na primeira menção (preservando siglas triviais intactas) e revisa pt-BR com **rollback automático por tópico ou nota de radar** caso algum número seja omitido.
6. **Auditoria Determinística (Quality Gate):** valida URLs contra a allowlist da rodada (com restauração automática de fontes verificadas se o modelo falhar), aplica aviso de fonte única, sinaliza clichês genéricos, estima tempo de leitura e registra falhas de workers em `quality_warnings`.

## Configuração

Requer Python 3.12+ e [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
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

# Diagnóstico ao vivo dos 23 feeds RSS e 9 indicadores (sem gastar LLM)
uv run executive-briefing check-sources

# Demonstração ponta a ponta offline (sem rede e sem chave de API)
uv run executive-briefing run --offline-demo

# Coleta real + preview HTML sem disparar e-mail
uv run executive-briefing run --dry-run
```

O preview HTML é salvo em `archive/latest_preview.html` (ignorado pelo Git) e compacto (~50–60 KB, com folga frente ao limite de 102 KB do Gmail), com preheader de caixa de entrada e suporte a Dark Mode.

## Automação (GitHub Actions)

O workflow [.github/workflows/daily_briefing.yml](.github/workflows/daily_briefing.yml) executa em dias úteis às `06:00` (`America/Sao_Paulo`), arquiva `archive/*.md` e `archive/*.json` e suporta disparo via `Resend` ou `SMTP` usando GitHub Secrets (`GEMINI_API_KEY`, `EMAIL_FROM`, `EMAIL_TO`, `RESEND_API_KEY` ou credenciais SMTP).

## Testes e qualidade

```bash
uv run ruff check .
uv run pytest -v
```
