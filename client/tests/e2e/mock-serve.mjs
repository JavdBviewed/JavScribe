// JavScribe serve 的 mock（e2e 专用）：忠实复刻 8300 协议
// （progress_api.py 的 /health /jobs /jobs/<id> /upload /retry /result /config /scan /scan/submit），
// 另加 /_mock/* 控制口（仅测试用：暂停/播种/读上传/配 key 模式）。
// 用法: node mock-serve.mjs [port]   默认 8301，仅监听 127.0.0.1
import http from "node:http";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";

// 端口：位置参数或 --port N（本地核心集成 e2e 用客户端同款 --port 调用约定）
const _lsArgv = process.argv.slice(2);
const _lsPortFlag = _lsArgv.indexOf("--port");
const _lsPortVal = _lsPortFlag >= 0 ? _lsArgv[_lsPortFlag + 1] : _lsArgv.find((a) => /^\d+$/.test(a));
const PORT = Number(_lsPortVal || 8301);
// 测试钩子：记录启动 pid（断言客户端未重复拉起）
if (process.env.MOCK_COUNT_FILE) {
  const { appendFileSync } = await import("node:fs");
  appendFileSync(process.env.MOCK_COUNT_FILE, String(process.pid) + "\n");
}
const VERSION = process.argv[3] || "0.1.0"; // 由 playwright config 传入 web 当前版本（同版本基线）
const GOOD_KEY = "mock-key-123";
// 本地核心模式（客户端拉起）：带随机访问令牌与客户端版本握手；普通 8302 mock 不启用
const LOCAL_TOKEN = (process.env.JAVSCRIBE_LOCAL_TOKEN || "").trim();
const CLIENT_VERSION = (process.env.JAVSCRIBE_CLIENT_VERSION || "").trim();
const IS_LOCAL_CORE = !!LOCAL_TOKEN;

// ---- 配置项（与 serve progress_api.py CONFIG_ITEMS 一一对应）----
const CONFIG_ITEMS = [
  ["subtitle.lang_tag", "字幕语言标签", "string", null, false, "zh"],
  ["subtitle.naming", "输出命名方式", "enum", ["rename", "keep"], false, "rename"],
  ["subtitle.formats", "输出格式（逗号分隔）", "list", null, false, ["srt"]],
  ["subtitle.tag_formats", "语言标签适用扩展名", "list", null, false, ["srt", "vtt"]],
  ["subtitle.output_dir", "输出目录（本机路径）", "string", null, false, ""],
  ["subtitle.skip_if_exists", "字幕已存在时跳过", "bool", null, false, true],
  ["subtitle.overwrite", "覆盖已存在字幕", "bool", null, false, false],
  ["subtitle.skip_embedded", "内嵌中文字幕轨时跳过", "enum", ["off", "target", "any"], false, "target"],
  ["subtitle.embedded_langs", "内嵌字幕目标语言", "list", null, false, ["zh"]],
  ["subtitle.marker", "字幕写入 JavScribe 指纹", "bool", null, false, true],
  ["subtitle.output_mode", "字幕输出", "enum", ["zh", "ja_only", "bilingual"], false, "zh"],
  ["subtitle.conflict", "已有中文字幕时", "enum", ["auto", "skip", "overwrite", "rename"], false, "auto"],
  ["subtitle.filter_vocalisations", "过滤日文喘息 / 语气词", "bool", null, false, false],
  ["subtitle.show_speaker", "字幕显示说话人", "bool", null, false, false],
  ["transcribe.chunk_target_s", "日语长音频分块上限（秒）", "int", null, false, 180],
  ["transcribe.audio_format", "上传音频格式", "enum", ["wav", "flac", "mp3", "opus"], false, "wav"],
  ["transcribe.language", "转写语言", "string", null, false, "ja"],
  ["transcribe.concurrency", "日语转写并发", "int", null, false, 1],
  ["transcribe.timeout_s", "日语转写请求超时（秒）", "int", null, false, 300],
  ["transcribe.prompt", "日语热词 / 人名提示", "string", null, false, ""],
  ["translate.target_lang", "翻译为", "string", null, false, "简体中文"],
  ["translate.style", "中文翻译风格", "string", null, false, ""],
  ["translate.glossary", "日→中术语表", "string", null, false, ""],
  ["translate.term_male", "中文默认男部位译词", "string", null, false, ""],
  ["translate.term_female", "中文默认女部位译词", "string", null, false, ""],
  ["translate.timeout_s", "翻译请求超时（秒）", "int", null, false, 300],
  ["translate.cache_enabled", "复用中文翻译缓存", "bool", null, false, true],
  ["translate.openai.json_schema", "使用严格 JSON Schema", "bool", null, false, true],
  ["translate.openai.batch_size", "每批字幕条数", "int", null, false, 40],
  ["polish.batch_lines", "校对批行数", "int", null, false, 60],
  ["polish.timeout_s", "校对请求超时（秒）", "int", null, false, 600],
  ["scan.video_exts", "视频扩展名（逗号分隔）", "list", null, false, ["mp4", "mkv", "ts", "m2ts", "avi", "mov"]],
  ["scan.subtitle_patterns", "已有字幕判定后缀（逗号分隔）", "list", null, false, [".zh.srt", ".srt"]],
  ["scan.recurse", "扫描时进入子目录", "bool", null, false, true],
  ["storage.retention_days", "缓存保留天数（音轨/字幕）", "int", null, false, 7],
];

const SPEC = Object.fromEntries(CONFIG_ITEMS.map(([p, l, t, o, s]) => [p, { label: l, type: t, options: o, secret: s }]));

// ---- 扫描用的虚拟目录树（服务机器上的 /media/jav）----
const SCAN_TREE = {
  "/media/jav": [
    { name: "AKDL-001.mp4", size: 3_400_000_000, has_subtitle: false, subtitle: "", subtitle_status: "none" },
    { name: "AKDL-002.mp4", size: 5_100_000_000, has_subtitle: true, subtitle: "AKDL-002.zh.srt", subtitle_status: "external" },
    { name: "SUB-001.mkv", size: 2_200_000_000, has_subtitle: false, subtitle: "", subtitle_status: "none" },
  ],
};
const SCAN_DIRS = Object.keys(SCAN_TREE);

// ---- 本机占用（GET /storage/usage、POST /storage/cleanup；与 serve 同形）----
const STORAGE_KEYS = ["asr_cache", "translation_cache", "archive", "temp"];
function freshStorage() {
  return {
    data_dir: "/mock/javscribe",
    inbox_dir: "/mock/javscribe/inbox",
    archive_dir: tmpdir(),
    cache_db: "/mock/javscribe/cache/asr-chunks.db",
    categories: [
      { key: "asr_cache", label: "日语识别缓存", bytes: Math.round(12.4 * 1024 ** 3), items: 120 },
      { key: "translation_cache", label: "中文翻译缓存", bytes: Math.round(3.1 * 1024 ** 3), items: 45 },
      { key: "archive", label: "任务归档", bytes: Math.round(18.6 * 1024 ** 3), items: 22 },
      { key: "temp", label: "临时与日志", bytes: Math.round(0.7 * 1024 ** 3), items: 8 },
    ],
  };
}

