// 本地核心集成 e2e（仅 desktop 形态；CI 冒烟不含此文件，本地全量回归跑）
//   A 检测 + 自动拉起：env JAVSCRIBE_LOCAL_SERVE_CMD 指向 wrapper（node → mock-serve，
//     与真实 exe 同款 `--port N` 调用约定），客户端 detached 拉起 → health 就绪 →
//     登记「本地核心」引擎卡 + 状态行运行中
//   B 未检测：dev 态 exe 同目录无服务程序 → 提示文案可见、不拉起、端口无监听
//   C 已在线旧服务：端口已有旧实例 → 握手不匹配，不复用，改用随机端口拉起自己的核心
//   D 已有同应用但版本/令牌不匹配：握手校验失败，拒绝复用，改用随机端口自启
import { test as base, expect, _electron as electron } from "@playwright/test";
import { spawn, execFileSync } from "node:child_process";
import { appendFileSync, chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { DIST, MOCK, MOCK_KEY, assertDistBuilt, ensureFixtures, goView, mockReset } from "./helpers";

const MOCK_SERVE = fileURLToPath(new URL("../mock-serve.mjs", import.meta.url));
const PORT_A = 8395; // A：由客户端拉起
const PORT_B = 8396; // B：未检测（端口应无监听）
const PORT_C = 8397; // C：预启动实例，验证不重复拉起

function killPort(port: number): void {
  try {
    const pids = execFileSync("lsof", ["-ti", `tcp:${port}`, "-sTCP:LISTEN"], { encoding: "utf-8" })
      .trim().split("\n").filter(Boolean);
    for (const p of pids) process.kill(Number(p), "SIGKILL");
  } catch { /* 端口无进程 / 无 lsof：忽略 */ }
}

/** Shebang wrapper：客户端 spawn(cmd, ["--port", N]) → node 执行 mock-serve.mjs
 *  envFile 传入时，启动前把核心收到的 JAVSCRIBE_FFMPEG* / JAVSCRIBE_SERVE_LOG 落盘供断言 */
function makeWrapper(countFile: string, envFile?: string): string {
  const p = join(tmpdir(), `ls-mock-${process.pid}-${Date.now()}-${Math.floor(Math.random() * 1e6)}.cjs`);
  const capture = envFile
    ? `require("node:fs").writeFileSync(${JSON.stringify(envFile)}, JSON.stringify({` +
      ` JAVSCRIBE_FFMPEG: process.env.JAVSCRIBE_FFMPEG || "",` +
      ` JAVSCRIBE_FFMPEG_DIR: process.env.JAVSCRIBE_FFMPEG_DIR || "",` +
      ` JAVSCRIBE_SERVE_LOG: process.env.JAVSCRIBE_SERVE_LOG || "" }));\n`
    : "";
  writeFileSync(
    p,
    `#!/usr/bin/env node\nprocess.env.MOCK_COUNT_FILE = ${JSON.stringify(countFile)};\n${capture}import(${JSON.stringify(pathToFileURL(MOCK_SERVE).href)});\n`,
    "utf-8",
  );
  chmodSync(p, 0o755);
  return p;
}

function countLines(file: string): number {
  try {
    return readFileSync(file, "utf-8").trim().split("\n").filter(Boolean).length;
  } catch {
    return 0;
  }
}

const test = base.extend<{ userData: string }>({
  userData: async ({ request }, use) => {
    assertDistBuilt();
    ensureFixtures();
    await mockReset(request);
    const dir = mkdtempSync(join(tmpdir(), "javscribe-ls-"));
    writeFileSync(
      join(dir, "engines.json"),
      JSON.stringify({ engines: [{ name: "mock", url: MOCK, api_key: MOCK_KEY }] }, null, 1),
      "utf-8",
    );
    await use(dir);
    rmSync(dir, { recursive: true, force: true });
  },
});

async function launchLS(userData: string, extraEnv: Record<string, string>) {
  return electron.launch({
    args: [DIST, "--no-sandbox"],
    env: {
      ...process.env,
      JAVSCRIBE_CLIENT_USERDATA: userData,
      JAVSCRIBE_ENGINES: `mock=${MOCK}`,
      JAVSCRIBE_CLIENT_FRAMELESS: "1",
      ...extraEnv,
    },
  });
}

/** 等 state.engines 里「本地核心」上线（health 就绪后引擎卡才出现） */
async function waitForLocalEngine(page: import("@playwright/test").Page, name = "本地核心") {
  await page.waitForFunction(
    (n) => {
      try {
        const s = (window as unknown as { state?: { engines?: Array<{ name: string; online: boolean }> } }).state;
        return !!s && Array.isArray(s.engines) && s.engines.some((e) => e.name === n && e.online === true);
      } catch {
        return false;
      }
    },
    name,
    { timeout: 30_000 },
  );
}

test("A 检测 + 自动拉起：本地核心运行中并登记在线", async ({ userData }, testInfo) => {
  const countFile = join(tmpdir(), `ls-count-${testInfo.workerIndex}-${Date.now()}.txt`);
  const envFile = join(tmpdir(), `ls-env-${testInfo.workerIndex}-${Date.now()}.json`);
  // 假 ffmpeg：只为验证主进程把解析结果原样传给核心（本用例不真的提取）
  const fakeFf = join(tmpdir(), `ls-ffmpeg-${testInfo.workerIndex}-${Date.now()}`);
  writeFileSync(fakeFf, "", "utf-8");
  const wrapper = makeWrapper(countFile, envFile);
  const app = await launchLS(userData, {
    JAVSCRIBE_LOCAL_SERVE_CMD: wrapper,
    JAVSCRIBE_LOCAL_SERVE_PORT: String(PORT_A),
    JAVSCRIBE_FFMPEG: fakeFf,
  });
  try {
    const page = await app.firstWindow();
    await page.waitForFunction(() => {
      const s = (window as unknown as { state?: { engines?: Array<{ name: string; online?: boolean }> } }).state;
      return !!s && (s.engines || []).some((e) => e.name === "本地核心" && e.online);
    }, null, { timeout: 30_000 });
    const ls = await page.evaluate(async () => {
      return await (window as unknown as {
        javDesktop: { localServe: { state(): Promise<{ running: boolean; port: number; url: string }> } };
      }).javDesktop.localServe.state();
    });
    expect(ls.running).toBe(true);
    expect(ls.port).toBe(PORT_A);
    expect(ls.url).toBe(`http://127.0.0.1:${PORT_A}`);
    // 无令牌直连本机核心必须被拒绝（main 进程带令牌访问，渲染层/外部网页拿不到令牌）
    const denied = await page.request.get(`http://127.0.0.1:${PORT_A}/health`);
    expect(denied.status()).toBe(401);
    const deniedJobs = await page.request.get(`http://127.0.0.1:${PORT_A}/jobs`);
    expect(deniedJobs.status()).toBe(401);
    const wrong = await page.request.get(`http://127.0.0.1:${PORT_A}/health`, {
      headers: { "X-JavScribe-Token": "wrong-token" },
    });
    expect(wrong.status()).toBe(401);
    expect(countLines(countFile)).toBe(1);
    // 拉起核心时显式传 ffmpeg 位置与统一日志路径
    const env = JSON.parse(readFileSync(envFile, "utf-8")) as Record<string, string>;
    expect(env.JAVSCRIBE_FFMPEG).toBe(fakeFf);
    expect(env.JAVSCRIBE_FFMPEG_DIR).toBe(dirname(fakeFf));
    const serveLog = join(userData, "local-serve.log");
    expect(env.JAVSCRIBE_SERVE_LOG).toBe(serveLog);
    // 核心写到 JAVSCRIBE_SERVE_LOG 的内容，主进程日志中心按同一路径读得到
    const marker = `serve-log-marker-${Date.now()}`;
    appendFileSync(serveLog, `${marker}\n`, "utf-8");
    const tail = await page.evaluate(async () =>
      await (window as unknown as {
        javDesktop: { logs: { tail(p: Record<string, unknown>): Promise<{ lines: string[]; serveLogPath: string | null }> } };
      }).javDesktop.logs.tail({ source: "serve" }));
    expect(tail.serveLogPath).toBe(serveLog);
    expect(tail.lines.join("\n")).toContain(marker);
  } finally {
    await app.close().catch(() => {});
    killPort(PORT_A);
    for (const f of [wrapper, envFile, fakeFf]) {
      try { rmSync(f, { force: true }); } catch { /* 忽略 */ }
    }
  }
});

test("B 未检测：不拉起、端口无监听", async ({ userData }) => {
  const app = await launchLS(userData, {
    // dev 态 process.execPath 是 electron 二进制，同目录无本地核心 → 未检测
    JAVSCRIBE_LOCAL_SERVE_PORT: String(PORT_B),
  });
  try {
    const page = await app.firstWindow();
    await page.waitForFunction(() => {
      const s = (window as unknown as { state?: { engines?: unknown[] } }).state;
      return !!s && Array.isArray(s.engines) && s.engines.length > 0;
    }, null, { timeout: 20_000 });
    await page.waitForTimeout(800);
    const hasLocal = await page.evaluate(() => {
      const s = (window as unknown as { state?: { engines?: Array<{ name: string }> } }).state;
      return (s?.engines || []).some((e) => e.name === "本地核心");
    });
    expect(hasLocal).toBe(false);
    const r = await page.request.get(`http://127.0.0.1:${PORT_B}/health`).catch(() => null);
    expect(r === null || !r.ok()).toBeTruthy();
  } finally {
    await app.close().catch(() => {});
  }
});

test("C 已在线旧服务：握手不匹配不复用，改用随机端口拉起自己的核心", async ({ userData }, testInfo) => {
  const countFile = join(tmpdir(), `ls-count-${testInfo.workerIndex}-${Date.now()}.txt`);
  const wrapper = makeWrapper(countFile);
  const pre = spawn(process.execPath, [MOCK_SERVE, "--port", String(PORT_C)], {
    env: { ...process.env, MOCK_COUNT_FILE: countFile },
    stdio: "ignore",
  });
  pre.unref();
  await new Promise<void>((resolve, reject) => {
    const t0 = Date.now();
    const poll = async () => {
      try {
        const r = await fetch(`http://127.0.0.1:${PORT_C}/health`);
        if (r.ok) return resolve();
      } catch { /* 未就绪 */ }
      if (Date.now() - t0 > 10_000) return reject(new Error("预启动 mock 未就绪"));
      setTimeout(poll, 100);
    };
    void poll();
  });
  const app = await launchLS(userData, {
    JAVSCRIBE_LOCAL_SERVE_CMD: wrapper,
    JAVSCRIBE_LOCAL_SERVE_PORT: String(PORT_C),
  });
  let localPort = 0;
  try {
    const page = await app.firstWindow();
    await waitForLocalEngine(page);
    const ls = await page.evaluate(async () => {
      return await (window as unknown as {
        javDesktop: { localServe: { state(): Promise<{ running: boolean; port: number; url: string }> } };
      }).javDesktop.localServe.state();
    });
    localPort = ls.port;
    expect(ls.running).toBe(true);
    expect(ls.port).not.toBe(PORT_C); // 不复用旧端口实例
    expect(ls.port).toBeGreaterThan(0);
    // 预启动的旧 mock（没有 /local/identity 握手端点）+ 客户端新拉起的核心 = 2 行
    expect(countLines(countFile)).toBe(2);
    const oldIdentity = await page.request.get(`http://127.0.0.1:${PORT_C}/local/identity`);
    expect(oldIdentity.status()).toBe(404);
    // 旧服务保持原样（未被客户端复用/改写/杀掉）
    const oldHealth = await page.request.get(`http://127.0.0.1:${PORT_C}/health`);
    expect(oldHealth.ok()).toBe(true);
  } finally {
    await app.close().catch(() => {});
    killPort(PORT_C);
    if (localPort) killPort(localPort);
    try { pre.kill("SIGKILL"); } catch { /* 已退出 */ }
  }
});

test("D 已有同应用但版本/令牌不匹配：握手校验失败，改用随机端口自启", async ({ userData }, testInfo) => {
  const countFile = join(tmpdir(), `ls-count-${testInfo.workerIndex}-${Date.now()}.txt`);
  const wrapper = makeWrapper(countFile);
  const OLD_TOKEN = "old-core-token";
  const pre = spawn(process.execPath, [MOCK_SERVE, "--port", String(8398)], {
    env: {
      ...process.env,
      MOCK_COUNT_FILE: countFile,
      JAVSCRIBE_LOCAL_TOKEN: OLD_TOKEN,
      JAVSCRIBE_CLIENT_VERSION: "0.0.1",
    },
    stdio: "ignore",
  });
  pre.unref();
  try {
    await new Promise<void>((resolve, reject) => {
      const t0 = Date.now();
      const poll = async () => {
        try {
          const r = await fetch("http://127.0.0.1:8398/health", { headers: { "X-JavScribe-Token": OLD_TOKEN } });
          if (r.ok) return resolve();
        } catch { /* 未就绪 */ }
        if (Date.now() - t0 > 10_000) return reject(new Error("预启动 mock 未就绪"));
        setTimeout(poll, 100);
      };
      void poll();
    });
    const app = await launchLS(userData, {
      JAVSCRIBE_LOCAL_SERVE_CMD: wrapper,
      JAVSCRIBE_LOCAL_SERVE_PORT: "8398",
    });
    let localPort = 0;
    try {
      const page = await app.firstWindow();
      await waitForLocalEngine(page);
      const ls = await page.evaluate(async () => {
        return await (window as unknown as {
          javDesktop: { localServe: { state(): Promise<{ running: boolean; port: number }> } };
        }).javDesktop.localServe.state();
      });
      localPort = ls.port;
      expect(ls.running).toBe(true);
      expect(ls.port).not.toBe(8398);
      expect(countLines(countFile)).toBe(2);
    } finally {
      await app.close().catch(() => {});
      killPort(8398);
      if (localPort) killPort(localPort);
      try { pre.kill("SIGKILL"); } catch { /* 已退出 */ }
    }
  } finally {
    try { pre.kill("SIGKILL"); } catch { /* 已退出 */ }
  }
});
