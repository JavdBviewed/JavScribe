// 共享领域类型（web / desktop 两形态共用，字段对齐工作台 /api/* 响应）

/** GET /api/health */
export interface Health {
  ok: boolean;
  app: string;
  version: string;
  engines: number;
  online: number;
}

/** GET /api/engines 单引擎（poller 快照） */
export interface Engine {
  name: string;
  url: string;
  online: boolean;
  /** 参与自动派发/健康统计（本地核心，或 JAVSCRIBE_ENGINES 显式指定的测试覆盖） */
  primary?: boolean;
  has_key?: boolean;
  version?: string | null;
  device?: string | null;
  jobs_running?: number;
  error?: string | null;
  /** 服务队列已挂起（serve 0.2.3+ /health.paused；旧服务无此字段） */
  paused?: boolean;
  /** 该服务当前处于 batch 暂停态的 batch_id 集合（/health.batch_paused；旧服务无此字段 = 空集） */
  batch_paused?: string[];
  /** 参与自动负载均衡（工作台 v0.2.11+；false 时不接收 auto 派发的新任务） */
  enabled?: boolean;
}

/** GET /api/jobs 展平行（running 优先 + created 降序，工作台侧已排好） */
/** 看板统计（/api/jobs/summary）：serve 累计终态计数 + 当前在途数 */
export interface JobSummary {
  running: number;
  done: number;
  skipped: number;
  failed: number;
  /** 本机管线已暂停的行数（工作台 0.2.10+；老工作台无此字段） */
  paused?: number;
  /** 全局暂停开关（本机管线闸 + 各服务队列的目标态） */
  paused_all?: boolean;
  /** 各服务队列实际挂起状态（name -> paused） */
  engines_paused?: Record<string, boolean>;
}

/** 客户端（本机工作台）并发设置：web 工作台 /api/client-config */
export interface ClientConfig {
  /** 音轨提取并发：本机同时跑 ffmpeg 的数量（1..8） */
  extract_workers: number;
  /** 转译并发（服务队列上限）：同时在途任务数，超出本机排队（1..16） */
  queue_cap: number;
  /** auto 均衡空闲显存阈值（GB）：最近采样空闲显存 < 此值的服务不收 auto 派发（0 = 不过滤）；0..16，缺省 5 */
  vram_free_min_gb?: number;
  /** 管线全局暂停（工作台持久化，重启不丢；与 /api/pause 联动） */
  pipeline_paused?: boolean;
  // ---- 扫描规则（客户端侧；规则跟客户端走、不跟引擎走，10-08 自「服务设置」归位） ----
  /** 视频扩展名（无点、小写）；缺省=内置默认列表 */
  scan_video_exts?: string[];
  /** 已有字幕判定后缀（带点，如 ".zh.srt"）；缺省=内置默认列表 */
  scan_subtitle_patterns?: string[];
  /** 是否进入子目录；缺省 true */
  scan_recurse?: boolean;
  /** 忽略小于该值（MB）：列表显示但不默认选中，0=不按大小过滤；缺省 200 */
  scan_min_size_mb?: number;
  /** 疑似已压字幕标记：文件名 token（整词、大小写不敏感）命中即视为已压字幕版（已内含字幕）；缺省 ["c"] */
  scan_has_sub_tokens?: string[];
  /** 疑似无字幕标记：文件名 token 命中显示「无字幕（名）」信息标；缺省空 */
  scan_no_sub_tokens?: string[];
}