// ---- 状态 ----
const state = {
  version: VERSION,     // 可经 /_mock/version 切换（更新检查 e2e：模拟服务落后于最新镜像）
  jobs: new Map(),      // id -> job
  uploads: [],          // PUT /upload 收到的载荷（测试断言：只传 opus）
  cache: new Map(),     // sha1 -> {size, ext}（内容寻址缓存，/cache/check、/upload/submit 用）
  requests: new Map(),  // 幂等请求 ID -> job ID（可模拟响应丢失后的查询）
  loseNextAdmission: false,
  hideJobs: false,
  legacyRequests: false,
  values: Object.fromEntries(CONFIG_ITEMS.map(([p, , , , , v]) => [p, v])),
  apiKeyMode: "ok",     // ok | no-key
  healthFailLeft: 0,  // 0.2.48 宽限期 e2e：剩余故障注入次数（/_mock/health-fail 设；>0 时 /health 回 503）
  paused: false,
  queuePaused: false,   // 用户面队列暂停（/jobs/pause|resume，与 serve 0.2.3 一致；mock 无队列，冻结全部在途）
  batchPaused: new Set(), // 主任务（batch）暂停标记（/jobs/batch/<id>/pause|resume|cancel；按 batch 冻结晋升，在跑不受影响）
  uploadDelayMs: 0,    // 测试控速：PUT /upload 收到全部字节后延迟应答（桌面端「上传中」帧基线用）
  omitJobId: false,
  tickMs: 100,
  step: 0.25,           // 每 tick 进度增量（0.25 → ~4s 完成）
  seq: 0,
  seedSeq: 0,        // seed 调用批次计数：固定 ID 会让连续两批 seed（running+done）互相覆盖
  // 监控快照（GET /metrics/json；/_mock/metrics 控制 GPU 有无与数值）
  metrics: { gpu_present: false, gpu_util: 12, mem_used_mb: 3000, mem_total_mb: 8192 },
  // 组件就绪自检（GET /ready；/_mock/ready 可改单项状态）
  ready: { model: "ok", vad: "ok", fe: "ok", ffmpeg: "ok", gpu: "ok", disk: "ok", watch: "ok", polish: "off", emby: "off", jasna: "off", proxy: "off" },
  metricsHist: [],      // 环形历史（/metrics/json 每请求追一点，reset 预填）
  lastScanSubmit: null,  // 最近一次 /scan/submit 请求头快照（e2e 断言：Content-Length 在位、非 chunked）
  // 请求计数（/_mock/req-count 读取，?reset=1 清零；桌面端「明细单飞」e2e 断言用）：
  // jobs_list = GET /jobs（无 detail）、jobs_list_detail = GET /jobs?detail=1、jobs_detail = GET /jobs/<id>
  reqCount: { jobs_list: 0, jobs_list_detail: 0, jobs_detail: 0 },
  legacyDetail: false,  // 模拟老 serve：GET /jobs?detail=1 → 404（回退路径 e2e 用）
  // 模型供应商（单体版设置页）：默认带一个模拟供应商并配好日语转写/中文翻译，
  // 生成页默认就绪；缺模型态测试通过 PUT /roles 清空用途来触发。
  providers: [{ id: "p_mock", name: "Mock 供应商", base_url: `http://127.0.0.1:${PORT}/v1`, api_key: "mock-key-123" }],
  roles: {
    transcription: { provider: "p_mock", model: "MOSS-Transcribe" },
    translation: { provider: "p_mock", model: "Qwen4-35B-A3B-Uncensored" },
    proofread: { provider: "", model: "" },
  },
  storage: freshStorage(),
};

function storageUsage() {
  const categories = state.storage.categories.map((c) => ({ ...c }));
  return {
    ok: true,
    data_dir: state.storage.data_dir,
    inbox_dir: state.storage.inbox_dir,
    archive_dir: state.storage.archive_dir,
    cache_db: state.storage.cache_db,
    total_bytes: categories.reduce((sum, c) => sum + c.bytes, 0),
    categories,
  };
}

function metricsCounts() {
  let running = 0, queued = 0, paused = 0, done = 0, skipped = 0, failed = 0, canceled = 0;
  for (const j of state.jobs.values()) {
    if (j.paused) paused += j.files.length;
    for (const f of j.files) {
      if (f.status === "running") running += 1;
      else if (f.status === "pending") queued += 1;
      else if (f.status === "done") done += 1;
      else if (f.status === "skipped") skipped += 1;
      else if (f.status === "error") failed += 1;
      else if (f.status === "canceled") canceled += 1;
    }
  }
  return { running, queued, paused, done, skipped, failed, canceled };
}

function seedMetricsHist() {
  state.metricsHist = [];
  const now = Date.now() / 1000;
  for (let i = 40; i > 0; i--) {
    const w = Math.round(Math.sin(i / 5) * 4 + 8);
    state.metricsHist.push({
      ts: now - i * 5,
      gpu_util: state.metrics.gpu_present ? state.metrics.gpu_util + Math.round(Math.sin(i / 3) * 5) : null,
      gpu_mem_used_mb: state.metrics.gpu_present ? state.metrics.mem_used_mb : null,
      running: Math.max(0, w % 3),
      queued: Math.max(0, w - 2),
    });
  }
}

function metricsSnapshot() {
  const c = metricsCounts();
  // 历史窗恒定（仅 reset 时预填的 40 点）：页面轮询频率不定，若按请求追加，
  // sparkline 尾部形状随轮询次数漂移 → style 快照像素基线不稳定
  if (state.metricsHist.length > 200) state.metricsHist = state.metricsHist.slice(-200);
  return {
    ok: true,
    uptime_s: 3600,
    paused: state.queuePaused,
    model_loaded: true,
    jobs: c,
    gpu: state.metrics.gpu_present
      ? {
          present: true,
          name: "Mock GPU",
          util_pct: state.metrics.gpu_util,
          mem_used_mb: state.metrics.mem_used_mb,
          mem_total_mb: state.metrics.mem_total_mb,
        }
      : null,
    history: state.metricsHist,
  };
}
seedMetricsHist();

