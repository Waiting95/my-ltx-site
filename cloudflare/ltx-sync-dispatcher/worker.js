/**
 * Cloudflare Cron Trigger dispatcher for Waiting95/my-ltx-site.
 *
 * GitHub Actions schedule events never fired for the site (a fork) or a newly
 * created non-fork dispatcher repository. This Worker is the reliable timer.
 * It only asks the site's existing workflow to run; all data validation and
 * commits happen there with the site repository's own GITHUB_TOKEN.
 */
const DISPATCH_URL =
  "https://api.github.com/repos/Waiting95/my-ltx-site/actions/workflows/sync.yml/dispatches";
const PRODUCTION_CRON = "*/30 * * * *";

async function dispatchSync(env, cron) {
  if (!env.SYNC_DISPATCH_TOKEN) {
    throw new Error("Missing SYNC_DISPATCH_TOKEN secret");
  }

  const response = await fetch(DISPATCH_URL, {
    method: "POST",
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${env.SYNC_DISPATCH_TOKEN}`,
      "Content-Type": "application/json",
      "User-Agent": "ltx-sync-dispatch-cron",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({ ref: "main" }),
  });

  if (response.status !== 204) {
    const detail = (await response.text()).slice(0, 500);
    throw new Error(
      `GitHub workflow dispatch failed: HTTP ${response.status} ${detail}`,
    );
  }

  console.log(
    JSON.stringify({
      event: "ltx_sync_dispatched",
      cron,
      status: response.status,
      at: new Date().toISOString(),
    }),
  );
}

export default {
  async scheduled(controller, env, ctx) {
    const scheduledAt = new Date(controller.scheduledTime);
    // Guard against a stale test trigger while a cron schedule edit propagates.
    // Only the production */30 trigger (at :00 or :30 UTC) may dispatch work.
    if (
      controller.cron !== PRODUCTION_CRON ||
      ![0, 30].includes(scheduledAt.getUTCMinutes())
    ) {
      console.log(
        JSON.stringify({
          event: "ltx_sync_skipped_nonproduction_slot",
          cron: controller.cron,
          scheduledAt: scheduledAt.toISOString(),
        }),
      );
      return;
    }
    await dispatchSync(env, controller.cron);
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({
        service: "ltx-sync-dispatch",
        configured: Boolean(env.SYNC_DISPATCH_TOKEN),
      });
    }
    return new Response("Not found", { status: 404 });
  },
};
