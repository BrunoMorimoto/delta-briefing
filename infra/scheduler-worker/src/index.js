const GITHUB_API_VERSION = "2022-11-28";

async function readErrorSnippet(response, maxChars = 400) {
  if (!response.body) {
    return "";
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let result = "";
  try {
    while (result.length < maxChars) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      result += decoder.decode(value, { stream: true });
    }
    return result.slice(0, maxChars).trim();
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return new Response(
        JSON.stringify({ ok: true, service: "delta-briefing-scheduler" }),
        {
          status: 200,
          headers: { "content-type": "application/json; charset=utf-8" },
        },
      );
    }
    return new Response(JSON.stringify({ error: "Not found" }), {
      status: 404,
      headers: { "content-type": "application/json; charset=utf-8" },
    });
  },

  async scheduled(controller, env, ctx) {
    const owner = env.GITHUB_OWNER;
    const repo = env.GITHUB_REPO;
    const weeklyCron = env.WEEKLY_CRON || "55 10 * * SUN";
    const isWeekly = controller.cron === weeklyCron;
    const edition = isWeekly ? "weekly" : "daily";
    const workflowFile = isWeekly
      ? env.GITHUB_WEEKLY_WORKFLOW_FILE || "weekly_briefing.yml"
      : env.GITHUB_WORKFLOW_FILE || "daily_briefing.yml";
    const ref = env.GITHUB_REF || "main";
    const token = env.GITHUB_DISPATCH_TOKEN;

    if (!token) {
      console.error(
        JSON.stringify({
          event: "missing_secret",
          secret: "GITHUB_DISPATCH_TOKEN",
          edition,
          cron: controller.cron,
        }),
      );
      throw new Error("Missing required secret: GITHUB_DISPATCH_TOKEN");
    }

    const endpoint =
      `https://api.github.com/repos/${owner}/${repo}` +
      `/actions/workflows/${workflowFile}/dispatches`;

    const dispatchPromise = (async () => {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": GITHUB_API_VERSION,
          "User-Agent": "delta-briefing-scheduler/1.0",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref }),
      });

      if (!response.ok) {
        const detail = await readErrorSnippet(response);
        console.error(
          JSON.stringify({
            event: "workflow_dispatch_failed",
            status: response.status,
            repo: `${owner}/${repo}`,
            edition,
            workflow: workflowFile,
            cron: controller.cron,
            detail,
          }),
        );
        throw new Error(
          `GitHub workflow_dispatch failed with HTTP ${response.status}`,
        );
      }

      console.log(
        JSON.stringify({
          event: "workflow_dispatched",
          status: response.status,
          repo: `${owner}/${repo}`,
          edition,
          workflow: workflowFile,
          ref,
          cron: controller.cron,
          scheduledTime: new Date(controller.scheduledTime).toISOString(),
        }),
      );
    })();

    ctx.waitUntil(dispatchPromise);
    await dispatchPromise;
  },
};
