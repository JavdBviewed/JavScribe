// 单体化复检 P1-3：客户端写回命名/冲突跟随核心任务 DTO（lang_tag / output_mode / conflict）。
// 覆盖：ja_only → <片名>.ja.srt；已有目标时 rename 另存 / overwrite 覆盖 / skip 跳过；
//       下载按钮文件名同样跟随语言标签；导入 .srt 源文件不覆盖的单元测试见 writeback.test.mjs。
import { test, expect, goView, mockReset, mockSeed, waitForReady, mockJobs } from "./helpers";
import type { Page } from "@playwright/test";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";

const WB_KEY = "javweb_writeback_v1";

async function registerWriteBack(
  page: Page, engine: string, jobId: string, videoName: string, videoPath: string,
): Promise<void> {
  const key = `${engine}|${jobId}`;
  await page.evaluate(([k, info]) => {
    localStorage.setItem("javweb_writeback_v1", JSON.stringify({
      jobs: [[k, { info, at: Date.now() }]],
      forced: [k],
    }));
  }, [key, { engine, videoName, dirHandle: null, videoPath }]);
}

/** 种子 done 任务（带输出约定）+ 登记写回 + reload；返回任务行 locator 所需 jobId */
async function seedWriteBackCase(
  page: Page, request: import("@playwright/test").APIRequestContext,
  dir: string, videoName: string, conflict: string,
): Promise<string> {
  await mockReset(request);
  await mockSeed(request, {
    n: 1, status: "done", label: videoName,
    lang_tag: "ja", output_mode: "ja_only", conflict,
  });
  const jobs = await mockJobs(request);
  const jobId = String(jobs[0]?.id || "");
  expect(jobId).toBeTruthy();
  await registerWriteBack(page, "mock", jobId, videoName, join(dir, videoName));
  // 主进程快照有 3s TTL；同 id 的种子任务换 conflict 后必须强制刷新，避免读到上一轮缓存
  await page.evaluate(async () => { await (window as any).javDesktop.call("refreshEngines"); });
  await page.reload();
  await waitForReady(page);
  await goView(page, "jobs");
  return jobId;
}

test("写回命名跟随 ja_only：新建 .ja.srt，下载按钮同名", async ({ page, request }) => {
  const dir = mkdtempSync(join(tmpdir(), "javscribe-wb-ja-"));
  try {
    const video = "video-a.mp4";
    writeFileSync(join(dir, video), "x");
    await seedWriteBackCase(page, request, dir, video, "skip");
    const row = page.locator(".job-row", { has: page.locator(".fn", { hasText: video }) });
    await expect(row.locator(".pill.p-done")).toBeVisible({ timeout: 20_000 });
    // 种子的 file 是 /media/jav/seed-001.mp4（真实远端任务为 hash.opus，主名走 label），
    // 这里只断言语言后缀跟随任务 DTO；写回路径另在下方按真实视频名断言。
    await expect(row.locator("a.dl-btn[download]")).toHaveAttribute("download", /\.ja\.srt$/);
    const target = join(dir, "video-a.ja.srt");
    await expect.poll(() => existsSync(target), { timeout: 20_000 }).toBe(true);
    expect(readFileSync(target, "utf-8")).toContain("テスト字幕");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("写回冲突：rename 另存 (2)、overwrite 覆盖、skip 跳过", async ({ page, request }) => {
  for (const c of ["rename", "overwrite", "skip"] as const) {
    const dir = mkdtempSync(join(tmpdir(), `javscribe-wb-${c}-`));
    try {
      const video = "video-a.mp4";
      writeFileSync(join(dir, video), "x");
      const existing = join(dir, "video-a.ja.srt");
      writeFileSync(existing, "1\n00:00:00,000 --> 00:00:01,000\n旧字幕\n", "utf-8");
      await seedWriteBackCase(page, request, dir, video, c);
      const row = page.locator(".job-row", { has: page.locator(".fn", { hasText: video }) });
      await expect(row.locator(".pill.p-done")).toBeVisible({ timeout: 20_000 });
      if (c === "rename") {
        const renamed = join(dir, "video-a.ja (2).srt");
        await expect.poll(() => existsSync(renamed), { timeout: 20_000 }).toBe(true);
        expect(readFileSync(existing, "utf-8")).toContain("旧字幕");
        expect(readFileSync(renamed, "utf-8")).toContain("テスト字幕");
      } else if (c === "overwrite") {
        await expect.poll(() => readFileSync(existing, "utf-8"), { timeout: 20_000 }).not.toContain("旧字幕");
        expect(readFileSync(existing, "utf-8")).toContain("テスト字幕");
        expect(existsSync(join(dir, "video-a.ja (2).srt"))).toBe(false);
      } else {
        await expect.poll(
          () => page.evaluate(() => (window as unknown as { state: { writeBackJobs: Map<string, unknown> } }).state.writeBackJobs.size),
          { timeout: 20_000 },
        ).toBe(0);
        expect(readFileSync(existing, "utf-8")).toContain("旧字幕");
        expect(existsSync(join(dir, "video-a.ja (2).srt"))).toBe(false);
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  }
});
