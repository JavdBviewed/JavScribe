// desktop 形态 transport：renderer → IPC（window.javDesktop）→ main 进程直连字幕服务。
// 与 transport-web 同接口（core/transport.ts），UI 无感：
//   - t-call 方法 1:1 映射 main 的 switch（错误文案在 main 侧已对齐工作台）
//   - 上传走 main 流式 PUT（httpPutBytes），字节进度经 t-progress 事件回推
//   - 上传状态本地自持（UploadStatus Map）：201 受理即 done+job_id
//     （web 形态的 extracting 阶段 = 服务端提取音轨；desktop 本地提取已前置，
//      整片直传的服务端提取进度在任务看板呈现）
//   - 无 _localPath 的合成 File（e2e setInputFiles 场景）走 data 通道读全量字节

import { TransportError, type PauseAllResult, type Transport, type UploadDispatch, type UploadProgress } from "../core/transport";
import type {
  ArchiveInfo, BatchOpResult, BatchRecord, ClientConfig, ConfigItem, Engine, Health, JobRow, JobSummary, MetricsResponse, ProviderTestResult, ProviderTranscriptionTestResult, ProviderTranslationTestResult, ProvidersPayload, ReadinessPayload, RolesConfig, ScanResult, ScanTaskSnapshot, UpdateInfo, UploadStatus,
  StorageCleanupResult, StorageUsage,
} from "../core/types";
import type { JavDesktop, UploadDispatchResult } from "../core/desktop-bridge";

/** preload 实际暴露的窗口对象（JavDesktop + 上传通道） */
export interface DesktopBridge extends JavDesktop {
  upload: {
    audio(args: { id: string; engine: string; name: string; opusPath?: string; data?: Uint8Array; batchId?: string; batchLabel?: string; rerun?: boolean; requestId?: string }): Promise<UploadDispatchResult>;
    file(args: { id: string; engine: string; name: string; ext: string; localPath?: string; data?: Uint8Array; batchId?: string; batchLabel?: string; requestId?: string }): Promise<UploadDispatchResult>;
  };
}

const desktop: DesktopBridge = (window as unknown as { javDesktop: DesktopBridge }).javDesktop;

function call<T = unknown>(method: string, ...args: string[]): Promise<T> {
  return desktop.call(method, args).then((r) => {
    if (!r.ok) throw new TransportError(r.error || "未知错误", !!r.network, r.code);
    return r.data as T;
  });
}

const toMb = (bytes: number): number => Math.round(bytes / 1048576);
const extOf = (name: string): string => (name.split(".").pop() || "mp4").toLowerCase();
/** 主任务（batch）归属参数：透传给 main 的上传通道（batchQ/batchUpsert 记账用） */
const batchArgs = (batch?: { id: string; label?: string }): { batchId?: string; batchLabel?: string } =>
  (batch ? { batchId: batch.id, batchLabel: batch.label || "" } : {});

/** 引擎 name→url 缓存（getResultUrl 是同步接口，listEngines 时填充） */
const urlCache = new Map<string, string>();

// ---------- 上传状态本地自持（pollUpload 1s 轮询 getUpload） ----------
const uploads = new Map<string, UploadStatus>();

/** 发起上传：注册状态 + 订阅字节进度，201 受理 → done+job_id */
function dispatchUpload(
  file: File,
  engine: string,
  invoke: (id: string) => Promise<UploadDispatchResult>,
  onProgress: UploadProgress,
  extra?: Partial<UploadStatus>,
): Promise<UploadDispatch> {
  const id = crypto.randomUUID();
  const status: UploadStatus = {
    id,
    engine,
    name: file.name,
    size_mb: toMb(file.size),
    phase: "dispatching",
    progress: 0,
    created: Date.now() / 1000,
    ...extra,
  };
  uploads.set(id, status);
  const off = desktop.onTProgress((p) => {
    if (p.id !== id) return;
    status.progress = p.total ? Math.min(1, p.loaded / p.total) : 0;
    onProgress(p.loaded, p.total, status.progress * 100);
  });
  return invoke(id).then((r) => {
    if (r.ok) {
      Object.assign(status, {
        phase: "done", progress: 1, finished: Date.now() / 1000, job_id: r.job_id || "",
      });
      return { ok: true as const, uploadId: id, sizeMb: toMb(file.size), cached: r.cached === true };
    }
    Object.assign(status, {
      phase: "error", error: r.error || "上传失败", finished: Date.now() / 1000,
    });
    return { ok: false as const, error: r.error || "上传失败", network: r.network };
  }).finally(off);
}

function localPathOf(f: File): string {
  const lp = (f as File & { _localPath?: string })._localPath;
  if (lp) return lp;
  try { return desktop.filePath(f) || ""; } catch { return ""; }
}

