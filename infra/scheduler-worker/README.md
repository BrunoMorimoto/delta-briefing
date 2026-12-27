# Δ DELTA — Cloudflare Workers Cron Scheduler

Dispara os workflows `daily_briefing.yml` e `weekly_briefing.yml` no GitHub Actions via `workflow_dispatch` com pontualidade de segundos, evitando a fila e os atrasos do `schedule` nativo do GitHub.

## Horários configurados
- **Diária (`daily_briefing.yml`):** `55 8 * * MON-SAT` (`08:55 UTC` = **`05:55 America/Sao_Paulo`**, segunda a sábado → chega ~**05:59–06:00 BRT**).
- **Semanal (`weekly_briefing.yml`):** `55 10 * * SUN` (`10:55 UTC` = **`07:55 America/Sao_Paulo`**, domingos → chega ~**08:00 BRT**).
- *Obs.: use sempre nomes de dias (`MON-SAT`, `SUN`) no Cloudflare, pois lá a numeração segue estilo Quartz (`1 = SUN`).*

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
