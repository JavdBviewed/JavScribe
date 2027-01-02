// 桌面端 e2e 基础设施：每 test 全新 userData 冷启动 Electron（_electron.launch），
// mock serve（8302）由 playwright.desktop.config.ts 的 webServer 托管。
//
// 与 web helpers 的差异：
//  - 没有 8400 工作台代理：页面 file:// 加载，数据链路是 renderer → IPC → main 直连 mock
//  - 引擎 Key 预置在 userData/engines.json（等价 web 的 cleanEngines：启动即 has_key），
//    「Key 登记 UI 流程」单独有一个用例走真实 UI 路径
//  - 无 page.goto（loadFile 自动）；「重启」= close + 同 userData 重新 launch
import {
  test as base, expect, _electron as electron,
  type Page, type APIRequestContext,
} from "@playwright/test";
import { appendFileSync, cpSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { homedir, tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

// 端口隔离：与 playwright.desktop.config.ts 同一口径（JAVSCRIBE_E2E_PORT_BASE 平移 mock 端口）
const portBase = Number(process.env.JAVSCRIBE_E2E_PORT_BASE || 0);
const e2ePort = (n: number): number =>
  Number.isFinite(portBase) && portBase > 0 ? portBase + (n - 8300) : n;
const MOCK_PORT = e2ePort(8302);
const UPDATE_FEED_PORT = e2ePort(8304);
const UPDATE_GITHUB_PORT = e2ePort(8306);
export const MOCK = `http://127.0.0.1:${MOCK_PORT}`;
const UPDATE_FEED = `http://127.0.0.1:${UPDATE_FEED_PORT}/`;
const UPDATE_GITHUB_BASE = `http://127.0.0.1:${UPDATE_GITHUB_PORT}`;
export const MOCK_KEY = "mock-key-123";
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../../../");
// 客户端版本（package.json 单一事实源；#health / #foot-ver 的版本来自 main 的 app.getVersion()）
export const CLIENT_VERSION =
  (readFileSync(join(ROOT, "package.json"), "utf-8").match(/"version":\s*"([^"]+)"/) || [])[1] || "0.0.0";
// fixture 走 /tmp 安全副本（global-setup.ts 每次运行覆盖），与仓库原件解耦（见 global-setup.ts 注释）
export const FIXTURES = join(tmpdir(), "javscribe-e2e-fixtures");
const REPO_FIXTURES = fileURLToPath(new URL("../fixtures", import.meta.url));
export const DIST = join(ROOT, "client", "dist-desktop");

/** Desktop 后台扫描的安全夹具：只在 /tmp 建目录，不触碰真实媒体/网盘路径。 */
export function makeScanDir(name = "javscribe-desktop-scan-e2e"): string {
  const dir = join(tmpdir(), name);
  rmSync(dir, { recursive: true, force: true });
  mkdirSync(dir, { recursive: true });
  copyFileSync(join(FIXTURES, "video-a.mp4"), join(dir, "AKDL-001.mp4"));
  copyFileSync(join(FIXTURES, "video-a.mp4"), join(dir, "AKDL-002.mp4"));
  writeFileSync(join(dir, "AKDL-002.zh.srt"), "1\n00:00:00,000 --> 00:00:02,000\n测试字幕\n", "utf8");
  copyFileSync(join(FIXTURES, "video-b.mkv"), join(dir, "SUB-001.mkv"));
  return dir;
}

// ---------------------------------------------------------------------------
// fixtures 自愈：副本缺失 → 从仓库原件补拷（原件缺失则 git restore）。
// fixtures 已入库（commit f2cd2e0），缺了能直接 restore，保证每个 test 冷启动时齐全。
// ---------------------------------------------------------------------------
const FIXTURE_FILES = ["video-a.mp4", "video-b.mkv", "sine.opus", "folder/video-c.mp4", "folder/video-c.zh.srt"];
export function ensureFixtures(): void {
  // 副本缺失 → 从仓库原件补拷（原件缺失则 git restore）；副本永不被 e2e 删除
  const missing = FIXTURE_FILES.filter((f) => !existsSync(join(FIXTURES, f)));
  if (!missing.length) return;
  console.log(`[fixtures] 副本缺失 ${missing.join(", ")} → 从仓库补拷`);
  for (const f of missing) {
    const src = join(REPO_FIXTURES, f);
    if (!existsSync(src)) {
      try {
        execFileSync("git", ["restore", "--", "client/tests/e2e/fixtures"], { cwd: ROOT, stdio: "pipe" });
      } catch { /* 下面统一校验 */ }
    }
    if (!existsSync(src)) {
      throw new Error(`fixture 缺失且 git restore 失败：${f}（仓库原件被外部同步/git 进程删除且不在 git 索引）`);
    }
    cpSync(src, join(FIXTURES, f));
  }
}

export type ElectronApp = Awaited<ReturnType<typeof electron.launch>>;

// ---------------------------------------------------------------------------
// mock serve 控制口（127.0.0.1:8302）
// ---------------------------------------------------------------------------

export async function mockControl(req: APIRequestContext, path: string, body?: unknown) {
  const r = await req.post(`${MOCK}/_mock/${path}`, {
    data: body === undefined ? "{}" : body,
    headers: { "Content-Type": "application/json" },
  });
  if (!r.ok()) throw new Error(`mock control ${path} -> ${r.status()}`);
  return r.json();
}

export const mockReset = (req: APIRequestContext) => mockControl(req, "reset");
export const mockPause = (req: APIRequestContext) => mockControl(req, "pause");
export const mockResume = (req: APIRequestContext) => mockControl(req, "resume");
export const mockSeed = (req: APIRequestContext, body: unknown) => mockControl(req, "seed", body);
export const mockConfigMode = (req: APIRequestContext, mode: string) => mockControl(req, "config-mode", { mode });
export const mockSpeed = (req: APIRequestContext, body: { step: number; tickMs?: number }) => mockControl(req, "speed", body);
export const mockUploadDelay = (req: APIRequestContext, ms: number) => mockControl(req, "upload-delay", { ms });

export async function mockJobs(req: APIRequestContext): Promise<any[]> {
  return (await (await req.get(`${MOCK}/jobs`)).json()) as any[];
}

/** 等 mock 侧某 job 真正 finished（getResultData 前必须等，serve 未完成 result 404） */
export async function waitForMockJobFinished(
  req: APIRequestContext, jobId: string, timeoutMs = 20_000,
) {
  const t0 = Date.now();
  for (;;) {
    const j = (await (await req.get(`${MOCK}/jobs/${encodeURIComponent(jobId)}`)).json()) as any;
    if (j && j.state === "finished") return j;
    if (Date.now() - t0 > timeoutMs) throw new Error(`mock job ${jobId} 未在超时内 finished`);
    await new Promise((r) => setTimeout(r, 150));
  }
}

// ---------------------------------------------------------------------------
// Electron 启动
// ---------------------------------------------------------------------------

function ffmpegEnv(): Record<string, string> {
  // 未显式指定时用系统 PATH 的 ffmpeg（裸名不走 existsSync，由 main 的 PATH 兜底解析）
  const bare = process.platform === "win32" ? "ffmpeg.exe" : "ffmpeg";
  const ff = process.env.JAVSCRIBE_FFMPEG || bare;
  if (!ff.includes("/") && !ff.includes("\\")) return {};
  return existsSync(ff) ? { JAVSCRIBE_FFMPEG: ff } : {};
}

export function assertDistBuilt(): void {
  if (!existsSync(join(DIST, "index.html")) || !existsSync(join(DIST, "main.cjs"))) {
    throw new Error("client/dist-desktop 未构建——先跑 pnpm build:desktop");
  }
}

export async function launchApp(
  userData: string,
  extraEnv: Record<string, string> = {},
  extraArgs: string[] = [],
) {
  return electron.launch({
    args: [DIST, "--no-sandbox", ...extraArgs],
    env: {
      ...process.env,
      JAVSCRIBE_CLIENT_USERDATA: userData,
      JAVSCRIBE_ENGINES: `mock=${MOCK}`,
      // 无框窗口：viewport 与 web 基线（1440x1000）一致
      JAVSCRIBE_CLIENT_FRAMELESS: "1",
      // watch e2e 提速：最小轮询间隔 300ms（生产默认 5000ms；不启用 watch 的 test 无感）
      JAVSCRIBE_WATCH_MIN_POLL_MS: "300",
      // 服务端新版本检查指向本地 mock-github（8306），e2e 零外网；3s 间隔便于用例内切换 Release
      JAVSCRIBE_UPDATE_GITHUB_BASE: UPDATE_GITHUB_BASE,
      JAVSCRIBE_UPDATE_INTERVAL_S: "3",
      // 外链（target=_blank）交系统浏览器：记录实际交出的 URL 供 t-call openedExternal 断言
      JAVSCRIBE_OPEN_EXTERNAL_CAPTURE: "1",
      // 存储与清理「打开归档目录」：记录 shell.openPath 交出的目录供 t-call openedPaths 断言
      JAVSCRIBE_OPEN_PATH_CAPTURE: "1",
      // e2e 容器无浏览器：openExternal→xdg-open 走 /bin/true 秒退，
      // 避免 xfce4-mime-helper 孤儿进程持 Electron stdio fd 致 app.close() 挂死
      BROWSER: "/bin/true",
      ...ffmpegEnv(),
      ...extraEnv,
    },
  });
}

// ---------------------------------------------------------------------------
// 打包形态（release/linux-unpacked）——更新链路 e2e 专用
//  - JAVSCRIBE_UPDATE_FEED：electron-updater generic feed 指向本地 mock-update-feed(8304)
//  - JAVSCRIBE_NO_UPDATE_RELUNCH=1：「重启并安装」只 app.quit()，e2e 断言进程退出
//  - ffmpeg 随包 resources（extraResources），无需 JAVSCRIBE_FFMPEG
// ---------------------------------------------------------------------------

export const PACKED = join(ROOT, "release", "linux-unpacked");
export const PACKED_BIN = join(PACKED, "jav-scribe-client");

// electron-updater 下载缓存位于 userData 之外（appCacheDir/<updaterCacheDirName>，见打包产物
// resources/app-update.yml），跨用例/跨轮次共享：缓存包与清单 sha 一致时 electron-updater 跳过
// 网络请求直接 update-downloaded，会污染「下载走所选渠道」类断言（重跑必挂）。
// 每次打包形态 launch 前整目录清空，保证用例自洽（仅 e2e 本地缓存，不触碰生产路径）。
const UPDATER_CACHE_DIR = join(
  (process.env.XDG_CACHE_HOME || "").trim() || join(homedir(), ".cache"),
  "jav-scribe-client-updater",
);
/** 打包形态主进程 stderr 落盘（每次 launch 截断重写），供本机 e2e 失败取证 */
const APP_STDERR_LOG = "/tmp/javscribe-e2e-app-stderr.log";

export async function launchPackedApp(userData: string, extraEnv: Record<string, string> = {}) {
  try {
    rmSync(UPDATER_CACHE_DIR, { recursive: true, force: true });
  } catch { /* 缓存清理失败不阻塞用例 */ }
  const app = await electron.launch({
    executablePath: PACKED_BIN,
    args: ["--no-sandbox"],
    env: {
      ...process.env,
      JAVSCRIBE_CLIENT_USERDATA: userData,
      JAVSCRIBE_ENGINES: `mock=${MOCK}`,
      JAVSCRIBE_CLIENT_FRAMELESS: "1",
      JAVSCRIBE_UPDATE_FEED: UPDATE_FEED,
      JAVSCRIBE_NO_UPDATE_RELUNCH: "1",
      // 服务端新版本检查指向本地 mock-github（8306），e2e 零外网
      JAVSCRIBE_UPDATE_GITHUB_BASE: UPDATE_GITHUB_BASE,
      JAVSCRIBE_UPDATE_INTERVAL_S: "3",
      // 外链（target=_blank）交系统浏览器：记录实际交出的 URL 供 t-call openedExternal 断言
      JAVSCRIBE_OPEN_EXTERNAL_CAPTURE: "1",
      JAVSCRIBE_OPEN_PATH_CAPTURE: "1",
      // e2e 跑的是 linux-unpacked（非 AppImage 运行时）：electron-updater 的 Linux 实现
      // （AppImageUpdater）默认只在 APPIMAGE 环境变量存在时启用检查/下载链路。
      // 真实 AppImage 运行时由内核 magic 自动设置该变量，这里仿真之（值=当前二进制路径，
      // 仅用于差分下载的「旧文件」探测，mock 无 blockmap → 自动落回全量下载）。
      APPIMAGE: PACKED_BIN,
      ...extraEnv,
    },
  });
  try {
    writeFileSync(APP_STDERR_LOG, "");
    app.process().stderr?.on("data", (d: Buffer) => appendFileSync(APP_STDERR_LOG, d));
  } catch { /* ignore */ }
  return app;
}

/** 打包形态冷启动 + 等引擎在线 */
export async function relaunchPacked(userData: string, extraEnv: Record<string, string> = {}) {
  const app = await launchPackedApp(userData, extraEnv);
  const page = await app.firstWindow();
  await waitForReady(page);
  return { app, page };
}

/**
 * 桌面壳：切换侧边栏视图。默认视图 = dispatch；
 * 隐藏视图的元素 toBeVisible/click/元素截图都会失败，断言前先切过去。
 * 点击 nav 按钮并等对应 section 挂上 .view-on。
 */
export async function goView(page: Page, view: "dispatch" | "jobs" | "ccfg" | "logs") {
  if (view === "logs") {
    // 单体版日志不再占侧边栏入口：设置 → 更新与日志 → 打开日志
    await page.locator('.view-tab[data-view="ccfg"]').click();
    const tab = page.locator('#sec-ccfg .cfg-tab[data-cctab="update"]');
    await expect(tab).toBeVisible({ timeout: 10_000 });
    await tab.click();
    await page.locator("#cc-open-logs").click();
    await expect(page.locator("#sec-logs")).toHaveClass(/view-on/);
    return;
  }
  await page.locator(`.view-tab[data-view="${view}"]`).click();
  await expect(page.locator(`#sec-${view}`)).toHaveClass(/view-on/);
}

/** 冷启动 + 等引擎在线（health 文案 v<客户端版本> · 服务 1/1 在线） */
export async function waitForReady(page: Page) {
  await page.getByText(/本地核心/).first().waitFor({ timeout: 25_000 });
}

/** 同 userData 重启（localStorage / engines.json 持久化验证） */
export async function relaunch(userData: string) {
  const app = await launchApp(userData);
  const page = await app.firstWindow();
  await waitForReady(page);
  return { app, page };
}

// ---------------------------------------------------------------------------
// fixtures：userData（mock reset + 预置引擎表）→ app → page
// ---------------------------------------------------------------------------

type DesktopFixtures = {
  userData: string;
  app: ElectronApp;
  page: Page;
};

export const test = base.extend<DesktopFixtures>({
  userData: async ({ request }, use) => {
    assertDistBuilt();
    ensureFixtures();
    await mockReset(request);
    const dir = mkdtempSync(join(tmpdir(), "javscribe-e2e-"));
    writeFileSync(
      join(dir, "engines.json"),
      JSON.stringify({ engines: [{ name: "mock", url: MOCK, api_key: MOCK_KEY }] }, null, 1),
      "utf-8",
    );
    await use(dir);
    rmSync(dir, { recursive: true, force: true });
  },
  app: async ({ userData }, use) => {
    const app = await launchApp(userData);
    await use(app);
    await app.close().catch(() => {});
  },
  page: async ({ app }, use) => {
    const page = await app.firstWindow();
    await waitForReady(page);
    await use(page);
  },
});

export { expect };
export type { APIRequestContext } from "@playwright/test";

// ---------------------------------------------------------------------------
// 页面级 helper
// ---------------------------------------------------------------------------

/**
 * 等 state.engines 里该引擎 has_key 就位（Key 登记 UI 流程用）。
 * app.ts 把 state 挂在 window 上；Playwright 1.63 字符串形式 waitForFunction 有 bug，必须函数形式。
 */
export async function waitForEngineKey(page: Page, name = "mock") {
  await page.waitForFunction(
    (n) => {
      try {
        const s = (window as unknown as { state?: { engines?: Array<{ name: string; has_key: boolean }> } }).state;
        return !!s && Array.isArray(s.engines) && s.engines.some((e) => e.name === n && e.has_key === true);
      } catch {
        return false;
      }
    },
    name,
    { timeout: 20_000 },
  );
}

/**
 * 截图前冻结所有动态元素（与 web freezeForShot 同款，保证基线可比）：
 * mock 暂停 + CSS 动画暂停 + 时钟/更新时间/行内耗时隐藏 + ETA 清空
 */
export async function freezeForShot(page: Page, req: APIRequestContext) {
  await mockPause(req).catch(() => {});
  await page.evaluate((curVer: string) => {
    document.getAnimations().forEach((a) => a.pause());
    for (const id of ["clock", "last-updated"]) {
      const el = document.getElementById(id);
      if (el) el.style.visibility = "hidden";
    }
    document.querySelectorAll<HTMLElement>(".cell-elapsed").forEach((el) => (el.style.visibility = "hidden"));
    document.querySelectorAll(".eta").forEach((el) => (el.textContent = ""));
    document.querySelectorAll<HTMLElement>("#watch-lastscan").forEach((el) => (el.style.visibility = "hidden"));
    // 版本文本归一化：基线不烙当前客户端版本（v0.2.x 每次 bump 字形都变，标题栏 health chip /
    // 侧边栏 foot-ver / 更新弹窗「当前 vX」都会漂）。只精确替换本版本的两种形态（v 前缀 + 裸值），
    // 更新角标「新版本 9.9.9」、弹窗「最新 v9.9.9」（mock feed 常量）等基线语义不受影响。
    const pairs: Array<[string, string]> = [["v" + curVer, "v0.0.0"], [curVer, "0.0.0"]];
    const walk = (n: Node): void => {
      if (n.nodeType === 3) {
        let t = n.nodeValue ?? "";
        for (const [from, to] of pairs) if (t.includes(from)) t = t.split(from).join(to);
        if (t !== (n.nodeValue ?? "")) n.nodeValue = t;
      } else if (n.childNodes.length) {
        n.childNodes.forEach(walk);
      }
    };
    document.body.childNodes.forEach(walk);
  }, CLIENT_VERSION);
}

export function shot(page: Page, name: string, opts?: { fullPage?: boolean; element?: string }) {
  const png = name.endsWith(".png") || name.endsWith(".webp") ? name : name + ".png";
  if (opts?.element) {
    return expect(page.locator(opts.element).first()).toHaveScreenshot(png, {
      maxDiffPixels: 0,
      animations: "disabled",
    });
  }
  return expect(page).toHaveScreenshot(png, {
    fullPage: opts?.fullPage ?? false,
    maxDiffPixels: 2000, // fullPage 整页截图在本机 Xvfb 下存在亚像素 AA 抖动（实测 ~800px 量级，集中于长文本行边缘；元素裁剪截图无此现象）——0.1% 容差下真实布局/配色回归仍会被捕获
    animations: "disabled",
  });
}

/** 页面上触发一个普通 toast（样式基线用，与 web 同款） */
export async function triggerToast(page: Page, msg: string, kind: "ok" | "err" | "" = "") {
  await page.evaluate(
    ({ msg, kind }) => {
      const box = document.createElement("div");
      box.className = "toast" + (kind ? " " + kind : "");
      const icon = kind === "ok" ? "✓" : kind === "err" ? "✗" : "●";
      box.innerHTML = `<span class="t-icon">${icon}</span><span>${msg}</span>`;
      document.getElementById("toasts")!.appendChild(box);
    },
    { msg, kind },
  );
}
