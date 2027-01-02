// transport 抽象：UI 只依赖本接口，不感知请求走哪条链路。
//  - web 形态（transport-web）：fetch/XHR → 工作台 /api/*（FastAPI 聚合器，Key 藏服务端）
//  - desktop 形态（transport-desktop，二期）：main 进程直连服务 + spawn ffmpeg + fs 写回
//
// 错误约定：失败时 throw Error，e.message 为可直接展示给用户的文案
// （服务端 detail 优先，否则 "HTTP <status>" / "网络错误"）；e.network === true 表示网络层失败。

import type {
  BatchOpResult, BatchRecord, ConfigItem, Engine, Health, JobRow, ReadinessPayload, ScanResult,
  StorageCleanupResult, StorageUsage, UpdateInfo, UploadStatus,
} from "./types";

export type UploadProgress = (loadedBytes: number, totalBytes: number, pct: number) => void;

/** 全局暂停/继续时单个引擎的执行结果（工作台 /api/pause 返回） */
export interface PauseEngineResult {
  engine: string;
  ok: boolean;
  /** ok 时：该服务队列挂起后的实际状态 */
  paused?: boolean;
  /** 失败文案（离线 / 版本过旧不支持等） */
  error?: string;
}

/** POST /api/pause 受理结果：本机管线立即生效 + 各在线服务队列代理结果 */
export interface PauseAllResult {
  ok: boolean;
  /** 本机管线当前暂停态（持久化） */
  paused: boolean;
  engines: PauseEngineResult[];
}

/** 上传（整片/音频）受理结果：202 → ok；非 202 → 错误文案。cached=服务端命中内容缓存（免上传） */
export type UploadDispatch =
  | { ok: true; uploadId: string; sizeMb: number; cached?: boolean }
  | { ok: false; error: string; network?: boolean };

export class TransportError extends Error {
  network = false;
  code: string | null = null;
  constructor(message: string, network = false, code?: string | null) {
    super(message);
    this.name = "TransportError";
    this.network = network;
    this.code = code ?? null;
  }
}

