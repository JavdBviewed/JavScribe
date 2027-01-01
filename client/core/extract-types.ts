// 本地音轨提取契约（仅桌面形态：main 进程用系统 ffmpeg 执行）。
// 原先和浏览器 ffmpeg.wasm 实现放在 ui/extract.ts，单体化移除 Web 形态后单独留类型定义。

export type ExtractProgress = (p: number) => void;

/** 提取钩子对象（app.ts 链层传入） */
export interface ExtractHooks {
  onProgress?: ExtractProgress;
  /** 池入队等槽（ahead=前方等待数；UI 落「排队中」桶并显示「前方 N」） */
  onQueue?: (ahead: number) => void;
  /** 拿到槽、task 真正执行前（UI 从「排队」切「提取中」，状态与真实并发对齐） */
  onStart?: () => void;
  /** 主任务中止检查（池入口闸：true=放弃，不起 ffmpeg） */
  isAborted?: () => boolean;
  /** 池出队闸（主任务暂停）：拿到槽后等放行再起 ffmpeg；保持期间被取消由 isAborted 收口 */
  waitReady?: () => Promise<void>;
}

export type ExtractOpts = ExtractHooks | ExtractProgress;

export interface JavExtractAPI {
  extractAudio: (f: File, opts?: ExtractOpts) => Promise<Blob | { skipped: true }>;
  MAX_BYTES: number;
  fits: (f: File | null) => boolean;
  /** S4：注入 extract_workers 实时读者（app 持有 state.ccfg 闭包；保存后热生效）。 */
  setExtractLimit?: (read: () => number) => void;
  /** S4：extract_workers 调大后释放池等待者。 */
  wakeExtract?: () => void;
  /** 主任务「取消」：立即终止在跑的本机 ffmpeg 提取 */
  cancelExtracts?: (names: string[]) => Promise<number>;
}