export interface JobRow {
  engine: string;
  job_id?: string | null;
  /** 该行对应 job.files 中的序号（归档导出/重译用；无文件摘要行为 0） */
  task_index?: number;
  /** 归档可导出的模式（zh / bilingual / ja_only；旧任务或未归档 = 空数组） */
  archive_modes?: string[];
  /** 归档仅重译状态：running / error / canceled（空=无） */
  retranslate_state?: string | null;
  retranslate_error?: string | null;
  label?: string;
  file?: string;
  state?: string | null;
  status: string;
  phase?: string | null;
  progress?: number;
  position?: string;
  duration_s?: number | null;
  position_s?: number | null;
  phase_detail?: string | null;
  eta_s?: number | null;
  message?: string;
  created?: number | null;
  finished?: number | null;
  source_kind?: string | null;
  /** 服务任务被单任务挂起（serve 0.2.3+ /jobs 行字段；排队挂起时行 status 仍是 pending） */
  paused?: boolean;
  /** 主任务（batch）归属：同一提交（扫描/文件夹）的子任务共享 batch_id；单文件上传 = null（不套主任务壳） */
  batch_id?: string | null;
  /** 主任务标签（扫描目录名 / 文件夹名） */
  batch_label?: string | null;
  /** 该行所属主任务是否处于 batch 暂停态（serve 行=job.batch_id∈引擎 batch_paused；本机行=task.batch_id∈本地冻结集） */
  batch_paused?: boolean;
  /** 本机管线任务 id（仅工作台本机行：暂停/继续→重提取重提交用） */
  task_id?: string | null;
  /** 本机视频路径（仅本机扫描/监听行有；浏览器上传任务为 null → 无重试/继续按钮） */
  local_path?: string | null;
  /** serve 任务行的本机源视频路径（task.path 透传，desktop 直读提交才有；换服务重跑恢复源视频用，可能指向已删文件） */
  file_path?: string | null;
  /** 本地扫描任务：提交前检测到的字幕状态（external/embedded/named）——制作图「已有字幕」提示 */
  sub_status?: string | null;
  output_files?: string[];
  /** 任务实际输出语言标签（核心 Task DTO：ja_only→ja，其余 subtitle.lang_tag；旧核心缺省） */
  lang_tag?: string | null;
  /** 任务实际输出模式（zh / ja_only / bilingual；旧核心缺省） */
  output_mode?: string | null;
  /** 任务落位时实际生效的冲突策略（skip / overwrite / rename，auto 已解析；旧核心缺省） */
  conflict?: string | null;
  /** 本地扫描任务的字幕回写状态（工作台本机回写）：ok / skipped_exists / skipped / failed:… */
  writeback?: string | null;
  /** 任务归属（web 工作台口径）：true = 本客户端提交（本机管线行 / 本工作台提交的服务行）；
   *  false = 他端客户端提交的服务任务（可看进度 + 服务端操作，字幕不落回本机）；
   *  未定义 = 形态不区分归属（desktop / 旧版 API），前端按本机处理 */
  local?: boolean | null;
  /** 派发「行优先」pending 行（仅 renderer 态：批量提交即建行，serve 真行出现后让位删除） */
  dispatch_pending?: boolean;
  /** 派发账本行（仅 renderer 态：客户端本地子行账本恢复渲染用——服务端记录已不可见时
   *  按最后本地状态展示；服务端同 job_id 行可见时不出账本行，不双行） */
  ledger?: boolean;
  /** pending 行的稳定 key（无 job_id / created 会重建，供勾选、patch、取消定位） */
  pkey?: string;
  request_id?: string | null;
  /** 主任务暂停前的状态备份（「继续」时还原；renderer 态字段） */
  _prevStatus?: string;
}

/** GET /jobs/<id>/archive?index=N：任务归档可用模式与元信息 */
export interface ArchiveInfo {
  ok: boolean;
  job_id: string;
  index: number;
  available: boolean;
  modes: string[];
  cue_count?: number | null;
  meta?: {
    source?: string | null;
    mode?: string | null;
    target_lang?: string | null;
    created?: number | null;
    updated?: number | null;
  };
}