function newId() {
  state.seq += 1;
  // 字面量日期前缀（避免时区/跨日漂移）+ reset 清零 seq：id 与运行环境、测试顺序无关，截图基线稳定
  return `20260905-${state.seq.toString().padStart(6, "0")}`;
}
function makeTask(path, opts = {}) {
  return {
    path,
    name: path.split(/[\\/]/).pop(),
    status: opts.status || "running",
    phase: opts.phase || "subtitling",
    progress: opts.progress ?? 0,
    message: opts.message || "",
    duration_s: opts.duration_s ?? 120,
    position_s: null,
    position: opts.position ?? "",
    output_files: opts.output_files || [],
    started: opts.started ?? Date.now() / 1000,
    finished: opts.finished ?? null,
    // 复刻真实 serve 0.1.4+：阶段文案 + RTF 预估剩余秒（live progress）
    phase_detail: opts.phase_detail ?? (opts.status === "running" ? "模型加载中" : ""),
    // seed 显式给定的阶段文案在 tick 中保持不变（用例可固定「翻译中文」等阶段）
    fixed_phase_detail: opts.phase_detail || "",
    eta_s: opts.eta_s ?? null,
    lang_tag: opts.lang_tag ?? "",
    output_mode: opts.output_mode ?? "",
    conflict: opts.conflict ?? "",
    // 归档模式（MOSS 链路完成的任务才有；seed 可显式传 [] 模拟旧任务无归档）
    archive_modes: opts.archive_modes ?? (opts.status === "done" ? ["zh", "bilingual", "ja_only"] : []),
    retranslate_state: null,
    retranslate_error: null,
    retranslated: 0,
  };
}
/** 与真实核心 Task DTO 同口径的输出约定（配置变更后新建/完成的任务带最新值） */
function outputConvention() {
  const mode = String(state.values["subtitle.output_mode"] ?? "zh");
  const rawLang = String(state.values["subtitle.lang_tag"] ?? "zh");
  const langTag = mode === "ja_only" ? "ja" : rawLang;
  const rawConflict = String(state.values["subtitle.conflict"] ?? "auto");
  const conflict = rawConflict === "auto"
    ? (state.values["subtitle.skip_if_exists"] ? "skip" : "overwrite")
    : rawConflict;
  return { langTag, mode, conflict };
}
function jobOf(files, { source_kind = "remote", label = "", id, batch_id = null, batch_label = null } = {}) {
  const j = {
    id: id || newId(),
    created: Date.now() / 1000,
    finished: null,
    source_kind,
    label,
    files,
    paused: false,
    cancel_requested: false, // 0.2.47：协作式取消（tick 下轮把非终态文件收口 canceled，模拟检查点中止）
    batch_id, batch_label,
  };
  state.jobs.set(j.id, j);
  return j;
}
function taskDone(t, outPath) {
  const conv = outputConvention();
  const retranslating = t.retranslate_state === "running";
  t.status = "done";
  t.phase = "done";
  t.progress = 1;
  t.finished = Date.now() / 1000;
  t.message = retranslating ? "重译完成" : "完成";
  t.output_files = [outPath];
  t.phase_detail = "";
  t.eta_s = null;
  t.lang_tag = conv.langTag;
  t.output_mode = conv.mode;
  t.conflict = conv.conflict;
  t.archive_modes = ["zh", "bilingual", "ja_only"];
  if (retranslating) {
    t.retranslate_state = null;
    t.retranslate_error = null;
    t.retranslated = (t.retranslated || 0) + 1;
  }
}
function jobToDict(j, detail = false) {
  const d = {
    id: j.id,
    created: j.created,
    finished: j.finished,
    source_kind: j.source_kind,
    label: j.label,
    total: j.files.length,
    done: j.files.filter((t) => t.status === "done").length,
    skipped: j.files.filter((t) => t.status === "skipped").length,
    failed: j.files.filter((t) => t.status === "error").length,
    state: j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status)) ? "finished" : "running",
    paused: j.paused,
    batch_id: j.batch_id ?? null,
    batch_label: j.batch_label ?? null,
  };
  const cur = j.files.find((t) => t.status === "running");
  if (cur) d.current = { ...cur };
  if (detail) d.files = j.files.map((t) => ({ ...t }));
  return d;
}
function srtFor(name) {
  return `1\n00:00:01,000 --> 00:00:03,500\nテスト字幕 ${name}\n\n2\n00:00:04,000 --> 00:00:06,000\n第二行 ${name}\n`;
}
function archiveSrtFor(t, mode) {
  const name = (t.name || "subtitle").split("/").pop();
  const ja = `テスト字幕 ${name}`;
  const zh = `${t.retranslated ? `重译第${t.retranslated}版` : "测试字幕"} ${name}`;
  const line = mode === "ja_only" ? ja : mode === "bilingual" ? `${ja}\n${zh}` : zh;
  return `1\n00:00:01,000 --> 00:00:03,500\n${line}\n`;
}

// ---- 推进 running 任务 ----
// 0.2.51：持有定时器句柄——/_mock/speed（与 reset 还原）的 tickMs 改动即时生效（重建 interval）；
// 此前 interval 只在模块加载时按初始 100ms 固化，spec 声明的 tickMs 不生效（限速口径全错）
let tickTimer = null;
function tickOnce() {
  if (state.paused) return;
  for (const j of state.jobs.values()) {
    // 0.2.47 协作式取消：cancel_requested 的任务下一 tick 把非终态文件全部收口（模拟检查点中止；
    // 已 done 文件的字幕/结果保留，与 serve engine.cancel_job 语义一致）
    if (j.cancel_requested) {
      for (const t of j.files) {
        if (t.status === "running" || t.status === "pending") {
          t.status = "canceled";
          t.message = "已取消";
          t.finished = Date.now() / 1000;
          t.eta_s = null;
        }
      }
      if (j.finished == null && j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status))) {
        j.finished = Date.now() / 1000;
      }
      continue;
    }
    if (j.paused) continue;
    // 主任务（batch）串行：单 job 至多 1 个文件 running，每 tick 晋升 1 个 pending（复刻 serve 单文件串行处理）；
    // batch 暂停/队列暂停 → 不晋升新文件（在跑跑完才真正停；队列暂停=mock 冻结全部在途，既有口径）
    const batchFrozen = !!(j.batch_id && state.batchPaused.has(j.batch_id));
    for (const t of j.files) {
      if (t.status !== "running") continue;
      if (state.queuePaused) continue;
      t.progress = Math.min(1, t.progress + (j.step ?? state.step));
      t.position_s = Math.round(t.duration_s * t.progress);
      t.position = fmtTs(t.position_s);
      // 归档仅重译（跳过识别）阶段保持翻译文案，不显示转写
      t.phase_detail = t.retranslate_state === "running" ? "重译中" : (t.fixed_phase_detail || "转写日语");
      t.eta_s = Math.round((1 - t.progress) * 100 * 10) / 10;
      if (t.progress >= 1) taskDone(t, `/mock/out/${t.name.replace(/\.[^.]+$/, "")}.zh.srt`);
    }
    if (j.batch_id && !j.files.some((t) => t.status === "running")
        && !state.queuePaused && !batchFrozen) {
      const nxt = j.files.find((t) => t.status === "pending");
      if (nxt) {
        nxt.status = "running";
        nxt.phase = "subtitling";
        nxt.message = "已入队";
        nxt.phase_detail = "模型加载中";
      }
    }
    // batch job：全文件终态才置 finished（全 pending 未开跑/冻结中不算完成）；非 batch 保持旧口径
    const allTerminal = j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status));
    if (j.batch_id) {
      if (allTerminal && j.finished == null) j.finished = Date.now() / 1000;
    } else if (j.finished == null && j.files.every((t) => t.status !== "running")) {
      // 0.2.51：finished 只置一次（此前每 tick 覆盖已完成任务的 finished 时间戳）
      j.finished = Date.now() / 1000;
    }
  }
}
function applyTick() {
  if (tickTimer) clearInterval(tickTimer);
  tickTimer = setInterval(tickOnce, state.tickMs);
}
applyTick();

function fmtTs(s) {
  if (s == null) return "";
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
  const p = (n) => String(n).padStart(2, "0");
  return `${h}:${p(m)}:${p(ss)}`;
}

