import { defineConfig } from "@playwright/test";

// 端口隔离：多个 worktree 并发跑 e2e 时设 JAVSCRIBE_E2E_PORT_BASE（如 18300），
// 各 mock 端口按 8302/8303/8304/8306 相对 8300 的偏移整体平移；不设时保持原端口。
const portBase = Number(process.env.JAVSCRIBE_E2E_PORT_BASE || 0);
const e2ePort = (n: number): number =>
  Number.isFinite(portBase) && portBase > 0 ? portBase + (n - 8300) : n;
const MOCK_PORT = e2ePort(8302);
const SLOW_FEED_PORT = e2ePort(8303);
const FEED_PORT = e2ePort(8304);
const GITHUB_PORT = e2ePort(8306);

// 桌面端 e2e：pnpm test:e2e:desktop（xvfb-run 下跑，每 test 全新 userData 冷启动 Electron）
//  - mock serve：node（127.0.0.1:8302），与 web 同一 mock，协议忠实复刻 serve 8300
//  - 桌面端直连 mock（不经 8400 工作台），所以 webServer 只起 mock
//  - 前置：pnpm build:desktop（client 有改动时必须先重建，helpers 会检查产物并给出提示）
export default defineConfig({
  globalSetup: "./client/tests/e2e/desktop/global-setup.ts",
  testDir: "client/tests/e2e",
  testMatch: /desktop\/.*\.spec\.ts/,
  timeout: 180_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report-desktop" }]],
  outputDir: "test-results-desktop",
  use: {
    viewport: { width: 1440, height: 1000 },
    deviceScaleFactor: 1,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    actionTimeout: 20_000,
  },
  webServer: [
    {
      command: `node client/tests/e2e/mock-serve.mjs ${MOCK_PORT}`,
      url: `http://127.0.0.1:${MOCK_PORT}/health`,
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
    {
      // electron-updater generic feed（更新链路 e2e；8304）
      command: `node client/tests/e2e/mock-update-feed.mjs ${FEED_PORT}`,
      url: `http://127.0.0.1:${FEED_PORT}/latest-linux.yml`,
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
    {
      // 更新渠道择优 e2e：慢渠道（TTFB 延迟 2s，探测超时 3s 内仍可用但更慢）；快渠道=8304 无延迟实例
      command: `node client/tests/e2e/mock-update-feed.mjs ${SLOW_FEED_PORT} 2000`, // argv 传延迟：webServer command 走平台 shell，win 不认 VAR=x 前缀
      url: `http://127.0.0.1:${SLOW_FEED_PORT}/latest-linux.yml`,
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
    {
      // GitHub Releases API（服务端新版本检查 e2e；8306——8305 被 engine-select 第二台 mock-serve 占用）
      // 版本 0.1.0 = mock-serve 默认 VERSION → 「同版本无角标」基线；用例内切 serve-v0.2.0 验证角标
      command: `node client/tests/e2e/mock-github.mjs ${GITHUB_PORT} 0.1.0`,
      url: `http://127.0.0.1:${GITHUB_PORT}/repos/JavdBviewed/JavScribe/releases`,
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
  ],
});