/** GET /api/uploads/{id}：提取→派发 两阶段任务 */
export interface UploadStatus {
  id: string;
  engine: string;
  name: string;
  size_mb: number;
  phase: "extracting" | "dispatching" | "done" | "error" | "paused";
  progress: number;
  created: number;
  finished?: number | null;
  audio_mb?: number | null;
  job_id?: string | null;
  error?: string | null;
  /** 服务端命中内容缓存（免上传；web 链路轮询可见） */
  cached?: boolean | null;
  /** 「扫描目录」任务：视频在本机（工作台部署机）的实际路径 */
  local_path?: string | null;
  /** 提交前检测到的字幕状态（external/embedded/named） */
  sub_status?: string | null;
  /** 本地字幕回写状态：ok / skipped_exists / skipped / failed:… */
  writeback?: string | null;
  /** 用户主动暂停（工作台 0.2.12+；区别于重启中断的 paused） */
  task_paused?: boolean;
  /** 主任务（batch）归属（客户端提交时透传；单文件 = null） */
  batch_id?: string | null;
  /** 主任务标签（扫描目录名 / 文件夹名） */
  batch_label?: string | null;
}

/** 主任务（batch）记录：客户端维度任务组（记录持久化在客户端；serve 只按 batch_id 记其持有子任务的暂停态） */
export interface BatchRecord {
  batch_id: string;
  /** 主任务标签（扫描目录名 / 文件夹名） */
  label?: string | null;
  created?: number | null;
  finished?: number | null;
  /** 服务名 -> job_id 列表（派发成功时登记；AUTO 已解析为真实服务名） */
  services?: Record<string, string[]>;
}

/** 主任务操作（暂停/继续/取消）结果：本机任务立即生效 + 各服务 fan-out 结果
 *  （离线/旧版服务 404 单条失败不阻塞整体，unsupported=服务版本过旧不支持主任务操作） */
export interface BatchOpResult {
  ok: boolean;
  batch_id: string;
  action: "pause" | "resume" | "cancel";
  engines: { engine: string; ok: boolean; unsupported?: boolean; error?: string; result?: Record<string, unknown> }[];
  local?: { frozen?: boolean; released?: boolean; canceled?: number };
}

/** 清理已完成 fan-out 结果（web 工作台 /api/jobs/cleanup 与 desktop jobsCleanup 同形；
 *  各服务独立返回：ok+removed / 离线 / 旧版 404 → unsupported，单条失败不阻塞整体） */
export interface CleanupJobsResult {
  ok: boolean;
  engines: { engine: string; ok: boolean; removed?: number; unsupported?: boolean; error?: string }[];
}

/** 服务端监控快照（serve 0.2.4+ GET /metrics/json → 工作台 /api/engines/{name}/metrics） */
export interface EngineMetricsGpu {
  present: boolean;
  name?: string | null;
  util_pct?: number | null;
  mem_used_mb?: number | null;
  mem_total_mb?: number | null;
}

export interface EngineMetricsJobs {
  running: number;
  queued: number;
  paused: number;
  done?: number;
  skipped?: number;
  failed?: number;
  canceled?: number;
}

export interface EngineMetricsHistoryPoint {
  ts: number;
  gpu_util: number | null;
  gpu_mem_used_mb: number | null;
  running: number;
  queued: number;
}

export interface EngineMetrics {
  ok: boolean;
  uptime_s?: number;
  paused?: boolean;
  model_loaded?: boolean;
  jobs?: EngineMetricsJobs;
  gpu?: EngineMetricsGpu | null;
  history?: EngineMetricsHistoryPoint[];
}

export interface MetricsResponse {
  ok: boolean;
  /** ok=true 时的快照 */
  metrics?: EngineMetrics;
  /** ok=false：unsupported（旧版服务无 /metrics/json）/ unreachable / 其他 */
  error?: string;
}

/** POST /api/jobs/bulk 单项结果 */
export interface BulkItem {
  key: string;
  ok: boolean;
  error?: string;
}

export interface BulkResult {
  ok: boolean;
  action: string;
  total: number;
  succeeded: number;
  failed: number;
  results: BulkItem[];
}

export type ConfigType = "bool" | "enum" | "list" | "int" | "float" | "secret" | "text";

/** 服务端 /config 展平后的单个设置项 */
export interface ProviderInfo {
  id: string;
  name: string;
  base_url: string;
  /** 已设置时为 "***"，否则为空串 */
  api_key: string;
  has_key: boolean;
}

