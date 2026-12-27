# Δ DELTA — Cloudflare Workers Cron Scheduler

Dispara o workflow `daily_briefing.yml` no GitHub Actions via `workflow_dispatch` com pontualidade de segundos, evitando a fila e os atrasos do `schedule` nativo do GitHub.

## Horário configurado
- **Cron (UTC):** `55 8 * * *` (`08:55 UTC` = **`05:55 America/Sao_Paulo`**, todos os dias, segunda a domingo)
  - *Obs.: `*` executa todos os dias sem ambiguidade de numeração de dia da semana no Cloudflare.*
- Como o pipeline leva ~1 a 4 minutos, o e-mail chega pontualmente por volta das **05:59–06:00 BRT**.

## Segurança e Secret necessário
O Worker lê **apenas 1 secret**: `GITHUB_DISPATCH_TOKEN`.

1. Crie um **Fine-grained Personal Access Token** no GitHub:
   - **Repository access:** *Only select repositories* → `BrunoMorimoto/delta-briefing`
   - **Repository permissions:** `Actions` → **Read and write** *(nenhuma outra permissão)*
2. No painel da Cloudflare (**Workers & Pages → `delta-briefing-scheduler` → Settings → Variables and Secrets → Add**), crie:
   - **Type:** `Secret`
   - **Name:** `GITHUB_DISPATCH_TOKEN`
   - **Value:** cole o token gerado no passo 1.

## Observabilidade
- Logs estruturados em JSON e Traces habilitados (`head_sampling_rate: 1`).
- Eventos emitidos: `workflow_dispatched`, `workflow_dispatch_failed` e `missing_secret`.
- Endpoint HTTP somente leitura: `GET /health` (nunca dispara workflows via HTTP público).
