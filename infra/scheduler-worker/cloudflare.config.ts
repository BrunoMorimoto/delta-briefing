import { defineConfig, triggers } from "cf/config";
import * as entrypoint from "./src/index.js" with { type: "cf-worker" };

export default defineConfig({
  worker: {
    name: "delta-briefing-scheduler",
    entrypoint,
    compatibilityDate: "2026-12-24",
    compatibilityFlags: ["nodejs_compat"],
    vars: {
      GITHUB_OWNER: "BrunoMorimoto",
      GITHUB_REPO: "delta-briefing",
      GITHUB_WORKFLOW_FILE: "daily_briefing.yml",
      GITHUB_REF: "main",
    },
    observability: {
      enabled: true,
      logs: {
        enabled: true,
        headSamplingRate: 1,
        invocationLogs: true,
        persist: true,
      },
      traces: {
        enabled: true,
        headSamplingRate: 1,
        persist: true,
      },
    },
    triggers: [
      // 08:55 UTC = 05:55 America/Sao_Paulo (weekdays) -> email arrives ~05:59-06:00 BRT
      triggers.scheduled({ schedule: "55 8 * * MON-FRI" }),
    ],
  },
});