export interface RoleBinding {
  provider: string;
  model: string;
}

export interface RolesConfig {
  transcription: RoleBinding;
  translation: RoleBinding;
  proofread: RoleBinding;
}

export interface ProvidersPayload {
  providers: ProviderInfo[];
  roles: RolesConfig;
}

export interface ProviderTestResult {
  ok: boolean;
  models?: string[];
  latency_ms?: number;
  error?: string;
}

export interface ProviderTranscriptionTestResult {
  ok: boolean;
  text?: string;
  segments?: { start: number; end: number; text: string; speaker?: string }[];
  latency_ms?: number;
  error?: string;
}

export interface ProviderTranslationTestResult {
  ok: boolean;
  source?: string;
  text?: string;
  latency_ms?: number;
  error?: string;
}

export interface ConfigItem {
  path: string;
  label: string;
  type: ConfigType;
  value: unknown;
  options?: string[];
  /** 帮助文案（服务端 v0.2.1+ 返回；旧服务端无此字段，前端用本地兜底） */
  hint?: string;
}

/** 本机占用分类键（GET /storage/usage；设置 → 存储与清理） */
export type StorageCategoryKey = "asr_cache" | "translation_cache" | "archive" | "temp";

/** 单个本机占用分类：字节数 + 条目数（识别/翻译缓存为表内容字节，归档/临时为文件字节） */
export interface StorageCategoryUsage {
  key: StorageCategoryKey;
  label: string;
  bytes: number;
  items: number;
  path: string;
}

/** GET /storage/usage：本机占用分类统计 */
export interface StorageUsage {
  ok: boolean;
  data_dir: string;
  inbox_dir: string;
  archive_dir: string;
  cache_db: string;
  total_bytes: number;
  categories: StorageCategoryUsage[];
}

/** POST /storage/cleanup：单个分类的清理结果 */
export interface StorageCleanupCategoryResult {
  key: StorageCategoryKey;
  label: string;
  freed_bytes: number;
  deleted: number;
  skipped: number;
}

/** POST /storage/cleanup：清理结果（释放空间 / 删除数 / 跳过受保护项） */
export interface StorageCleanupResult {
  ok: boolean;
  categories: StorageCleanupCategoryResult[];
  freed_bytes: number;
  deleted: number;
  skipped: number;
  usage?: StorageUsage;
}

/** 目录扫描命中的单个文件 */
export interface ScanItem {
  path: string;
  name: string;
  size: number;
  has_subtitle: boolean;
  subtitle?: string | null;
  /** 字幕状态：external（外部 srt）/ named（文件名 C 版）/ embedded（主动检查结果）/ none */
  subtitle_status?: "external" | "named" | "embedded" | "none";
  /** 内嵌字幕轨语言（仅主动检查后返回；普通扫描为空） */
  embedded_langs?: string[];
  /** 是否已读取视频内容检查内嵌字幕；普通目录扫描固定为 false */
  embedded_checked?: boolean;
  /** 低于 scan.min_size_mb：列表显示但不默认选中（显式勾选仍可提交） */
  too_small?: boolean;
  /** 兼容旧响应字段；普通目录扫描不会执行 ffprobe，因此固定为 false */
  probe_failed?: boolean;
  /** 文件名命中「疑似已压字幕标记」列表（整词、大小写不敏感；双列表同时命中时无字幕优先，此值为 false） */
  name_sub?: boolean;
  /** 文件名命中「疑似无字幕标记」列表（整词、大小写不敏感；仅信息标） */
  name_no_sub?: boolean;
  /** name_sub 命中的具体标记（UI tooltip 展示；未命中为 null） */
  name_sub_token?: string | null;
  /** name_no_sub 命中的具体标记（UI tooltip 展示；未命中为 null） */
  name_no_sub_token?: string | null;
  /** 扫描×已完成任务对账命中（0.2.47）：匹配到的任务 job_id。非空=「已生成未落盘」
   *  （已有 done 结果、可直接回写落盘，无需重新生成）；仅 desktop 形态给出回写入口 */
  reconciled_job_id?: string | null;
  /** 对账命中行的任务归属服务名（tag tooltip 展示，供用户核对防同名误配） */
  reconciled_engine?: string | null;
}

