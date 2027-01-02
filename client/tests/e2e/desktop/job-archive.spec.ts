// 完成任务行「···」归档菜单（桌面端）：导出中文 / 中日双语 / 日文原文，以及按当前设置仅重译。
// 导出走 main 的 download-srt + e2e env 后门 JAVSCRIBE_E2E_DOWNLOAD_DIR（跳过另存对话框直写目录）；
// 重译走 POST /jobs/<id>/archive/retranslate，mock 下一 tick 完成并记 retranslated 版本。
import { test, expect, goView, launchApp, waitForReady, mockSeed, mockJobs, MOCK } from "./helpers";
import { existsSync, mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

test("完成任务行 ··· 菜单：三种模式导出到保存目录", async ({ userData, request }) => {
  const dlDir = join(userData, "e2e-downloads");
  mkdirSync(dlDir, { recursive: true });
  await mockSeed(request, { n: 1, status: "done" });
  const app = await launchApp(userData, { JAVSCRIBE_E2E_DOWNLOAD_DIR: dlDir });
  try {
    const page = await app.firstWindow();
    await waitForReady(page);
    await goView(page, "jobs");
    const row = page.locator("#job-list .job-row").first();
    await expect(row).toBeVisible({ timeout: 20_000 });
    const more = row.locator(".job-more");
    await expect(more).toBeEnabled();
    await expect(more).toHaveText("···");

    await more.click();
    const menu = page.locator("#job-menu");
    await expect(menu).toBeVisible();
    await expect(menu.locator(".job-menu-item")).toHaveText([
      "导出中文", "导出中日双语", "导出日文原文", "按当前设置重译…",
    ]);

    // 导出中文
    await menu.locator('.job-menu-item[data-mode="zh"]').click();
    await expect.poll(() => existsSync(join(dlDir, "seed-001.zh.srt")), { timeout: 15_000 }).toBe(true);
    expect(readFileSync(join(dlDir, "seed-001.zh.srt"), "utf-8")).toContain("测试字幕 seed-001.mp4");

    // 导出中日双语
    await more.click();
    await menu.locator('.job-menu-item[data-mode="bilingual"]').click();
    await expect.poll(() => existsSync(join(dlDir, "seed-001.bilingual.srt")), { timeout: 15_000 }).toBe(true);
    const bi = readFileSync(join(dlDir, "seed-001.bilingual.srt"), "utf-8");
    expect(bi).toContain("テスト字幕 seed-001.mp4");
    expect(bi).toContain("测试字幕 seed-001.mp4");

    // 导出日文原文
    await more.click();
    await menu.locator('.job-menu-item[data-mode="ja_only"]').click();
    await expect.poll(() => existsSync(join(dlDir, "seed-001.ja.srt")), { timeout: 15_000 }).toBe(true);
    const ja = readFileSync(join(dlDir, "seed-001.ja.srt"), "utf-8");
    expect(ja).toContain("テスト字幕 seed-001.mp4");
    expect(ja).not.toContain("测试字幕");
  } finally {
    await app.close().catch(() => {});
  }
});

test("完成任务行 ··· 按当前设置重译（跳过识别，模拟）", async ({ page, request }) => {
  await mockSeed(request, { n: 1, status: "done" });
  await page.reload();
  await waitForReady(page);
  await goView(page, "jobs");
  const row = page.locator("#job-list .job-row").first();
  await expect(row).toBeVisible({ timeout: 20_000 });
  const jobs = await mockJobs(request);
  const jobId = jobs[0].id as string;

  await row.locator(".job-more").click();
  const menu = page.locator("#job-menu");
  await expect(menu).toBeVisible();
  const dialog: string[] = [];
  page.once("dialog", (d) => { dialog.push(d.message()); d.accept(); });
  await menu.locator('.job-menu-item[data-act="retranslate"]').click();
  await expect.poll(() => dialog.length, { timeout: 10_000 }).toBe(1);
  expect(dialog[0]).toContain("跳过识别");
  expect(dialog[0]).toContain("按当前设置重译");

  await expect(page.locator("#toasts .toast.ok", { hasText: "已开始重译" })).toBeVisible({ timeout: 15_000 });
  await expect.poll(async () => {
    const j = await (await request.get(`${MOCK}/jobs/${encodeURIComponent(jobId)}`)).json();
    return j?.files?.[0]?.retranslated ?? 0;
  }, { timeout: 20_000 }).toBe(1);
  await expect(row.locator(".pill")).toHaveText("完成", { timeout: 20_000 });
});

test("完成任务行 ··· 在无归档时禁用并说明", async ({ userData, request }) => {
  await mockSeed(request, { n: 1, status: "done", no_archive: true });
  const app = await launchApp(userData);
  try {
    const page = await app.firstWindow();
    await waitForReady(page);
    await goView(page, "jobs");
    const row = page.locator("#job-list .job-row").first();
    await expect(row).toBeVisible({ timeout: 20_000 });
    const more = row.locator(".job-more");
    await expect(more).toBeDisabled();
    await expect(more).toHaveAttribute("title", /没有可导出的归档/);
  } finally {
    await app.close().catch(() => {});
  }
});
