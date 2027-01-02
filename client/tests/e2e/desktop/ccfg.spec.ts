// 设置 tab（桌面形态）：六个分类子页签（模型 / 字幕与翻译 / 文件与监听 / 任务与性能 / 存储与清理 / 更新与日志）
// 模型页接供应商接口；各页签表单独立保存；client-config.json / settings.json / watch.json 分文件持久化。
import { test, expect, goView, relaunch, MOCK, MOCK_KEY } from "./helpers";
import { readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

function tab(page: import("@playwright/test").Page, key: string) {
  return page.locator(`#sec-ccfg .cc-subtabs .cfg-tab[data-cctab="${key}"]`);
}

test("设置页：六个分类子页签 + 各页签内容 + 模型供应商入口", async ({ page }) => {
  await goView(page, "ccfg");
  await expect(page.locator("#sec-ccfg h2")).toHaveText("设置");
  expect(await page.locator("#sec-ccfg .cc-subtabs .cfg-tab").evaluateAll((els) => els.map((e) => e.textContent)))
    .toEqual(["模型", "字幕与翻译", "文件与监听", "任务与性能", "存储与清理", "更新与日志"]);
  await expect(tab(page, "model")).toHaveClass(/on/);
  await expect(page.locator("#model-provider-add")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#model-roles-edit")).toBeVisible();

  await tab(page, "subtitle").click();
  await expect(page.locator("#cfg-subtitle-output_mode")).toBeVisible();
  await expect(page.locator("#cfg-subtitle-show_speaker")).toBeVisible();
  await expect(page.locator("#cfg-subtitle-lang_tag")).toBeHidden();
  await page.locator('#sec-ccfg details.cfg-advanced summary').first().click();
  await expect(page.locator("#cfg-subtitle-lang_tag")).toBeVisible();
  await expect(page.locator("#cfg-translate-target_lang")).toBeVisible();
  // 翻译接口兼容项收在高级设置：严格 JSON Schema 开关 / 每批条数
  await expect(page.locator("#cfg-translate-openai-json_schema")).toBeVisible();
  await expect(page.locator("#cfg-translate-openai-json_schema")).toBeChecked();
  await expect(page.locator("#cfg-translate-openai-batch_size")).toBeVisible();
  await expect(page.locator("#cfg-translate-openai-batch_size")).toHaveValue("40");

  await tab(page, "files").click();
  await expect(page.locator("#cc-scan-exts")).toBeVisible();
  await expect(page.locator("#cc-watch-add-pick")).toBeVisible();
  await expect(page.locator("#cc-watch-rows")).toBeVisible();

  await tab(page, "perf").click();
  await expect(page.locator("#ccfg-extract_workers")).toHaveAttribute("min", "1");
  await expect(page.locator("#ccfg-extract_workers")).toHaveAttribute("max", "8");
  await expect(page.locator("#ccfg-queue_cap")).toHaveAttribute("min", "1");
  await expect(page.locator("#ccfg-queue_cap")).toHaveAttribute("max", "16");
  await expect(page.locator("#cfg-transcribe-chunk_target_s")).toBeVisible();
  await expect(page.locator("#cfg-transcribe-audio_format")).toHaveAttribute("value", "wav");
  expect(await page.locator('.cfg-row[data-path="transcribe.audio_format"] .cfg-seg button')
    .evaluateAll((els) => els.map((e) => e.textContent))).toEqual(["WAV", "FLAC", "MP3", "opus"]);
  await expect(page.locator("#cfg-transcribe-concurrency")).toBeVisible();
  await expect(page.locator("#cfg-transcribe-concurrency")).toHaveAttribute("min", "1");
  await expect(page.locator("#cfg-transcribe-timeout_s")).toBeVisible();

  await tab(page, "storage").click();
  await expect(page.locator("#cfg-storage-retention_days")).toBeVisible();
  await expect(page.locator("#cfg-translate-cache_enabled")).toBeVisible();
  await expect(page.locator("#storage-usage")).toContainText("日语识别缓存", { timeout: 10_000 });
  for (const label of ["中文翻译缓存", "任务归档", "临时与日志"]) {
    await expect(page.locator("#storage-usage")).toContainText(label);
  }
  await expect(page.locator("#storage-usage")).toContainText("12.4 GB");
  await expect(page.locator("#storage-clean-cache")).toBeVisible();
  await expect(page.locator("#storage-clean-history")).toBeVisible();
  await expect(page.locator("#storage-open-archive")).toBeVisible();

  await tab(page, "update").click();
  await expect(page.locator("#cc-up-enabled")).toBeVisible();
  await expect(page.locator("#cc-up-mirror")).toBeVisible();
  await expect(page.locator("#cc-up-proxy")).toBeVisible();
  await expect(page.locator("#cc-open-logs")).toBeVisible();
});

test("字幕与翻译：翻译风格与术语表收进摘要行 + 编辑弹窗（保存 / 取消）", async ({ page, request }) => {
  const readConfig = async (): Promise<Record<string, unknown>> => {
    const r = await request.get(`${MOCK}/config`, { headers: { "x-api-key": MOCK_KEY } });
    expect(r.ok()).toBe(true);
    const body = (await r.json()) as { items: Array<{ path: string; value: unknown }> };
    return Object.fromEntries(body.items.map((it) => [it.path, it.value]));
  };
  await goView(page, "ccfg");
  await tab(page, "subtitle").click();

  // 主表单不再平铺 4 个字段：摘要行 + 编辑按钮；其余字段仍在
  const summary = page.locator("#cc-translate-summary");
  await expect(summary).toBeVisible({ timeout: 10_000 });
  await expect(summary).toContainText("风格未设置");
  await expect(summary).toContainText("术语 0 条");
  await expect(summary).toContainText("默认译词未设置");
  await expect(page.locator("#cc-translate-edit")).toBeVisible();
  await expect(page.locator("#cfg-translate-style")).toBeHidden();
  await expect(page.locator("#cfg-translate-glossary")).toBeHidden();
  await expect(page.locator("#cfg-translate-term_male")).toBeHidden();
  await expect(page.locator("#cfg-translate-term_female")).toBeHidden();
  await expect(page.locator("#cfg-subtitle-output_mode")).toBeVisible();
  await expect(page.locator("#cfg-translate-target_lang")).toBeVisible();

  // 打开弹窗 → 编辑后取消：不写入 config，摘要不变
  await page.click("#cc-translate-edit");
  await expect(page.locator("#modal-backdrop")).toBeVisible();
  await expect(page.locator("#modal-title")).toHaveText("翻译风格与日→中术语表");
  await expect(page.locator("#translate-modal-style")).toBeVisible();
  await expect(page.locator("#translate-modal-glossary")).toBeVisible();
  await expect(page.locator("#translate-modal-term-male")).toBeVisible();
  await expect(page.locator("#translate-modal-term-female")).toBeVisible();
  await page.fill("#translate-modal-style", "口语化");
  await page.fill("#translate-modal-glossary", "おっぱい-胸部\nちんぽ-阴茎");
  await page.fill("#translate-modal-term-male", "阴茎");
  await page.fill("#translate-modal-term-female", "胸部");
  await page.click("#translate-cancel");
  await expect(page.locator("#modal-backdrop")).toBeHidden();
  await expect(summary).toContainText("风格未设置");
  await expect(summary).toContainText("术语 0 条");
  const afterCancel = await readConfig();
  expect(afterCancel["translate.style"]).toBe("");
  expect(afterCancel["translate.glossary"]).toBe("");
  expect(afterCancel["translate.term_male"]).toBe("");
  expect(afterCancel["translate.term_female"]).toBe("");

  // 再开 → 保存：写入 config、刷新摘要，且不残留脏标记
  await page.click("#cc-translate-edit");
  await expect(page.locator("#translate-modal-style")).toHaveValue("");
  await page.fill("#translate-modal-style", "口语化，保留语气");
  await page.fill("#translate-modal-glossary", "おっぱい-胸部\nちんぽ-阴茎");
  await page.fill("#translate-modal-term-male", "阴茎");
  await page.fill("#translate-modal-term-female", "胸部");
  await page.click("#translate-save");
  await expect(page.locator("#modal-backdrop")).toBeHidden();
  await expect(summary).toContainText("风格：口语化，保留语气");
  await expect(summary).toContainText("术语 2 条");
  await expect(summary).toContainText("默认译词已设置（男、女）");
  await expect(page.locator('[data-cfg-pane="subtitle"] [data-dirty="subtitle"]')).toHaveText("无改动");
  await expect(page.locator('#sec-ccfg [data-cfg-pane="subtitle"] .cfg-row.dirty')).toHaveCount(0);
  const afterSave = await readConfig();
  expect(afterSave["translate.style"]).toBe("口语化，保留语气");
  expect(afterSave["translate.glossary"]).toBe("おっぱい-胸部\nちんぽ-阴茎");
  expect(afterSave["translate.term_male"]).toBe("阴茎");
  expect(afterSave["translate.term_female"]).toBe("胸部");
  await expect(page.locator("#cfg-translate-style")).toHaveValue("口语化，保留语气");

  // 离开再进入设置页：摘要来自已落盘配置
  await page.click('#nav .view-tab[data-view="dispatch"]');
  await goView(page, "ccfg");
  await tab(page, "subtitle").click();
  await expect(page.locator("#cc-translate-summary")).toContainText("术语 2 条", { timeout: 10_000 });
  await expect(page.locator("#cc-translate-summary")).toContainText("默认译词已设置（男、女）");
});

test("字幕与翻译：高级设置暴露翻译接口兼容项（JSON Schema 开关 / 每批条数）并可保存", async ({ page, request }) => {
  const readConfig = async (): Promise<Record<string, unknown>> => {
    const r = await request.get(`${MOCK}/config`, { headers: { "x-api-key": MOCK_KEY } });
    expect(r.ok()).toBe(true);
    const body = (await r.json()) as { items: Array<{ path: string; value: unknown }> };
    return Object.fromEntries(body.items.map((it) => [it.path, it.value]));
  };
  await goView(page, "ccfg");
  await tab(page, "subtitle").click();
  await expect(page.locator("#cfg-translate-target_lang")).toBeVisible({ timeout: 10_000 });
  // 默认收在高级设置里
  await expect(page.locator("#cfg-translate-openai-json_schema")).toBeHidden();
  await expect(page.locator("#cfg-translate-openai-batch_size")).toBeHidden();
  await page.locator('#sec-ccfg [data-cfg-pane="subtitle"] details.cfg-advanced summary').click();
  const schema = page.locator("#cfg-translate-openai-json_schema");
  const batch = page.locator("#cfg-translate-openai-batch_size");
  await expect(schema).toBeVisible();
  await expect(schema).toBeChecked();
  await expect(batch).toBeVisible();
  await expect(batch).toHaveValue("40");
  await schema.uncheck();
  await batch.fill("60");
  await expect(page.locator('#sec-ccfg [data-cfg-pane="subtitle"] .cfg-row.dirty')).toHaveCount(2);
  await page.click('[data-cfg-pane="subtitle"] button.cfg-pane-save');
  await expect(page.locator("#toasts .toast.ok", { hasText: "设置已保存" })).toBeVisible({ timeout: 10_000 });
  const saved = await readConfig();
  expect(saved["translate.openai.json_schema"]).toBe(false);
  expect(saved["translate.openai.batch_size"]).toBe(60);
  // 还原 mock 配置，避免影响后续用例
  await request.put(`${MOCK}/config`, {
    headers: { "x-api-key": MOCK_KEY },
    data: { values: { "translate.openai.json_schema": true, "translate.openai.batch_size": 40 } },
  });
});

test("存储与清理：清理缓存 / 清理历史需确认，完成后占用刷新，打开归档目录走桌面桥", async ({ page }) => {
  await goView(page, "ccfg");
  await tab(page, "storage").click();
  await expect(page.locator("#storage-usage")).toContainText("12.4 GB", { timeout: 10_000 });

  // 取消确认 → 不清理
  await page.evaluate(() => {
    (window as unknown as { __confirms?: string[] }).__confirms = [];
    window.confirm = (msg?: string) => {
      (window as unknown as { __confirms: string[] }).__confirms.push(String(msg || ""));
      return false;
    };
  });
  await page.click("#storage-clean-cache");
  let msgs = await page.evaluate(() => (window as unknown as { __confirms: string[] }).__confirms);
  expect(msgs[0]).toContain("清理日语识别缓存");
  await expect(page.locator('#storage-usage [data-storage-key="asr_cache"] .storage-usage-v')).toHaveText("12.4 GB");

  // 确认 → 清理缓存（识别 + 翻译），占用刷新为 0
  await page.evaluate(() => { window.confirm = () => true; });
  await page.click("#storage-clean-cache");
  await expect(page.locator("#toasts .toast.ok", { hasText: "已清理缓存" })).toBeVisible({ timeout: 10_000 });
  await expect(page.locator('#storage-usage [data-storage-key="asr_cache"] .storage-usage-v')).toHaveText("0 B");
  await expect(page.locator('#storage-usage [data-storage-key="translation_cache"] .storage-usage-v')).toHaveText("0 B");
  await expect(page.locator('#storage-usage [data-storage-key="archive"] .storage-usage-v')).toHaveText("18.6 GB");

  // 清理历史（归档 + 临时与日志）
  await page.evaluate(() => {
    (window as unknown as { __confirms: string[] }).__confirms = [];
    window.confirm = (msg?: string) => {
      (window as unknown as { __confirms: string[] }).__confirms.push(String(msg || ""));
      return true;
    };
  });
  await page.click("#storage-clean-history");
  msgs = await page.evaluate(() => (window as unknown as { __confirms: string[] }).__confirms);
  expect(msgs[0]).toContain("清理任务归档");
  await expect(page.locator("#toasts .toast.ok", { hasText: "已清理历史" })).toBeVisible({ timeout: 10_000 });
  await expect(page.locator('#storage-usage [data-storage-key="archive"] .storage-usage-v')).toHaveText("0 B");
  await expect(page.locator('#storage-usage [data-storage-key="temp"] .storage-usage-v')).toHaveText("0 B");

  // 打开归档目录：e2e 捕获 shell.openPath 收到的目录
  await page.click("#storage-open-archive");
  await expect(page.locator("#toasts .toast.ok", { hasText: "已打开归档目录" })).toBeVisible({ timeout: 10_000 });
  const opened = await page.evaluate(async () => {
    const r = await (window as unknown as {
      javDesktop: { call(m: string, a?: string[]): Promise<{ ok: boolean; data?: unknown }> };
    }).javDesktop.call("openedPaths", []);
    return r.data;
  });
  expect(opened).toContain(tmpdir());
});

test("任务与性能：改并发保存 → client-config.json 落盘 → 重启后仍在", async ({ app, userData, page }) => {
  await goView(page, "ccfg");
  await tab(page, "perf").click();
  await expect(page.locator("#ccfg-extract_workers")).toBeVisible({ timeout: 10_000 });
  await page.locator("#ccfg-extract_workers").fill("5");
  await page.locator("#ccfg-queue_cap").fill("7");
  await page.click("#ccfg-save");
  await expect(page.locator("#toasts .toast.ok", { hasText: "本机设置已保存" })).toBeVisible({ timeout: 10_000 });
  const cfgFile = join(userData, "client-config.json");
  expect(existsSync(cfgFile)).toBe(true);
  expect(JSON.parse(readFileSync(cfgFile, "utf-8"))).toMatchObject({ extract_workers: 5, queue_cap: 7 });
  await app.close();
  const r = await relaunch(userData);
  try {
    await goView(r.page, "ccfg");
    await tab(r.page, "perf").click();
    await expect(r.page.locator("#ccfg-extract_workers")).toHaveValue("5", { timeout: 10_000 });
    await expect(r.page.locator("#ccfg-queue_cap")).toHaveValue("7");
  } finally {
    await r.app.close().catch(() => {});
  }
});

test("任务与性能：上传音频格式分段控件标脏并可保存", async ({ page, request }) => {
  await goView(page, "ccfg");
  await tab(page, "perf").click();
  const seg = page.locator('.cfg-row[data-path="transcribe.audio_format"] .cfg-seg');
  await expect(seg.locator("button")).toHaveCount(4, { timeout: 10_000 });
  await seg.locator("button", { hasText: "FLAC" }).click();
  await expect(seg.locator("button", { hasText: "FLAC" })).toHaveClass(/on/);
  await expect(page.locator('#sec-ccfg [data-cfg-pane="perf"] .cfg-row.dirty')).toHaveCount(1);
  await expect(page.locator('#sec-ccfg [data-dirty="perf"]')).toHaveText("有 1 项未保存");
  await page.click('[data-cfg-pane="perf"] button.cfg-pane-save');
  await expect(page.locator("#toasts .toast.ok", { hasText: "设置已保存" })).toBeVisible({ timeout: 10_000 });
  const api = { "X-Api-Key": "mock-key-123" };
  const r = await request.get(`${MOCK}/config`, { headers: api });
  const body = (await r.json()) as { items: Array<{ path: string; value: unknown }> };
  const items = Object.fromEntries(body.items.map((i) => [i.path, i]));
  expect(items["transcribe.audio_format"].value).toBe("flac");
  // 还原 mock 配置，避免影响后续用例
  await request.put(`${MOCK}/config`, {
    headers: api, data: { values: { "transcribe.audio_format": "wav" } },
  });
});

test("模型页：添加供应商 → 测试连接 → 分配转写/翻译用途", async ({ page }) => {
  await goView(page, "ccfg");
  await expect(page.locator("#model-provider-add")).toBeVisible({ timeout: 10_000 });
  await page.click("#model-provider-add");
  await page.fill("#prov-name", "家庭中转");
  await page.fill("#prov-url", "http://192.168.0.157:8000/v1");
  await page.fill("#prov-key", "secret-key");
  await page.click("#prov-test-btn");
  await expect(page.locator("#prov-test-result")).toContainText("连接正常", { timeout: 10_000 });
  await page.click("#prov-save");
  await expect(page.locator(".prov-card", { hasText: "家庭中转" })).toBeVisible({ timeout: 10_000 });

  // 卡片上的测试连接
  await page.locator('button[data-prov-act="test"]').first().click();
  await expect(page.locator(".prov-status").first()).toContainText("连接正常", { timeout: 10_000 });

  // 分配用途
  await page.click("#model-roles-edit");
  await page.selectOption("#role-provider-transcription", { index: 1 });
  await page.fill("#role-model-transcription", "MOSS-Transcribe");
  await page.click("#role-test-transcription");
  await expect(page.locator("#role-test-result")).toContainText("识别成功", { timeout: 10_000 });
  await expect(page.locator("#role-test-result")).toContainText("こんにちは");
  await page.selectOption("#role-provider-translation", { index: 1 });
  await page.fill("#role-model-translation", "Qwen4-35B-A3B-Uncensored");
  await page.click("#role-test-translation");
  await expect(page.locator("#role-test-translation-result")).toContainText("翻译成功", { timeout: 10_000 });
  await page.click("#roles-save");
  await expect(page.locator(".model-role").nth(0)).toContainText("MOSS-Transcribe", { timeout: 10_000 });
  await expect(page.locator(".model-role").nth(1)).toContainText("Qwen4-35B-A3B-Uncensored");
});

test("设置页：未保存改动保护（切视图确认，取消留在原地）", async ({ page }) => {
  await goView(page, "ccfg");
  await tab(page, "subtitle").click();
  await expect(page.locator("#cfg-translate-target_lang")).toBeVisible({ timeout: 10_000 });
  await page.locator("#cfg-translate-target_lang").fill("繁體中文");
  await expect(page.locator('#sec-ccfg [data-cfg-pane="subtitle"] .cfg-row.dirty')).toHaveCount(1);
  // Electron 的 window.confirm 不走 Playwright dialog，这里直接替换页面函数捕获文案
  await page.evaluate(() => {
    (window as unknown as { __confirms?: string[] }).__confirms = [];
    window.confirm = (msg?: string) => {
      (window as unknown as { __confirms: string[] }).__confirms.push(String(msg || ""));
      return false;
    };
  });
  await page.click('#nav .view-tab[data-view="dispatch"]');
  const msgs = await page.evaluate(() => (window as unknown as { __confirms: string[] }).__confirms);
  expect(msgs[0]).toContain("未保存");
  await expect(page.locator("#sec-ccfg")).toHaveClass(/view-on/);
  await page.evaluate(() => { window.confirm = () => true; });
  await page.click('#nav .view-tab[data-view="dispatch"]');
  await expect(page.locator("#sec-dispatch")).toHaveClass(/view-on/);
});

test("文件与监听：扫描卡改动只标脏对应行", async ({ page }) => {
  await goView(page, "ccfg");
  await tab(page, "files").click();
  await expect(page.locator("#cc-scan-exts")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#cc-scan-dirty")).toHaveText("无改动");
  await page.locator("#cc-scan-exts").fill("mp4,mkv");
  await expect(page.locator("#cc-scan-dirty")).toHaveText("有 1 项未保存");
  expect(await page.locator("#sec-ccfg .cc-card[data-sec=ccfg-scan] .ccfg-row.dirty").count()).toBe(1);
});

test("更新与日志：更新卡保存 + 打开日志后返回设置", async ({ page }) => {
  await goView(page, "ccfg");
  await tab(page, "update").click();
  await expect(page.locator("#cc-up-mirror")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#cc-up-dirty")).toHaveText("无改动");
  await page.locator("#cc-up-mirror").fill("https://mirror.example.com/");
  await expect(page.locator("#cc-up-dirty")).toHaveText("有 1 项未保存");
  await page.click("#cc-up-save");
  await expect(page.locator("#toasts .toast.ok", { hasText: "更新设置已保存" })).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#cc-up-dirty")).toHaveText("无改动");

  await page.click("#cc-open-logs");
  await expect(page.locator("#sec-logs")).toHaveClass(/view-on/);
  await page.click("#logs-back");
  await expect(page.locator("#sec-ccfg")).toHaveClass(/view-on/);
});

test("生成字幕：日语转写 → 中文翻译摘要 + 缺模型态", async ({ page, request }) => {
  await goView(page, "dispatch");
  await expect(page.locator("#dispatch-models")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#dispatch-model-summary")).toContainText("日语转写");
  await expect(page.locator("#dispatch-model-summary")).toContainText("中文翻译");
  await expect(page.locator("#dispatch-missing")).toBeHidden();

  await request.put(`${MOCK}/roles`, { data: { roles: {
    transcription: { provider: "", model: "" },
    translation: { provider: "", model: "" },
    proofread: { provider: "", model: "" },
  } } });
  await expect(page.locator("#dispatch-missing")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator("#dispatch-missing-text")).toContainText("日语转写模型");
  await expect(page.locator("#dispatch-missing-text")).toContainText("中文翻译模型");
});