export const desktopTransport: Transport = {
  getHealth: () => call<Health>("getHealth"),

  async listEngines() {
    const list = await call<Engine[]>("listEngines");
    for (const e of list) urlCache.set(e.name, e.url);
    return list;
  },

  addEngine: (name, url, apiKey) => call("addEngine", name, url, apiKey || ""),
  updateEngine: (oldName, name, url, apiKey) => call("updateEngine", oldName, name, url, apiKey || ""),
  getEngineKey: (name) => call<{ api_key: string }>("getEngineKey", name),
  deleteEngine: (name) => call("deleteEngine", name),
  putEngineKey: (name, apiKey) => call("putEngineKey", name, apiKey),
  // 「参与自动均衡」开关：desktop 形态本地持久化（main EngineStore；auto 解析在客户端侧）
  setEngineEnabled: (name, enabled) => call("setEngineEnabled", name, String(enabled)),
  // 手动重探测所有服务（绕过 main 3s TTL 快照）
  refreshEngines: () => call<Engine[]>("refreshEngines"),
  listJobs: () => call<JobRow[]>("listJobs"),

  // 桌面端更新走 main 进程 electron-updater（window.javDesktop.update.*），
  // 此占位恒 disabled，UI 桌面分支不会调用
  getUpdate: () =>
    Promise.resolve({
      enabled: false, current: "", latest_app: null, latest_client: null,
      has_update: false, commands: { docker: "", source: "" },
      last_error: null, last_checked: null,
    }),

  getResultUrl(engine, jobId) {
    const e = urlCache.get(engine);
    return e ? e + "/jobs/" + encodeURIComponent(jobId) + "/result" : "";
  },

  async getResultData(engine, jobId) {
    const r = await desktop.call("getResultData", [engine, jobId]);
    if (!r.ok || !(r.data instanceof Uint8Array)) return null;
    const u = r.data;
    return u.buffer.slice(u.byteOffset, u.byteOffset + u.byteLength) as ArrayBuffer;
  },

  getArchiveUrl(engine, jobId, index, mode) {
    const e = urlCache.get(engine);
    return e
      ? e + "/jobs/" + encodeURIComponent(jobId) + "/archive/" + encodeURIComponent(mode)
        + "?index=" + encodeURIComponent(String(index))
      : "";
  },

  getArchiveInfo: (engine, jobId, index) =>
    call<ArchiveInfo>("getArchiveInfo", engine, jobId, String(index)),

  retranslateJob: (engine, jobId, index) =>
    call<{ state: string }>("retranslateJob", engine, jobId, String(index)),

  retryJob: (engine, jobId) => call<{ jobId: string }>("retryJob", engine, jobId),
  cancelJob: (engine, jobId) => call<{ status: string }>("cancelJob", engine, jobId),
  getConfig: (name) => call<ConfigItem[]>("getConfig", name),
  getStorageUsage: (name) => call<StorageUsage>("getStorageUsage", name),
  cleanupStorage: (name, categories) => call<StorageCleanupResult>("cleanupStorage", name, JSON.stringify(categories)),
  getProviders: (name) => call<ProvidersPayload>("getProviders", name),
  saveProvider: (name, provider) => call<ProvidersPayload>("saveProvider", name, JSON.stringify(provider)),
  deleteProvider: (name, id) => call<ProvidersPayload>("deleteProvider", name, id),
  testProvider: (name, probe) => call<ProviderTestResult>("testProvider", name, JSON.stringify(probe)),
  testTranscription: (name, probe) => call<ProviderTranscriptionTestResult>("testTranscription", name, JSON.stringify(probe)),
  testTranslation: (name, probe) => call<ProviderTranslationTestResult>("testTranslation", name, JSON.stringify(probe)),
  putRoles: (name, roles) => call<{ roles: RolesConfig }>("putRoles", name, JSON.stringify(roles)),
  getClientConfig: () => call<ClientConfig>("getClientConfig"),
  putClientConfig: (cfg) => call("putClientConfig", JSON.stringify(cfg)),
  // 就绪自检：main 侧把错误包装进 payload（ok=false），不 throw，UI 降级展示
  // 就绪自检：main 侧错误已包进 payload（不 throw），这里解包 IPC 外层 {ok,data}
  getReadiness: async (name) => {
    const r = await desktop.call("getReadiness", [name]);
    return (r.ok ? r.data : { ok: false, error: r.error || "unreachable" }) as ReadinessPayload;
  },

  // 监控快照（serve 0.2.4+；旧版服务 404 → ok=false unsupported，UI 降级小字提示）
  engineMetrics: (name) => call<MetricsResponse>("engineMetrics", name),
  putConfig: (name, values) => call("putConfig", name, JSON.stringify(values)),

  async uploadFile(file, engine, onProgress, batch) {
    const localPath = localPathOf(file);
    const bArgs = batchArgs(batch);
    const requestId = (file as File & { _javRequestId?: string })._javRequestId;
    return dispatchUpload(file, engine, (id) =>
      localPath
        ? desktop.upload.file({ id, engine, name: file.name, ext: extOf(file.name), localPath, requestId, ...bArgs })
        : desktop.upload.file({
            id, engine, name: file.name, ext: extOf(file.name),
            data: new Uint8Array(0), requestId,
            ...bArgs,
          }),
      onProgress,
    );
  },

  async uploadAudio(file, engine, audio, onProgress, batch) {
    const b = audio as Blob & { _javOpusPath?: string; _javOpusSize?: number };
    const extra: Partial<UploadStatus> = b._javOpusSize != null
      ? { audio_mb: b._javOpusSize / 1048576 }
      : {};
    const bArgs = batchArgs(batch);
    const requestId = (file as File & { _javRequestId?: string })._javRequestId;
    return dispatchUpload(file, engine, async (id) => {
      const rerun = (file as File & { _javRerun?: boolean })._javRerun === true;
      if (b._javOpusPath) {
        return desktop.upload.audio({ id, engine, name: file.name, opusPath: b._javOpusPath, rerun, requestId, ...bArgs });
      }
      return desktop.upload.audio({
        id, engine, name: file.name, rerun,
        data: new Uint8Array(await audio.arrayBuffer()), requestId,
        ...bArgs,
      });
    }, onProgress, extra);
  },

  async getUpload(id) {
    const st = uploads.get(id);
    if (!st) throw new TransportError("upload 不存在（已过期或 id 无效）");
    return { ...st };
  },

  // Desktop 的扫描必须在客户端主进程执行：服务端只负责模型处理，不能替客户端扫描路径。
  // 旧 scan 保留兼容（代理 serve /scan）；新 UI 优先使用可持久化的后台扫描任务。
  // 扫描规则来自本机 client-config.json（userData），服务离线也可扫。
  scan: (name, p) => call<ScanResult>("scan", name, p),
  startScanTask: async (name: string, p: string) =>
    call<ScanTaskSnapshot>("startScanTask", name, p),
  listScanTasks: () => call<ScanTaskSnapshot[]>("listScanTasks"),
  getScanTask: (id: string) => call<ScanTaskSnapshot>("getScanTask", id),
  pauseScanTask: (id: string) => call<ScanTaskSnapshot>("pauseScanTask", id),
  resumeScanTask: (id: string) => call<ScanTaskSnapshot>("resumeScanTask", id),
  cancelScanTask: (id: string) => call<ScanTaskSnapshot>("cancelScanTask", id),
  // 字幕预览：desktop 形态字幕文件在本机，走 IPC 直读（main 侧校验扩展名/大小）
  readSrt: (p) => desktop.readSrt(p),
  // batch 参数以 JSON 串透传 main（call 通道全字符串参）
  submitScan: (name, files, _sub, batch, requestId) =>
    call<{ files: number; jobId: string }>("submitScan", name, JSON.stringify(files),
      batch ? JSON.stringify(batch) : "", requestId || ""),
  lookupRequest: (engine, requestId, oldJobId) =>
    call<{ status: "accepted" | "lost" | "uncertain" | "unsupported"; jobId?: string }>(
      "lookupRequest", engine, requestId, oldJobId || ""),
  // 主任务操作：main 直连所有已登记服务 fan-out（单服务失败不 throw，逐条返回）
  batchOp: (action, batchId) => call<BatchOpResult>("batchOp", action, batchId),
  // 主任务记录列表（main 进程 batches.json，created 降序）
  listBatches: () => call<BatchRecord[]>("listBatches"),
  // 手动清除单条主任务记录（main 进程 batches.json；孤儿行「清除」入口）
  batchClear: (batchId) => call<{ ok: boolean }>("batchClear", batchId),
  // 写回登记镜像（B）：main 进程磁盘同步镜像（renderer localStorage 异步落盘，SIGKILL 丢最后一次写入）
  saveWriteBackMirror: (json) => { void call("saveWriteBackMirror", json); },
  loadWriteBackMirror: async () => (await call<string>("loadWriteBackMirror")) || null,
  saveLedgerMirror: (json) => { void call("saveLedgerMirror", json); },
  loadLedgerMirror: async () => (await call<string>("loadLedgerMirror")) || null,
  fsExists: async (p) => (await call<boolean>("fsExists", p)) === true,
  // 全局暂停/继续（桌面形态）：本机管线闸 + 全部已登记服务队列扇出，单端失败逐条降级不 throw
  pauseAll: (paused) => call<PauseAllResult>("pauseAll", String(paused)),
  // 看板统计（口径对齐工作台 /api/jobs/summary；pauseAll 按钮方向依赖 paused_all）
  listJobsSummary: () => call<JobSummary>("listJobsSummary"),
  cleanupFinishedJobs: () => call<import("../core/types").CleanupJobsResult>("jobsCleanup"),
};
