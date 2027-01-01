import { defineConfig } from "@playwright/test";

// 自检线（10-23-javscribe-selfaudit-ux）：JavScribe 应用本体全量真机走查
//   audit-tour.spec.ts  — mock 后端全功能走查（linux-unpacked 打包形态，冷启动逐 tab 截图 + 控制台采集）
//   audit-real.spec.ts  — 真实 serve 127/158（:8300）全管线（只读使用：不改配置/不重启/不清其队列）
//
// 与回归门禁隔离：
//   - testDir = client/tests/e2e/audit（desktop 门禁 testMatch 只吃 desktop/，互不侵入）
//   - 截图 = 非基线式（page.screenshot → /tmp/js-audit-shots/<kind>/），供人工目检，不进 CI 基线
//
// webServer = 桌面端回归所需 mock 的并集（8302 mock serve、8303/8306 mock-github、8304 更新 feed）
// reuseExistingServer=false：审计要求干净后端状态（端口被占则先自行清理）

export default defineConfig({
  testDir: "client/tests/e2e/audit",
  testMatch: /.*\.spec\.ts/,
  timeout: 600_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report-audit" }]],
  outputDir: "test-results-audit",
  use: {
    viewport: { width: 1440, height: 1000 },
    deviceScaleFactor: 1,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    actionTimeout: 20_000,
  },
  webServer: [
    // 桌面客户端 mock（无版本参 → 默认 0.1.0，与 8306 同版本基线）
    {
      command: "node client/tests/e2e/mock-serve.mjs 8302",
      url: "http://127.0.0.1:8302/health",
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: "node client/tests/e2e/mock-github.mjs 8303 0.1.0",
      url: "http://127.0.0.1:8303/repos/JavdBviewed/JavScribe/releases",
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: "node client/tests/e2e/mock-update-feed.mjs 8304",
      url: "http://127.0.0.1:8304/latest-linux.yml",
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: "node client/tests/e2e/mock-github.mjs 8306 0.1.0",
      url: "http://127.0.0.1:8306/repos/JavdBviewed/JavScribe/releases",
      reuseExistingServer: false,
      timeout: 30_000,
    },
  ],
});