export interface Transport {
  /** 工作台健康（版本 + 在线数） */
  getHealth(): Promise<Health>;
  /** 引擎列表（poller 快照） */
  listEngines(): Promise<Engine[]>;
  /** 添加引擎；重名异址等 400 会 throw */
  addEngine(name: string, url: string, apiKey?: string): Promise<void>;
  /** 更新引擎（改名/改址/改 key）；成功返回后 UI 需自行 remap 写回登记/pending 行的服务名。
   *  仅 desktop 形态实现（本地 engines.json）；web 未实现 → UI 隐藏编辑入口 */
  updateEngine?(oldName: string, name: string, url: string, apiKey: string): Promise<void>;
  /** 读取本地登记的 API Key（编辑弹窗预填/查看）；仅 desktop 形态实现 */
  getEngineKey?(name: string): Promise<{ api_key: string }>;
  /** 删除引擎（幂等：不存在不抛） */
  deleteEngine(name: string): Promise<void>;
  /** 登记/更新 API Key */
  putEngineKey(name: string, apiKey: string): Promise<void>;
  /** 切换「参与自动负载均衡」：web 形态存工作台服务 store（v0.2.11+）；
   *  desktop 形态本地持久化（main EngineStore），auto 由客户端在派发时刻解析 */
  setEngineEnabled?(name: string, enabled: boolean): Promise<void>;
  /** 立即重新探测所有服务在线状态/版本/运行任务数（web 触发工作台 poller；desktop 绕过 3s 快照），
   *  返回与 listEngines 同形状；未实现则 UI 不显示「刷新状态」按钮 */
  refreshEngines?(): Promise<Engine[]>;
  /** 任务看板（poller 快照展平行） */
  listJobs(): Promise<JobRow[]>;
  /** 看板统计（web 工作台 /api/jobs/summary，serve 累计口径）；未实现则 UI 回退行计数 */
  listJobsSummary?(): Promise<import("./types").JobSummary>;
  /** srt 下载 URL（供 <a download> / 自动下载） */
  getResultUrl(engine: string, jobId: string): string;
  /** srt 二进制（写回源目录用）；非 2xx 返回 null，由调用方重试 */
  getResultData(engine: string, jobId: string): Promise<ArrayBuffer | null>;
  /** 任务归档指定模式的下载 URL（zh / bilingual / ja_only）；未实现则 UI 不显示导出菜单 */
  getArchiveUrl?(engine: string, jobId: string, index: number, mode: string): string;
  /** 任务归档模式列表与可用性（打开行菜单时校验；未实现则退回行内归档模式） */
  getArchiveInfo?(engine: string, jobId: string, index: number): Promise<import("./types").ArchiveInfo>;
  /** 按当前设置仅重译归档任务（跳过识别）；未实现则 UI 隐藏重译入口 */
  retranslateJob?(engine: string, jobId: string, index: number): Promise<{ state: string }>;
  /** 删旧字幕重新生成；失败 throw(detail) */
  retryJob(engine: string, jobId: string): Promise<{ jobId: string }>;
  /** 取消任务：排队立即收尾 / 运行中协作中止；已结束 throw("任务已结束，无需取消") */
  cancelJob(engine: string, jobId: string): Promise<{ status: string }>;
  /** 全局暂停/继续（web 工作台：本机管线闸 + 代理所有在线服务队列）；
   *  本机侧立即生效，服务侧逐个返回（离线/版本过旧不阻塞整体）；desktop 形态无此方法 */
  pauseAll?(paused: boolean): Promise<PauseAllResult>;
  /** 挂起单个服务任务（serve 0.2.3+；仅排队中可挂起，运行中 409）；失败 throw(detail) */
  pauseJob?(engine: string, jobId: string): Promise<{ ok: boolean; job_id: string; status: string }>;
  /** 恢复单个挂起的服务任务；失败 throw(detail) */
  resumeJob?(engine: string, jobId: string): Promise<{ ok: boolean; job_id: string; status: string }>;
  /** 主任务（batch）操作 暂停/继续/取消：本机任务立即生效 + fan-out 所有在线服务；
   *  单服务失败（离线/旧版 404）不 throw，engines 逐条列出；未实现则 UI 隐藏主任务操作按钮 */
  batchOp?(action: "pause" | "resume" | "cancel", batchId: string): Promise<BatchOpResult>;
  /** 主任务（batch）记录列表（created 降序；客户端侧持久化，已完成/已过期主任务对账用） */
  listBatches?(): Promise<BatchRecord[]>;
  /** 手动清除单条主任务记录（看板孤儿行「清除」入口）；失败 throw(detail)；未实现则 UI 隐藏按钮 */
  batchClear?(batchId: string): Promise<{ ok: boolean }>;
  /** 清理已完成任务：fan-out 所有在线服务（serve 0.2.13+；旧版 404 单条 unsupported 不 throw）；
   *  未实现则 UI 只清本机账本不 fan-out */
  cleanupFinishedJobs?(): Promise<import("./types").CleanupJobsResult>;
  /** 写回登记镜像（desktop）：main 进程把登记 JSON 同步落盘（renderer localStorage 异步落盘，
   *  SIGKILL 丢最后一次写入）；fire-and-forget 不 throw；web 形态未实现，登记仅走 localStorage */
  saveWriteBackMirror?(json: string): void;
  /** 读写回登记镜像（启动兜底：localStorage 丢失时合并灌回内存）；未实现 / 无镜像返回 null */
  loadWriteBackMirror?(): Promise<string | null>;
  /** 派发账本镜像（desktop）：同 saveWriteBackMirror 语义；web 形态未实现，账本仅走 localStorage */
  saveLedgerMirror?(json: string): void;
  /** 读派发账本镜像（启动兜底）；未实现 / 无镜像返回 null */
  loadLedgerMirror?(): Promise<string | null>;
  /** 文件是否存在（中断重跑前校验源文件；web 形态未实现，UI 门控跳过） */
  fsExists?(path: string): Promise<boolean>;
  /** 查派发请求的受理结果；旧服务端或索引过期不得由旧 job_id 推断新请求状态。 */
  lookupRequest?(engine: string, requestId: string, oldJobId?: string | null): Promise<{ status: "accepted" | "lost" | "uncertain" | "unsupported"; jobId?: string }>;
  /** 本机管线任务 重试/继续（error 或 已暂停，且本机视频仍在）：重提取音轨并重提交；失败 throw(detail) */
  rerunLocal?(taskId: string): Promise<{ ok: boolean; task_id: string }>;
  /** 本机管线任务暂停（仅排队/提取/派发阶段）；失败 throw(detail)；未实现则 UI 隐藏按钮 */
  pauseLocalTask?(taskId: string): Promise<{ ok: boolean; task_id: string; already?: boolean }>;
  /** 本机管线任务改派目的地服务（仅排队/已暂停，未提交服务；engine=auto 为派发时刻实时选最闲）；失败 throw(detail)；未实现则 UI 隐藏控件 */
  reassignLocal?(taskId: string, engine: string): Promise<{ ok: boolean; task_id: string; engine: string }>;
  /** 批量操作（400+ 场景）：pause/resume/retry/cancel/assign（assign 需 engine，仅本机排队/暂停行）；单条失败不 throw，结果逐条列出 */
  bulkJobs?(
    action: "pause" | "resume" | "retry" | "cancel" | "assign",
    taskIds: string[],
    jobs: { engine: string; job_id: string }[],
    engine?: string,
  ): Promise<import("./types").BulkResult>;
  /** 服务监控快照（GPU/显存/调度/1h 历史）；ok=false 表示旧版服务不支持或服务不可达 */
  engineMetrics?(name: string): Promise<import("./types").MetricsResponse>;
  /** 模型供应商列表与用途绑定（Key 打码） */
  getProviders?(name: string): Promise<import("./types").ProvidersPayload>;
  /** 新增/编辑供应商；api_key 留空表示保留原值 */
  saveProvider?(name: string, provider: { id?: string; name: string; base_url: string; api_key?: string }): Promise<import("./types").ProvidersPayload>;
  deleteProvider?(name: string, id: string): Promise<import("./types").ProvidersPayload>;
  /** 测试供应商连接并返回模型列表 */
  testProvider?(name: string, probe: { id?: string; name?: string; base_url?: string; api_key?: string }): Promise<import("./types").ProviderTestResult>;
  /** 用随包样例音频测试转写接口（验证模型名与 /audio/transcriptions 返回） */
  testTranscription?(name: string, probe: { id: string; model: string }): Promise<import("./types").ProviderTranscriptionTestResult>;
  /** 用固定日文例句测试中文翻译接口（验证 /chat/completions 与模型） */
  testTranslation?(name: string, probe: { id: string; model: string }): Promise<import("./types").ProviderTranslationTestResult>;
  /** 保存转写/翻译/校对用途绑定 */
  putRoles?(name: string, roles: import("./types").RolesConfig): Promise<{ roles: import("./types").RolesConfig }>;
  /** 服务端设置项；Key 错误/版本过旧等 throw(detail 或 "HTTP <status>") */
  getConfig(name: string): Promise<ConfigItem[]>;
  /** 组件就绪自检（serve 0.2.6+）；payload.ok=false 表示 unsupported/unreachable（UI 降级展示，不 throw） */
  getReadiness?(name: string): Promise<ReadinessPayload>;
  /** 保存设置；失败 throw(detail 或 "<status>") */
  putConfig(name: string, values: Record<string, unknown>): Promise<void>;
  /** 本机占用分类统计（serve /storage/usage；设置 → 存储与清理） */
  getStorageUsage?(name: string): Promise<StorageUsage>;
  /** 按分类清理本机占用（serve /storage/cleanup）；返回释放空间与删除数 */
  cleanupStorage?(name: string, categories: string[]): Promise<StorageCleanupResult>;
  /** 客户端（本机工作台）并发设置；web = /api/client-config，desktop = IPC（userData/client-config.json 独立落盘） */
  getClientConfig?(): Promise<import("./types").ClientConfig>;
  putClientConfig?(cfg: import("./types").ClientConfig): Promise<void>;
  /** 整片上传（带进度）；受理成功返回 uploadId 进入轮询。batch=主任务归属（扫描/文件夹提交生成；单文件不传） */
  uploadFile(file: File, engine: string, onProgress: UploadProgress, batch?: { id: string; label?: string }): Promise<UploadDispatch>;
  /** 音频（opus）上传（带进度）。batch=主任务归属（同上） */
  uploadAudio(file: File, engine: string, audio: Blob, onProgress: UploadProgress, batch?: { id: string; label?: string }): Promise<UploadDispatch>;
  /** 上传任务阶段轮询（extracting → dispatching → done/error） */
  getUpload(id: string): Promise<UploadStatus>;
  /** 版本对比（GitHub 最新 Release vs 当前版本）；失败 throw(detail) */
  getUpdate(): Promise<UpdateInfo>;
  /** 扫描客户端本机目录（web 形态：工作台部署所在机器；规则=本机 client config「扫描规则」组）；失败 throw(detail) */
  scan(name: string, path: string): Promise<ScanResult>;
  /** Web 形态后台扫描：立即返回 task id，刷新页面后仍可恢复查看。 */
  startScanTask?(name: string, path: string): Promise<import("./types").ScanTaskSnapshot>;
  listScanTasks?(): Promise<import("./types").ScanTaskSnapshot[]>;
  getScanTask?(id: string): Promise<import("./types").ScanTaskSnapshot>;
  pauseScanTask?(id: string): Promise<import("./types").ScanTaskSnapshot>;
  resumeScanTask?(id: string): Promise<import("./types").ScanTaskSnapshot>;
  cancelScanTask?(id: string): Promise<import("./types").ScanTaskSnapshot>;
  /** 扫描结果入队；web 形态返回 uploadIds（逐文件任务），desktop 返回 jobId；失败 throw
   *  subStatus：{path: subtitle_status} 提交前检测到的字幕状态（制作图提示展示用） */
  submitScan(name: string, files: string[], subStatus?: Record<string, string>, batch?: { id: string; label?: string }, requestId?: string): Promise<{ files: number; jobId?: string; uploadIds?: string[]; skipped?: string[] }>;
  /** 目录浏览（web 形态：客户端部署机 /api/fs/browse；desktop 形态无此方法，走原生对话框） */
  fsBrowse?(path: string): Promise<import("./types").FsBrowseResult>;
  /** 字幕预览：读字幕文件内容（web：/api/fs/read-srt；desktop：IPC 读本机文件） */
  readSrt(path: string): Promise<import("./types").SrtReadResult>;
}