/** 扫描目录响应（web 形态 GET /api/scan/local?engine=&path=；desktop 为本地 serve /scan） */
export interface ScanTaskSnapshot {
  id: string;
  engine: string;
  path: string;
  resolved_path?: string | null;
  mapped?: boolean;
  status: "queued" | "running" | "paused" | "done" | "error" | "canceled";
  scanned: number;
  found: number;
  result?: ScanResult | null;
  error?: string | null;
  created?: number;
  updated?: number;
  finished?: number | null;
}

export interface ScanResult {
  items: ScanItem[];
  mapped?: boolean;
  path?: string;
  truncated?: boolean;
  /** 生效的 scan.min_size_mb（MB；客户端侧规则） */
  min_size_mb?: number;
  /** 生效的「疑似已压字幕标记」列表（整词、大小写不敏感） */
  has_sub_tokens?: string[];
  /** 生效的「疑似无字幕标记」列表（整词、大小写不敏感） */
  no_sub_tokens?: string[];
  /** 普通扫描不会读取视频内容；内嵌字幕需要单独检查 */
  embedded_checked?: boolean;
  probe_errors?: string[];
}

/** GET /api/fs/read-srt：字幕预览内容（只放行字幕扩展名 ≤2MB） */
export interface SrtReadResult {
  path: string;
  name: string;
  size_mb: number;
  text: string;
}

/** 目录浏览条目（web 形态 GET /api/fs/browse） */
export interface FsBrowseEntry {
  name: string;
  is_dir: boolean;
  /** 文件大小 MB（仅文件） */
  size_mb?: number | null;
}

/** GET /api/fs/browse：客户端部署机目录浏览快照 */
export interface FsBrowseResult {
  ok: boolean;
  path: string;
  /** 上级目录；根目录为 "" */
  parent: string;
  home: string;
  entries: FsBrowseEntry[];
  /** 超过 4000 项被截断 */
  truncated?: boolean;
}

/** GitHub Release 条目（/api/update 版本对比用） */
export interface UpdateRelease {
  version: string;
  name: string;
  body: string;
  url: string;
  published_at: string | null;
}

/** GET /api/update：工作台版本对比快照 */
/** 最新服务端 Release（tag serve-v*；version 为纯版本号，如 0.2.6） */
export interface ServeRelease {
  version: string;
  url: string;
}

export interface UpdateInfo {
  enabled: boolean;
  /** 当前工作台版本 */
  current: string;
  /** 最新服务端 Release（tag serve-v*；服务端无自有界面，新版本提示由前端展示） */
  latest_app: UpdateRelease | null;
  /** 最新桌面端 Release（tag client-v*） */
  latest_client: UpdateRelease | null;
  /** 工作台或任一已登记服务落后于最新镜像 */
  has_update: boolean;
  /** 一键复制的更新命令（两种部署形态） */
  commands: { docker: string; source: string };
  last_error: string | null;
  last_checked: number | null;
}

/** 服务端组件就绪状态（serve 0.2.6+ GET /ready） */
export type ReadyStatus = "ok" | "warn" | "fail" | "off";

export interface ReadyItem {
  key: string;
  label: string;
  status: ReadyStatus;
  detail?: string;
  /** 是否计入整体就绪判定 */
  required?: boolean;
}

export interface ReadinessReport {
  ok: boolean;
  /** 所有 required 项均 ok */
  ready: boolean;
  version: string;
  device: string;
  /** 生效的外网代理（凭据已掩码）；null = 直连 */
  proxy: string | null;
  items: ReadyItem[];
}

/** 工作台 GET /api/engines/{name}/ready 代理结果：ok=false 时 error=unsupported（旧 serve）/unreachable 等 */
export interface ReadinessPayload {
  ok: boolean;
  error?: string;
  ready?: ReadinessReport;
}
