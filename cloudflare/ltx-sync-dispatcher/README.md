# LTX 定时同步调度器

GitHub 的 `schedule` 触发器在这个 Fork 仓库中没有实际运行；为它单独创建的
非 Fork 调度仓库也没有收到 `schedule` 事件。因此由 Cloudflare Worker
`ltx-sync-dispatch` 的 Cron Trigger 充当计时器。

它不抓取数据，也不直接修改站点。每 30 分钟（UTC `:00` 和 `:30`）它调用
`Waiting95/my-ltx-site` 的 `sync.yml` 工作流 `workflow_dispatch` 接口。
真正的抓取校验、提交和 Cloudflare Pages 部署仍由该仓库中的
`scripts/sync_msinc.py` 和 `.github/workflows/sync.yml` 完成。

- 入口：`worker.js`
- 生产 Cron：`*/30 * * * *`
- 必需 Secret：`SYNC_DISPATCH_TOKEN`（只存在 Cloudflare 的加密变量中，仓库不含凭据）
- 手工触发：在 Cloudflare 控制台打开 Worker → Settings → Trigger events → Cron triggers
  编辑 `Runs`；或对站点仓库手动运行 `Sync LTX data from upstream` 工作流

使用 Wrangler 重新部署时，在包含 `wrangler.toml` 的目录执行 `wrangler deploy`。
生产 Secret 可通过 `wrangler secret put SYNC_DISPATCH_TOKEN` 设置。
