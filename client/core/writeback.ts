// 完成写回对账决策（10-13-javscribe-client-writeback-guard；单测见 client/tests/unit/writeback.test.mjs）
// F2 背景（run10 A3 实锤）：旧逻辑只认同会话观测到的 running→done 转换
// （notifyJobChanges prev === "running"）；快任务（首次轮询已 done）或客户端重启后
// 首见的行（knownJobs 是内存态，重启即空 → prev=undefined）转换不可观测 →
// writeBackJobs 里登记的 job 永不写回。
// 对账式：每轮 reconcile 对「done + 已登记 + 门控通过」的行触发写回，不依赖转换观测。
// 幂等：调用方（maybeWriteBack）触发后消费登记（writeBackJobs.delete + watchWriteBack.delete），
// 后续轮次自然不再命中；本模块纯决策、不改状态。

/** 参与写回对账的行最小结构（JobRow 结构兼容） */
export interface WriteBackRowLite {
  engine: string;
  job_id?: string | null;
  file?: string;
  status: string;
}

/** writeBackJobs / watchWriteBack 的 key：engine|job_id（与 app.ts 登记口径一致） */
export function jobKey(engine: string, jobId: string): string {
  return engine + "|" + jobId;
}

export interface WriteBackGate {
  /** autoSave 开关（localStorage javweb_autosave；仅控制无本地源场景的既有行为） */
  autoSave: boolean;
  /** 已登记的 job key 集合（writeBackJobs；本地派发路径登记） */
  registered: ReadonlySet<string>;
  /** 本地源强制写回 key 集合（desktop：watch / 扫描 / 选择文件夹 / 单文件 / 换服务重跑） */
  forced: ReadonlySet<string>;
}

/**
 * 对账决策：本轮行中哪些应触发写回。
 * 触发条件 = 行 done + 已登记 +（autoSave 开 || 本地源强制）；
 * 不看 prev（knownJobs 记忆）——快任务 / 重启后首见的行（prev=undefined）同样写回（F2 兜底）。
 * 边界：非 done 终态（skipped/error/canceled）与无 job_id 的本机管线行不写回；
 * 他端任务（无本机登记）不写回（走既有 autoDownloadSrt 分支，由调用方按 canWriteBack 分流）。
 * 幂等：调用方触发后须从 registered / forced 删除 key，下轮自然不重复命中。
 */
export function pickWriteBackRows(rows: readonly WriteBackRowLite[], gate: WriteBackGate): WriteBackRowLite[] {
  const out: WriteBackRowLite[] = [];
  for (const r of rows) {
    if (r.status !== "done" || !r.job_id) continue;
    const key = jobKey(r.engine, r.job_id);
    if (!gate.registered.has(key)) continue;
    if (!gate.autoSave && !gate.forced.has(key)) continue;
    out.push(r);
  }
  return out;
}

// ---------------------------------------------------------------------------
// 输出命名与冲突（2027-01 单体化复检 P1-3）：
// 核心 Task DTO 已按 subtitle.output_mode / lang_tag / conflict 落盘（ja_only → .ja.srt），
// 客户端写回/下载必须同口径：语言标签来自任务回报的实际值，冲突按核心解析后的策略执行。
// 旧核心没有这些字段 → 回落 .zh.srt + 已存在即跳过（保持旧行为）。
// ---------------------------------------------------------------------------

/** 任务输出约定（JobRow 子集；字段缺失 = 旧核心） */
export interface TaskOutputLite {
  lang_tag?: string | null;
  output_mode?: string | null;
  conflict?: string | null;
}

const LANG_TAG_RE = /^[a-z0-9]{2,16}$/;

/** 实际输出语言标签：任务回报优先；ja_only 兜底 ja；其余回落 zh */
export function outputLangTag(t: TaskOutputLite): string {
  const raw = String(t.lang_tag ?? "").trim().toLowerCase();
  if (raw === "none") return "none";
  if (LANG_TAG_RE.test(raw)) return raw;
  return String(t.output_mode ?? "").trim().toLowerCase() === "ja_only" ? "ja" : "zh";
}

/** 输出后缀：<片名>.<语言>.srt；lang_tag=none 时不加标签 */
export function outputSuffix(t: TaskOutputLite): string {
  const tag = outputLangTag(t);
  return tag === "none" ? ".srt" : `.${tag}.srt`;
}

/**
 * 写回/下载文件名：<影片主名>.<语言>.srt。
 * 影片名本身就是 .srt（导入字幕转译）时，先去掉扩展名与自身语言标签，
 * 再按任务输出语言拼接（与原 srtOutName 同语义，避免叠两层标签）。
 */
export function writeBackName(videoName: string, t: TaskOutputLite): string {
  const base = String(videoName || "").replace(/.*[\\/]/, "");
  let stem = base.replace(/\.[^.]+$/, "");
  if (/\.srt$/i.test(base)) {
    stem = stem.replace(/\.(ja|jpn|jp|zh|chs|cht|en|bilingual)$/i, "");
    const tag = outputLangTag(t);
    if (tag !== "none") {
      const re = new RegExp(`\\.${tag}$`, "i");
      if (re.test(stem)) stem = stem.replace(re, "");
    }
  }
  return stem + outputSuffix(t);
}

/** 冲突策略：核心解析后的 skip/overwrite/rename；旧核心缺省 → skip（沿用旧「存在即跳过」） */
export function conflictPolicyOf(t: TaskOutputLite): "skip" | "overwrite" | "rename" {
  const raw = String(t.conflict ?? "").trim().toLowerCase();
  return raw === "overwrite" || raw === "rename" ? raw : "skip";
}

/** 写回目标是导入的 .srt 源文件本身时绝不覆盖（与核心 finalize 同规则） */
export function isSourceSrtTarget(videoName: string, targetName: string): boolean {
  const base = String(videoName || "").replace(/.*[\\/]/, "");
  return /\.srt$/i.test(base) && base === targetName;
}

/** 已存在目标时的动作：源字幕保护优先于覆盖策略 */
export function writeBackAction(
  videoName: string,
  targetName: string,
  exists: boolean,
  t: TaskOutputLite,
): "write" | "skip" | "rename" {
  if (!exists) return "write";
  if (isSourceSrtTarget(videoName, targetName)) return "rename";
  const policy = conflictPolicyOf(t);
  if (policy === "skip") return "skip";
  if (policy === "overwrite") return "write";
  return "rename";
}

/** 另存文件名：与核心 unique_target 同款 `name (2).srt` */
export function numberedSrtName(name: string, n: number): string {
  const suffix = /\.[^.]+$/.exec(name)?.[0] ?? ".srt";
  return `${name.slice(0, name.length - suffix.length)} (${n})${suffix}`;
}