// ---- HTTP ----
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  const parts = url.pathname.replace(/^\//, "").split("/");
  const send = (code, body, ctype = "application/json") => {
    const data = typeof body === "string" || Buffer.isBuffer(body) ? body : JSON.stringify(body);
    res.writeHead(code, { "Content-Type": `${ctype}; charset=utf-8`, "Content-Length": Buffer.byteLength(data) });
    res.end(data);
  };
  const sendErr = (code, error) => send(code, { ok: false, error });

  const checkKey = () => {
    if (state.apiKeyMode === "no-key") { sendErr(403, "服务未设置 API Key（JAVSCRIBE_API_KEY）"); return false; }
    const got = req.headers["x-api-key"] || "";
    if (got !== GOOD_KEY) { sendErr(401, "API Key 不正确"); return false; }
    return true;
  };

  // ---- 本地核心模式防护：Host 回环 + Origin 同源/空 + 令牌（/local/identity 只做握手） ----
  if (IS_LOCAL_CORE) {
    const port = server.address()?.port;
    const hostHdr = String(req.headers.host || "").toLowerCase();
    const allowedHosts = new Set([
      "127.0.0.1", `127.0.0.1:${port}`,
      "localhost", `localhost:${port}`,
      "[::1]", `[::1]:${port}`,
    ]);
    if (!allowedHosts.has(hostHdr)) return sendErr(403, "forbidden host");
    const origin = req.headers.origin;
    if (typeof origin === "string") {
      const o = origin.toLowerCase();
      const allowedOrigins = new Set([
        "null",
        "http://127.0.0.1", `http://127.0.0.1:${port}`,
        "http://localhost", `http://localhost:${port}`,
        "http://[::1]", `http://[::1]:${port}`,
      ]);
      if (!allowedOrigins.has(o)) return sendErr(403, "forbidden origin");
    }
    if (req.method === "GET" && parts.length === 2 && parts[0] === "local" && parts[1] === "identity") {
      return send(200, {
        ok: true, app: "JavScribe", version: CLIENT_VERSION || state.version, local_core: true, api: 1,
      });
    }
    if (String(req.headers["x-javscribe-token"] || "") !== LOCAL_TOKEN) return sendErr(401, "unauthorized");
  }

  // ---- 测试控制口 ----
  if (parts[0] === "_mock") {
    const readBody = () => new Promise((r) => { let b = ""; req.on("data", (c) => (b += c)); req.on("end", () => r(b)); });
    if (req.method === "POST") {
      const sub = parts[1];
      if (sub === "pause") { state.paused = true; return send(200, { ok: true }); }
      if (sub === "health-fail") {
        return readBody().then((b) => {
          const n = b && JSON.parse(b).count;
          state.healthFailLeft = typeof n === "number" && Number.isInteger(n) && n >= 0 ? n : 0;
          return send(200, { ok: true, healthFailLeft: state.healthFailLeft });
        });
      }
      if (sub === "resume") { state.paused = false; return send(200, { ok: true }); }
      if (sub === "reset") { state.hideJobs = false; state.legacyRequests = false; state.jobs.clear(); state.uploads.length = 0; state.cache.clear(); state.requests.clear(); state.loseNextAdmission = false; state.paused = false; state.queuePaused = false; state.batchPaused = new Set(); state.uploadDelayMs = 0; state.omitJobId = false; state.healthFailLeft = 0; state.seq = 0; state.seedSeq = 0; state.version = VERSION; state.step = 0.25; state.tickMs = 100; state.metrics = { gpu_present: false, gpu_util: 12, mem_used_mb: 3000, mem_total_mb: 8192 }; seedMetricsHist(); state.ready = { model: "ok", vad: "ok", fe: "ok", ffmpeg: "ok", gpu: "ok", disk: "ok", watch: "ok", polish: "off", emby: "off", jasna: "off", proxy: "off" }; state.reqCount = { jobs_list: 0, jobs_list_detail: 0, jobs_detail: 0 }; state.legacyDetail = false; state.values = Object.fromEntries(CONFIG_ITEMS.map(([p, , , , , v]) => [p, v])); state.apiKeyMode = 'ok'; state.providers = [{ id: 'p_mock', name: 'Mock 供应商', base_url: `http://127.0.0.1:${PORT}/v1`, api_key: 'mock-key-123' }]; state.roles = { transcription: { provider: 'p_mock', model: 'MOSS-Transcribe' }, translation: { provider: 'p_mock', model: 'Qwen4-35B-A3B-Uncensored' }, proofread: { provider: '', model: '' } }; state.storage = freshStorage(); applyTick(); return send(200, { ok: true }); }

      if (sub === "restart-jobs") { state.jobs.clear(); return send(200, { ok: true }); }
      if (sub === "lose-next-admission") { state.loseNextAdmission = true; return send(200, { ok: true }); }
      if (sub === "hide-jobs") { return readBody().then((b) => { state.hideJobs = !!JSON.parse(b || "{}").hide; return send(200, { ok: true }); }); }
      if (sub === "legacy-requests") { return readBody().then((b) => { state.legacyRequests = !!JSON.parse(b || "{}").legacy; return send(200, { ok: true }); }); }
      if (sub === "ready") {
        const q = url.searchParams;
        for (const k of ["model", "vad", "fe", "ffmpeg", "gpu", "disk", "watch", "polish", "emby", "jasna", "proxy"]) {
          const v = q.get(k);
          if (v) state.ready[k] = v;
        }
        return send(200, { ok: true, ready: state.ready });
      }
      if (sub === "metrics") {
        return readBody().then((b) => {
          const d = b ? JSON.parse(b) : {};
          if (typeof d.gpu_present === "boolean") state.metrics.gpu_present = d.gpu_present;
          if (typeof d.gpu_util === "number") state.metrics.gpu_util = d.gpu_util;
          if (typeof d.mem_used_mb === "number") state.metrics.mem_used_mb = d.mem_used_mb;
          if (typeof d.mem_total_mb === "number") state.metrics.mem_total_mb = d.mem_total_mb;
          return send(200, { ok: true, metrics: state.metrics });
        });
      }
      if (sub === "version") {
        return readBody().then((b) => {
          const v = b && JSON.parse(b).version;
          if (typeof v === "string" && /^\d+\.\d+/.test(v)) state.version = v;
          return send(200, { ok: true, version: state.version });
        });
      }
      if (sub === "seed-hash-job") {
        // 回归测试用：空 label + 音轨 sha1 文件名的已完成任务（下载名绝不可是 hash）
        return readBody().then((b) => {
          const { sha1 = "60d514bef136a97d6517d3d5d02cdb28cd72251b" } = b ? JSON.parse(b) : {};
          const t = makeTask(`/opt/jav-scribe/inbox/${sha1}.opus`, {
            status: "done", progress: 1, phase: "done",
            started: Date.now() / 1000 - 120, finished: Date.now() / 1000 - 60,
            output_files: [`/opt/jav-scribe/inbox/${sha1}.zh.srt`],
            message: "完成",
            archive_modes: ["zh", "bilingual", "ja_only"],
          });
          const j = jobOf([t], { source_kind: "remote", label: "", id: "20260905-seed-hash" });
          return send(200, { ok: true, job_id: j.id });
        });
      }
      if (sub === "seed") {
        return readBody().then((b) => {
          // 前 skipped 个 skipped、再 errors 个 error、再 pending 个 pending、其余 status
          const { n = 25, status = "done", skipped = 0, errors = 0, pending = 0, progress = 0,
                  position = "", paused = 0, batch_id = null, batch_label = null, step: jobStep = null,
                  phase_detail = "",
                  message: seedMessage = null, label: seedLabel = null,
                  lang_tag: seedLangTag = null, output_mode: seedOutputMode = null,
                  conflict: seedConflict = null,
                  no_archive = false } = b ? JSON.parse(b) : {};
            const batch = ++state.seedSeq;
          for (let i = 0; i < n; i++) {
            // 0.2.50：paused 个（排队+挂起）优先，再 skipped/errors/pending，其余 status
            const st = i < paused ? "pending"
              : i < paused + skipped ? "skipped"
              : i < paused + skipped + errors ? "error"
              : i < paused + skipped + errors + pending ? "pending"
              : status;
            const t = makeTask(`/media/jav/seed-${String(i + 1).padStart(3, "0")}.mp4`, {
              status: st, progress: st === "done" ? 1 : (st === "running" ? progress : 0),
              phase: st === "done" ? "done" : st === "pending" ? "queued" : "subtitling",
              started: Date.now() / 1000 - 600 - i * 30,
              finished: st === "done" ? Date.now() / 1000 - 600 + 40 - i * 30 : null,
              output_files: st === "done" ? [`/mock/out/seed-${String(i + 1).padStart(3, "0")}.zh.srt`] : [],
              message: seedMessage != null ? String(seedMessage) : (st === "skipped" ? "字幕已存在 /media/jav/seed-x.zh.srt"
                : st === "error" ? "转写失败（mock）：模拟的推理错误" : ""),
              position: position || "",
              phase_detail: phase_detail || undefined,
              lang_tag: seedLangTag ?? undefined,
              output_mode: seedOutputMode ?? undefined,
              conflict: seedConflict ?? undefined,
              archive_modes: st === "done" && !no_archive ? ["zh", "bilingual", "ja_only"] : [],
            });
            const j = jobOf([t], { source_kind: "watch", label: seedLabel != null ? String(seedLabel) : `监听目录 · seed-${i + 1}`, id: `20260905-seed-${batch}-${String(i + 1).padStart(3, "0")}`, batch_id, batch_label });
            if (jobStep != null) j.step = jobStep; // 每任务限速（running seed 保持不推进等场景）
            if (i < paused) j.paused = true;
            // 确定性 created（间隔 60s，seed-n 最新）：created 降序的分页断言不依赖真实毫秒
            j.created = Date.now() / 1000 - (n - i) * 60;
          }
          return send(200, { ok: true, n });
        });
      }
      if (sub === "config-mode") {
        return readBody().then((b) => {
          state.apiKeyMode = (b && JSON.parse(b).mode) || "ok";
          return send(200, { ok: true, mode: state.apiKeyMode });
        });
      }
      if (sub === "speed") {
        return readBody().then((b) => {
          const { step = 0.25, tickMs = 100 } = b ? JSON.parse(b) : {};
          state.step = step; state.tickMs = tickMs;
          applyTick();
          return send(200, { ok: true });
        });
      }
      if (sub === "upload-delay") {
        return readBody().then((b) => {
          state.uploadDelayMs = (b && JSON.parse(b).ms) || 0;
          return send(200, { ok: true, ms: state.uploadDelayMs });
        });
      }
      if (sub === "omit-job-id") {
        return readBody().then((b) => {
          state.omitJobId = !!(b && JSON.parse(b).enabled);
          return send(200, { ok: true });
        });
      }
      if (sub === "legacy-detail") {
        // 模拟老 serve（无 detail 参数语义）：/jobs?detail=1 → 404；逐 job 明细端点不受影响
        return readBody().then((b) => {
          state.legacyDetail = !!(b && JSON.parse(b).legacy);
          return send(200, { ok: true, legacy: state.legacyDetail });
        });
      }
      return sendErr(404, "not found");
    }
    if (req.method === "GET" && parts[1] === "uploads") return send(200, state.uploads);
    if (req.method === "GET" && parts[1] === "cache") return send(200, Object.fromEntries(state.cache));
    if (req.method === "GET" && parts[1] === "requests") return send(200, Object.fromEntries(state.requests));
    if (req.method === "GET" && parts[1] === "last-scan-submit") {
      if (url.searchParams.get("reset")) state.lastScanSubmit = null;
      return send(200, state.lastScanSubmit ?? { none: true });
    }
    if (req.method === "GET" && parts[1] === "req-count") {
      if (url.searchParams.get("reset")) state.reqCount = { jobs_list: 0, jobs_list_detail: 0, jobs_detail: 0 };
      return send(200, { ...state.reqCount });
    }
    return sendErr(404, "not found");
  }

  if (req.method === "GET" && parts.length === 2 && parts[0] === "requests") {
    if (state.legacyRequests) return sendErr(404, "not found");
    if (!checkKey()) return;
    const jobId = state.requests.get(parts[1]);
    if (!jobId) return sendErr(404, "request-not-found");
    return send(200, { ok: true, status: state.jobs.has(jobId) ? "accepted" : "lost", job_id: jobId });
  }

  // ---- GET ----
  if (req.method === "GET") {
    if (!parts.length || parts[0] === "health") {
      // 0.2.48 宽限期 e2e：故障注入窗口内的 /health 一律 503（模拟瞬时采样失败）
      if (state.healthFailLeft > 0) {
        state.healthFailLeft--;
        return send(503, { ok: false, error: "mock fault injected" });
      }
      // stats：mock 无任务窗驱逐，全量终态扫描与 serve 累计口径一致（e2e 统计数字=行计数，基线像素不变）
      const stats = { done: 0, skipped: 0, failed: 0 };
      for (const j of state.jobs.values()) {
        for (const f of j.files) {
          if (f.status === "done") stats.done++;
          else if (f.status === "skipped") stats.skipped++;
          else if (f.status === "error" || f.status === "canceled") stats.failed++;
        }
      }
      return send(200, {
        ok: true, app: "JavScribe",
        version: IS_LOCAL_CORE ? (CLIENT_VERSION || state.version) : state.version,
        ...(IS_LOCAL_CORE ? { local_core: true } : {}),
        profile: "default", device: "cuda", stats, paused: state.queuePaused,
        batch_paused: [...state.batchPaused],
        jobs: state.hideJobs ? [] : [...state.jobs.values()].map((j) => jobToDict(j)),
      });
    }
    if (parts[0] === "ready") {
      const LABELS = {
        model: ["ASR 主模型", true], vad: ["VAD 语音检测", true], fe: ["特征提取器（whisper-base）", true],
        ffmpeg: ["ffmpeg", true], gpu: ["GPU / 驱动", true], disk: ["磁盘空间（模型目录）", true],
        watch: ["监听目录", false], polish: ["AI 润色（LLM）", false], emby: ["Emby 刷新", false],
        jasna: ["音频修复（JASNA）", false], proxy: ["外网代理", false],
      };
      const items = Object.entries(LABELS).map(([key, [label, required]]) => ({
        key, label, status: state.ready[key] || "off",
        detail: state.ready[key] === "ok" ? "就绪" : state.ready[key] === "off" ? "—" : "（模拟异常）",
        required,
      }));
      const ready = items.filter((i) => i.required).every((i) => i.status === "ok");
      return send(200, { ok: true, ready, version: state.version, device: "cuda", proxy: null, items });
    }
    if (parts[0] === "cache" && parts[1] === "check") {
      const sha1 = url.searchParams.get("sha1") || "";
      if (!/^[0-9a-f]{40}$/.test(sha1)) return sendErr(400, "sha1 非法");
      const ext = url.searchParams.get("ext") || "opus";
      const sizeP = url.searchParams.get("size");
      const ent = state.cache.get(sha1);
      const cached = !!(ent && ent.ext === ext && (sizeP == null || Number(sizeP) === ent.size));
      return send(200, cached ? { ok: true, cached: true, size: ent.size } : { ok: true, cached: false });
    }
    if (parts[0] === "config") {
      if (!checkKey()) return;
      const items = CONFIG_ITEMS.map(([p, label, type, options, secret, ]) => {
        const it = { path: p, label, type, value: state.values[p] };
        if (options) it.options = options;
        if (secret) { it.secret = true; it.value = state.values[p] ? "***" : ""; }
        return it;
      });
      return send(200, { ok: true, profile: "default", items });
    }
    if (parts.length === 2 && parts[0] === "storage" && parts[1] === "usage") {
      return send(200, storageUsage());
    }
    if (parts[0] === "providers") {
      const providers = state.providers.map((p) => ({
        id: p.id, name: p.name, base_url: p.base_url,
        api_key: p.api_key ? "***" : "", has_key: !!p.api_key,
      }));
      return send(200, { ok: true, providers, roles: state.roles });
    }
    if (parts[0] === "scan") {
      if (!checkKey()) return;
      const raw = url.searchParams.get("path") || "";
      if (/^[A-Za-z]:/.test(raw)) return sendErr(400, "需要绝对路径");
      if (!raw || !raw.startsWith("/")) return sendErr(400, "需要绝对路径");
      if (!SCAN_DIRS.includes(raw)) return sendErr(400, `路径不存在: ${raw}`);
      const items = SCAN_TREE[raw].map((i) => ({ path: `${raw}/${i.name}`, ...i }));
      return send(200, { ok: true, mapped: false, path: raw, items, truncated: false });
    }
    if (parts[0] === "metrics" && (parts.length === 2 && parts[1] === "json"
      || (parts.length === 1 && url.searchParams.get("fmt") === "json"))) {
      return send(200, metricsSnapshot());
    }
    if (parts[0] === "jobs") {
      if (parts.length === 1) {
        const withDetail = url.searchParams.get("detail") === "1";
        state.reqCount[withDetail ? "jobs_list_detail" : "jobs_list"] += 1;
        if (withDetail && state.legacyDetail) return sendErr(404, "not found");
        const bq = url.searchParams.get("batch_id");
        const jobs = state.hideJobs ? [] : bq ? [...state.jobs.values()].filter((j) => j.batch_id === bq) : [...state.jobs.values()];
        return send(200, jobs.map((j) => jobToDict(j, withDetail)));
      }
      const j = state.jobs.get(parts[1]);
      if (!j) return sendErr(404, "job not found");
      if (parts[2] === "archive") {
        const idx = Number(url.searchParams.get("index") || "0");
        const t = j.files[idx];
        if (!t || !Number.isInteger(idx) || idx < 0) return sendErr(400, "index 超出任务文件范围");
        const modes = Array.isArray(t.archive_modes) ? t.archive_modes : [];
        const mode = parts[3];
        if (!mode) {
          return send(200, {
            ok: true, job_id: j.id, index: idx,
            available: modes.length > 0, modes,
            cue_count: modes.length ? 2 : null,
            meta: modes.length ? {
              source: (t.name || "").split("/").pop(), mode: "zh",
              target_lang: "简体中文", created: j.created, updated: null,
            } : {},
          });
        }
        if (!modes.includes(mode)) return sendErr(404, "该任务归档中没有这个模式");
        const baseName = (t.name || "subtitle").split("/").pop().replace(/\.[^.]+$/, "");
        const suffix = mode === "ja_only" ? "ja" : mode === "bilingual" ? "bilingual" : "zh";
        const fileName = `${baseName}.${suffix}.srt`;
        const body = archiveSrtFor(t, mode);
        res.writeHead(200, {
          "Content-Type": "text/plain; charset=utf-8",
          "Content-Length": Buffer.byteLength(body),
          "Content-Disposition": `attachment; filename="${fileName}"`,
        });
        res.end(body);
        return;
      }
      if (parts[2] === "result" || parts[2] === "result.srt") {
        const t = j.files[0];
        if (!t || t.status !== "done") return sendErr(404, "no result srt yet");
        // 与真实 serve 一致：下载名 = 源视频名（label 非「文件夹扫描」时）否则任务首文件，回退 job id；
        // 40 位内容寻址 hash（音轨 sha1）不可作文件名（与引擎 _result_disposition 同款守卫）
        const label = (j.label || "").replace(/^文件夹扫描/, "").replace(/[·].*$/, "").trim();
        const src = label && !label.includes("/") && label.length > 3 && /\.[a-z0-9]+$/i.test(label)
          ? label
          : (j.id === undefined ? t.name : (/\.[a-z0-9]+$/i.test(t.name) ? t.name : j.id + ".srt"));
        let stem = src.split("/").pop().replace(/\.[^.]+$/, "");
        if (/^[0-9a-f]{40}$/i.test(stem)) stem = j.id;
        const lang = t.lang_tag || outputConvention().langTag;
        const body = srtFor(t.name);
        res.writeHead(200, {
          "Content-Type": "text/plain; charset=utf-8",
          "Content-Length": Buffer.byteLength(body),
          "Content-Disposition": `attachment; filename="${stem}.${lang}.srt"`,
        });
        res.end(body);
        return;
      }
      state.reqCount.jobs_detail += 1;
      return send(200, jobToDict(j, true));
    }
    return sendErr(404, "not found");
  }

  // ---- PUT /upload（音频字节）----
  if (req.method === "PUT" && parts.length === 1 && parts[0] === "upload") {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const buf = Buffer.concat(chunks);
      const source = decodeURIComponent(req.headers["x-source-name"] || "remote");
      const ext = url.searchParams.get("ext") || "opus";
      const actual = createHash("sha1").update(buf).digest("hex");
      const done = () => {
        const declared = url.searchParams.get("sha1");
        if (declared && declared !== actual) return sendErr(400, "sha1 不匹配");
        state.cache.set(actual, { size: buf.length, ext });
        state.uploads.push({ source, size: buf.length, head: buf.subarray(0, 4).toString("hex"), sha1: actual, ext });
        if (state.omitJobId) return send(201, { ok: true, file: source });
        const token = req.headers["x-request-id"];
        if (token && state.requests.has(token)) {
          const jobId = state.requests.get(token);
          return state.jobs.has(jobId) ? send(201, { ok: true, job_id: jobId, file: source, sha1: actual })
            : sendErr(409, "request-uncertain-or-lost");
        }
        // 主任务（batch）：query 带 batch → job 归属该主任务，文件 pending 起步（tick 串行晋升；非 batch 保持创建即 running）
        const bId = url.searchParams.get("batch_id") || null;
        const bLabel = url.searchParams.get("batch_label") || null;
        const t = makeTask(`/mock/out/${source}`, { status: bId ? "pending" : "running", message: bId ? "排队中" : "已收到" });
        const j = jobOf([t], { source_kind: "remote", label: source, batch_id: bId, batch_label: bLabel });
        if (token) state.requests.set(token, j.id);
        return send(201, { ok: true, job_id: j.id, file: source, sha1: actual });
      };
      return state.uploadDelayMs > 0
        ? new Promise((r) => setTimeout(() => r(done()), state.uploadDelayMs))
        : done();
    });
    return;
  }

  // ---- POST /upload/submit（命中缓存免传字节直接建任务）----
  if (req.method === "POST" && parts.length === 2 && parts[0] === "upload" && parts[1] === "submit") {
    const sha1 = url.searchParams.get("sha1") || "";
    if (!/^[0-9a-f]{40}$/.test(sha1)) return sendErr(400, "sha1 非法");
    const ext = url.searchParams.get("ext") || "opus";
    const ent = state.cache.get(sha1);
    if (!ent || ent.ext !== ext) return send(409, { ok: false, error: "not-cached" });
    const source = decodeURIComponent(req.headers["x-source-name"] || "remote");
    const bId = url.searchParams.get("batch_id") || null;
    const bLabel = url.searchParams.get("batch_label") || null;
    const token = req.headers["x-request-id"];
    if (state.omitJobId) return send(201, { ok: true, file: source, cached: true });
    if (token && state.requests.has(token)) {
      const jobId = state.requests.get(token);
      return state.jobs.has(jobId) ? send(201, { ok: true, job_id: jobId, file: source, cached: true })
        : sendErr(409, "request-uncertain-or-lost");
    }
    const t = makeTask(`/mock/out/${source}`, { status: bId ? "pending" : "running", message: bId ? "排队中" : "已收到" });
    const j = jobOf([t], { source_kind: "remote", label: source, batch_id: bId, batch_label: bLabel });
    if (token) state.requests.set(token, j.id);
    return send(201, { ok: true, job_id: j.id, file: source, cached: true });
  }

  // ---- 模型供应商（单体版设置页）----
  if (req.method === "POST" && parts.length === 1 && parts[0] === "providers") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      if (!body.name) return sendErr(400, "请填写供应商名称");
      if (!/^https?:\/\//.test(String(body.base_url || ""))) return sendErr(400, "接口地址需要以 http:// 或 https:// 开头");
      let p = body.id ? state.providers.find((x) => x.id === body.id) : null;
      if (body.id && !p) return sendErr(404, "供应商不存在");
      if (p) {
        p.name = body.name; p.base_url = String(body.base_url).replace(/\/+$/, "");
        if (body.api_key) p.api_key = body.api_key;
      } else {
        p = { id: "p_" + Math.random().toString(36).slice(2, 12), name: body.name, base_url: String(body.base_url).replace(/\/+$/, ""), api_key: body.api_key || "" };
        state.providers.push(p);
      }
      return send(200, { ok: true, provider: { id: p.id, name: p.name, base_url: p.base_url, api_key: p.api_key ? "***" : "", has_key: !!p.api_key }, providers: state.providers.map((x) => ({ id: x.id, name: x.name, base_url: x.base_url, api_key: x.api_key ? "***" : "", has_key: !!x.api_key })), roles: state.roles });
    });
    return;
  }
  if (req.method === "POST" && parts.length === 2 && parts[0] === "providers" && parts[1] === "test") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const p = body.id ? state.providers.find((x) => x.id === body.id) : null;
      if (body.id && !p) return sendErr(404, "供应商不存在");
      const base = String(body.base_url || p?.base_url || "");
      if (!base) return sendErr(400, "请填写接口地址");
      if (base.includes("fail")) return send(200, { ok: false, error: "接口返回 401：API Key 不正确或没有权限" });
      return send(200, { ok: true, models: ["MOSS-Transcribe", "Qwen4-35B-A3B-Uncensored"], latency_ms: 12 });
    });
    return;
  }
  if (req.method === "POST" && parts.length === 2 && parts[0] === "providers" && parts[1] === "test-transcription") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const p = body.id ? state.providers.find((x) => x.id === body.id) : null;
      if (!p) return sendErr(404, "供应商不存在");
      if (!String(body.model || "")) return sendErr(400, "请先选择或填写转写模型");
      if (!body.audio_b64) return sendErr(400, "缺少测试音频");
      if (String(p.base_url || "").includes("fail")) {
        return send(200, { ok: false, error: "转写接口返回 401：API Key 不正确或没有权限" });
      }
      return send(200, {
        ok: true,
        text: "こんにちは、中国万歳!",
        segments: [{ start: 0.24, end: 2.2, text: "こんにちは、中国万歳!", speaker: "S01" }],
        latency_ms: 320,
      });
    });
    return;
  }
  if (req.method === "POST" && parts.length === 2 && parts[0] === "providers" && parts[1] === "test-translation") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const p = body.id ? state.providers.find((x) => x.id === body.id) : null;
      if (!p) return sendErr(404, "供应商不存在");
      if (!String(body.model || "")) return sendErr(400, "请先选择或填写翻译模型");
      if (String(p.base_url || "").includes("fail")) {
        return send(200, { ok: false, error: "翻译接口返回 401：API Key 不正确或没有权限" });
      }
      return send(200, {
        ok: true,
        source: "こんにちは、中国万歳!",
        text: "你好，中国万岁！",
        latency_ms: 180,
      });
    });
    return;
  }
  if (req.method === "POST" && parts.length === 2 && parts[0] === "providers" && parts[1] === "delete") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      state.providers = state.providers.filter((x) => x.id !== body.id);
      for (const k of ["transcription", "translation", "proofread"]) {
        if (state.roles[k].provider === body.id) state.roles[k] = { provider: "", model: "" };
      }
      return send(200, { ok: true, providers: state.providers.map((x) => ({ id: x.id, name: x.name, base_url: x.base_url, api_key: x.api_key ? "***" : "", has_key: !!x.api_key })), roles: state.roles });
    });
    return;
  }
  if (req.method === "PUT" && parts.length === 1 && parts[0] === "roles") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const incoming = body.roles;
      if (!incoming || typeof incoming !== "object") return sendErr(400, "roles 必须是对象");
      const merged = {};
      for (const k of ["transcription", "translation", "proofread"]) {
        const src = incoming[k] || state.roles[k] || { provider: "", model: "" };
        merged[k] = { provider: String(src.provider || ""), model: String(src.model || "") };
      }
      state.roles = merged;
      return send(200, { ok: true, roles: state.roles });
    });
    return;
  }

  // ---- PUT /config ----
  if (req.method === "PUT" && parts.length === 1 && parts[0] === "config") {
    if (!checkKey()) return;
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const values = body.values;
      if (!values || typeof values !== "object") return sendErr(400, "values 必须是对象 {path: value}");
      const updated = [];
      for (const [p, v] of Object.entries(values)) {
        const spec = SPEC[p];
        if (!spec) return sendErr(400, `不支持的配置项: ${p}`);
        if (spec.type === "bool" && typeof v !== "boolean") return sendErr(400, `${p} 需要布尔值`);
        if (spec.type === "int" && (typeof v !== "number" || v < 1)) return sendErr(400, `${p} 需要正整数`);
        if (spec.type === "float" && (typeof v !== "number" || v < 0.01 || v > 0.99)) return sendErr(400, `${p} 需在 0.01 ~ 0.99 之间`);
        if (spec.type === "enum" && !spec.options.includes(v)) return sendErr(400, `${p} 需要取值为 ${spec.options} 之一`);
        if (spec.type === "secret") { if (typeof v !== "string") return sendErr(400, `${p} 需要字符串`); if (v === "") continue; }
        if (spec.type === "string" && typeof v !== "string") return sendErr(400, `${p} 需要字符串`);
        state.values[p] = v;
        updated.push(p);
      }
      return send(200, { ok: true, updated });
    });
    return;
  }

  // ---- POST /scan/submit ----
  if (req.method === "POST" && parts.length === 2 && parts[0] === "scan" && parts[1] === "submit") {
    if (!checkKey()) return;
    // 原始头快照（Node 自动解 chunked，故只能从头判断客户端是否规范带 CL）
    state.lastScanSubmit = {
      contentLength: req.headers["content-length"] ?? null,
      transferEncoding: req.headers["transfer-encoding"] ?? null,
      bodyBytes: null,
    };
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      if (state.lastScanSubmit) state.lastScanSubmit.bodyBytes = Buffer.byteLength(b, "utf-8");
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "bad body"); }
      const files = body.files;
      if (!Array.isArray(files) || !files.length) return sendErr(400, "files 需要非空数组");
      for (const f of files) {
        if (typeof f !== "string" || !(/^(\/|[A-Za-z]:[\\/])/.test(f))) return sendErr(400, `非法路径: ${f}`);
      }
      // e2e 缝隙：路径含 __notfound__ → 400「文件不存在」（模拟远程 serve 读不到客户端本机路径；
      // 与真实 serve validate_submit_files 同形，供「提交 400 回退本机提取上传」用例触发）
      const nf = files.find((f) => f.includes("__notfound__"));
      if (nf) return sendErr(400, `文件不存在: ${nf.split("/").pop()}`);
      if (state.omitJobId) return send(201, { ok: true, files: files.length });
      const token = req.headers["x-request-id"];
      if (token && state.requests.has(token)) {
        const jobId = state.requests.get(token);
        return state.jobs.has(jobId) ? send(201, { ok: true, job_id: jobId, files: files.length })
          : sendErr(409, "request-uncertain-or-lost");
      }
      // 主任务（batch）：body 带 batch → 单 job 多文件 pending 起步（tick 每 job 晋升 1 个，串行；非 batch 保持旧口径）
      const batchId = body.batch_id || null;
      const batchLabel = body.batch_label || null;
      const j = jobOf(files.map((p) => makeTask(p, { status: batchId ? "pending" : "running", message: batchId ? "排队中" : "已入队" })), { source_kind: "local", label: `文件夹扫描 · ${files.length} 项`, batch_id: batchId, batch_label: batchLabel });
      if (token) state.requests.set(token, j.id);
      if (state.loseNextAdmission) { state.loseNextAdmission = false; return res.destroy(); }
      return send(201, { ok: true, job_id: j.id, files: files.length });
    });
    return;
  }

  // ---- POST /jobs/pause|resume（用户面队列暂停，mock 无队列：冻结全部在途）----
  // ---- POST /storage/cleanup（与 serve 同形：按分类清理，返回释放字节 / 删除数）----
  if (req.method === "POST" && parts.length === 2 && parts[0] === "storage" && parts[1] === "cleanup") {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => {
      let body;
      try { body = JSON.parse(b || "{}"); } catch { return sendErr(400, "body 不是合法 JSON"); }
      const cats = body.categories === undefined ? STORAGE_KEYS.slice() : body.categories;
      if (!Array.isArray(cats) || !cats.length) return sendErr(400, "categories 需要非空数组");
      for (const c of cats) if (!STORAGE_KEYS.includes(c)) return sendErr(400, `不支持的分类: ${c}`);
      const results = [];
      let freed = 0, deleted = 0, skipped = 0;
      for (const key of STORAGE_KEYS) {
        const cat = state.storage.categories.find((x) => x.key === key);
        let f = 0, d = 0;
        if (cats.includes(key) && cat) {
          f = cat.bytes; d = cat.items;
          cat.bytes = 0; cat.items = 0;
        }
        results.push({ key, label: cat ? cat.label : key, freed_bytes: f, deleted: d, skipped: 0 });
        freed += f; deleted += d;
      }
      return send(200, { ok: true, categories: results, freed_bytes: freed, deleted, skipped, usage: storageUsage() });
    });
    return;
  }

  // ---- POST /jobs/pause|resume（用户面队列暂停，mock 无队列：冻结全部在途）----
  if (req.method === "POST" && parts.length === 2 && parts[0] === "jobs" && (parts[1] === "pause" || parts[1] === "resume")) {
    const changed = parts[1] === "pause" ? !state.queuePaused : state.queuePaused;
    state.queuePaused = parts[1] === "pause";
    return send(200, { ok: true, paused: state.queuePaused, changed });
  }

  // ---- POST /jobs/cleanup（与 serve 0.2.13 progress_api 同形：仅删终态，返回 removed）----
  if (req.method === "POST" && parts.length === 2 && parts[0] === "jobs" && parts[1] === "cleanup") {
    let removed = 0;
    for (const [id, j] of [...state.jobs]) {
      if (j.finished != null) { state.jobs.delete(id); removed += 1; }
    }
    return send(200, { ok: true, removed });
  }

  // ---- POST /jobs/<id>/pause|resume（单任务挂起）----
  if (req.method === "POST" && parts.length === 3 && parts[0] === "jobs" && (parts[2] === "pause" || parts[2] === "resume")) {
    const j = state.jobs.get(parts[1]);
    if (!j) return sendErr(404, "job not found（任务不存在或已过期）");
    const finished = j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status));
    if (finished) return sendErr(409, "任务已结束，无需操作");
    if (parts[2] === "pause") {
      if (j.files.some((t) => t.status === "running")) {
        return sendErr(409, "任务运行中（仅排队任务可挂起，运行中请用取消）");
      }
      j.paused = true;
      return send(200, { ok: true, job_id: parts[1], status: "paused" });
    }
    if (!j.paused) return sendErr(409, "任务未在挂起状态");
    j.paused = false;
    return send(200, { ok: true, job_id: parts[1], status: "resumed" });
  }

  // ---- POST /jobs/<id>/cancel（与 serve 0.2.12 progress_api 同形：404/409/200 canceled|canceling）----
  if (req.method === "POST" && parts.length === 3 && parts[0] === "jobs" && parts[2] === "cancel") {
    const j = state.jobs.get(parts[1]);
    if (!j) return sendErr(404, "job not found（任务不存在或已过期）");
    if (j.finished != null) return sendErr(409, "任务已结束，无需取消");
    if (j.cancel_requested) {
      // 幂等：已受理过取消 → 直接回当前收口状态
      const settled = j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status));
      return send(200, { ok: true, job_id: j.id, status: settled ? "canceled" : "canceling" });
    }
    j.cancel_requested = true;
    if (!j.files.some((t) => t.status === "running")) {
      // 全 pending（排队中）：立即收尾
      for (const t of j.files) {
        if (t.status === "pending") {
          t.status = "canceled";
          t.message = "已取消";
          t.finished = Date.now() / 1000;
          t.eta_s = null;
        }
      }
      j.finished = Date.now() / 1000;
      return send(200, { ok: true, job_id: j.id, status: "canceled" });
    }
    // 有 running：检查点中止，下轮 tick 收口
    return send(200, { ok: true, job_id: j.id, status: "canceling" });
  }

  // ---- POST /jobs/batch/<id>/pause|resume|cancel（主任务；恒 200：该 serve 未持有该 batch 也照记标记，与 serve 一致）----
  if (req.method === "POST" && parts.length === 4 && parts[0] === "jobs" && parts[1] === "batch"
      && (parts[3] === "pause" || parts[3] === "resume" || parts[3] === "cancel")) {
    const bid = decodeURIComponent(parts[2]);
    if (parts[3] === "pause") {
      const changed = !state.batchPaused.has(bid);
      state.batchPaused.add(bid);
      return send(200, { ok: true, batch_id: bid, changed, paused: true });
    }
    if (parts[3] === "resume") {
      const changed = state.batchPaused.has(bid);
      state.batchPaused.delete(bid);
      return send(200, { ok: true, batch_id: bid, changed, paused: false });
    }
    // cancel：batch 内 PENDING 文件 → CANCELED（在跑不动，复刻 serve batch_cancel）；同时清暂停标记
    let canceledJobs = 0, canceledFiles = 0;
    for (const j of state.jobs.values()) {
      if (j.batch_id !== bid) continue;
      let touched = 0;
      for (const t of j.files) {
        if (t.status === "pending") {
          t.status = "canceled";
          t.message = "主任务已取消";
          t.finished = Date.now() / 1000;
          t.eta_s = null;
          touched++;
        }
      }
      if (touched) { canceledFiles += touched; }
      if (j.files.every((t) => ["done", "skipped", "canceled", "error"].includes(t.status))) {
        if (touched) canceledJobs += 1; // 对齐 serve：仅本次取消致 job 终态才计 canceled_jobs
        if (j.finished == null) j.finished = Date.now() / 1000;
      }
    }
    state.batchPaused.delete(bid);
    return send(200, { ok: true, batch_id: bid, canceled_jobs: canceledJobs, canceled_files: canceledFiles });
  }

  // ---- POST /jobs/<id>/archive/retranslate?index=N（归档仅重译：跳过识别，下一 tick 完成）----
  if (req.method === "POST" && parts.length === 4 && parts[0] === "jobs"
      && parts[2] === "archive" && parts[3] === "retranslate") {
    const j = state.jobs.get(parts[1]);
    if (!j) return sendErr(404, "job not found（任务不存在或已过期）");
    const idx = Number(url.searchParams.get("index") || "0");
    const t = j.files[idx];
    if (!t) return sendErr(400, "index 超出任务文件范围");
    const modes = Array.isArray(t.archive_modes) ? t.archive_modes : [];
    if (!modes.length) return sendErr(409, "该任务没有可重译的归档（旧任务或未生成归档）");
    if (t.status !== "done") return sendErr(409, "任务尚未完成，无法重译");
    if (t.retranslate_state === "running") return sendErr(409, "该任务正在重译中，请稍候");
    t.status = "running";
    t.phase = "translating";
    t.progress = 0;
    t.message = "重译中";
    t.phase_detail = "重译中";
    t.retranslate_state = "running";
    t.retranslate_error = null;
    t.finished = null;
    j.finished = null;
    j.cancel_requested = false;
    return send(202, { ok: true, job_id: j.id, index: idx, state: "running" });
  }

  // ---- POST /jobs/<id>/retry ----
  if (req.method === "POST" && parts.length === 3 && parts[0] === "jobs" && parts[2] === "retry") {
    const j = state.jobs.get(parts[1]);
    if (!j) return sendErr(404, "job not found（任务不存在或已过期）");
    const retriable = j.files.filter((t) => t.status === "skipped" || t.status === "error");
    if (!retriable.length) return sendErr(409, "no retryable file（无跳过或失败的文件可重试，或任务已过期）");
    const nj = jobOf(retriable.map((t) => makeTask(t.path, { status: "running", message: "重新生成" })), { source_kind: j.source_kind, label: j.label });
    return send(201, { ok: true, job_id: nj.id });
  }

  return sendErr(404, "not found");
});

server.listen(PORT, "127.0.0.1", () => console.log(`[mock-serve] http://127.0.0.1:${PORT} (key=${GOOD_KEY})`));
