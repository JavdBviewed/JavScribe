// JavScribe Client — preload（contextBridge，contextIsolation: true）
// 只暴露白名单方法，不暴露 ipcRenderer 本体；Node/Buffer 不进入 renderer。
import { contextBridge, ipcRenderer, webUtils } from "electron";
import type {
  ExtractResult, FileOpResult, JavDesktop, LocalServeState, PickFileResult,
  PickFolderItem, TCallResult, TProgress, UpdateSettings, UpdateState,
  UploadDispatchResult, WatchCandidate, WatchSetResult, WatchState,
WinCtl,
} from "../core/desktop-bridge";

const api: Omit<JavDesktop, "update" | "watch" | "localServe" | "win" | "audioCache" | "serveUpdate"> = {
  call: (method: string, args?: string[]) =>
    ipcRenderer.invoke("t-call", { method, args }) as Promise<TCallResult>,

  pickVideoFile: () => ipcRenderer.invoke("pick-video-file") as Promise<PickFileResult | null>,

  pickVideoFolder: () =>
    ipcRenderer.invoke("pick-video-folder") as Promise<PickFolderItem[] | null>,

  pickDir: (title?: string) => ipcRenderer.invoke("pick-dir", title) as Promise<string | null>,
  openPath: (p: string) => ipcRenderer.invoke("open-path", p) as Promise<FileOpResult>,
  readSrt: async (p: string): Promise<{ path: string; name: string; size_mb: number; text: string }> => {
    const r = (await ipcRenderer.invoke("read-srt", p)) as {
      ok: boolean; error?: string; data?: { path: string; name: string; size_mb: number; text: string };
    };
    if (!r.ok || !r.data) throw new Error(r.error || "字幕预览失败");
    return r.data;
  },

  writeSrt: (videoPath: string, srtName: string, data: Uint8Array) =>
    ipcRenderer.invoke("write-srt", { videoPath, srtName, data }) as Promise<FileOpResult>,

  srtExists: (videoPath: string, srtName: string) =>
    ipcRenderer.invoke("srt-exists", { videoPath, srtName }) as Promise<boolean>,

  fileExists: (p: string) => ipcRenderer.invoke("file-exists", p) as Promise<boolean>,
  videoFileSize: (p: string) => ipcRenderer.invoke("video-file-size", p) as Promise<number | null>,

  // 日志中心（0.2.62）：环尾读 / 导出 / 清空
  logs: {
    tail: (p?: { source?: "all" | "main" | "ui" | "serve"; level?: "debug" | "info" | "warn" | "error"; q?: string; limit?: number }) =>
      ipcRenderer.invoke("logs-tail", p) as Promise<import("../core/desktop-bridge").LogTailResult>,
    export: () => ipcRenderer.invoke("logs-export") as Promise<string | null>,
    clear: () => ipcRenderer.invoke("logs-clear") as Promise<{ ok: boolean }>,
    query: (p: { from?: string; to?: string; source?: "all" | "main" | "ui" | "serve"; level?: "debug" | "info" | "warn" | "error"; q?: string; page: number; pageSize: number }) =>
      ipcRenderer.invoke("logs-query", p) as Promise<import("../core/desktop-bridge").LogHistoryResult>,
    clearHistory: (p?: { serve?: boolean }) =>
      ipcRenderer.invoke("logs-clear-history", p) as Promise<{ deleted: number; serveCleared: boolean; errors: string[] }>,
  },

  download: (url: string, filename: string) =>
    ipcRenderer.invoke("download-srt", { url, filename }) as Promise<FileOpResult>,

  filePath: (f: File): string => {
    try {
      return webUtils.getPathForFile(f) || "";
    } catch {
      return "";
    }
  },

  // 提取进度走 main→renderer 推送事件；按任务 id 过滤（并行提取互不串扰）
  extractAudio(args: { videoPath?: string; data?: Uint8Array; id?: string; rerun?: boolean }, onProgress?: (frac: number) => void) {
    const id = args.id || `ext-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const payload = { ...args, id };
    if (onProgress) {
      const listener = (_e: unknown, p: { id?: string; frac: number }) => {
        if (p.id === id) onProgress(p.frac);
      };
      ipcRenderer.on("extract-progress", listener);
      return ipcRenderer.invoke("extract-audio", payload)
        .then((r) => {
          ipcRenderer.removeListener("extract-progress", listener);
          return r;
        }) as Promise<ExtractResult>;
    }
    return ipcRenderer.invoke("extract-audio", payload) as Promise<ExtractResult>;
  },

  extractAudioCancel: (id: string) =>
    ipcRenderer.invoke("extract-audio-cancel", id) as Promise<{ ok: boolean; error?: string }>,


  onTProgress(cb: (p: TProgress) => void): () => void {
    const listener = (_e: unknown, p: TProgress) => cb(p);
    ipcRenderer.on("t-progress", listener);
    return () => {
      ipcRenderer.removeListener("t-progress", listener);
    };
  },
};

// 上传通道独立于 t-call（main 侧需要对象参数）
const upload = {
  audio: (args: { id: string; engine: string; name: string; opusPath?: string; data?: Uint8Array; batchId?: string; batchLabel?: string; rerun?: boolean; requestId?: string }) =>
    ipcRenderer.invoke("upload-audio", args) as Promise<UploadDispatchResult>,
  file: (args: { id: string; engine: string; name: string; ext: string; localPath?: string; data?: Uint8Array; batchId?: string; batchLabel?: string; requestId?: string }) =>
    ipcRenderer.invoke("upload-file", args) as Promise<UploadDispatchResult>,
};

// 版本更新（仅打包形态生效；dev 形态 main 恒推 disabled，chip 恒隐藏）
const update: JavDesktop["update"] = {
  state: () => ipcRenderer.invoke("update-state") as Promise<UpdateState>,
  check: () => ipcRenderer.invoke("update-check") as Promise<UpdateState>,
  download: () => ipcRenderer.invoke("update-download") as Promise<UpdateState>,
  restart: () => ipcRenderer.invoke("update-restart") as Promise<UpdateState>,
  ignore: (version: string) => ipcRenderer.invoke("update-ignore", version) as Promise<UpdateState>,
  getSettings: () => ipcRenderer.invoke("update-settings-get") as Promise<UpdateSettings>,
  putSettings: (s: UpdateSettings) => ipcRenderer.invoke("update-settings-put", s) as Promise<UpdateSettings>,
  onState: (cb: (s: UpdateState) => void): (() => void) => {
    const listener = (_e: unknown, st: UpdateState) => cb(st);
    ipcRenderer.on("update-state", listener);
    return () => {
      ipcRenderer.removeListener("update-state", listener);
    };
  },
};

// 文件夹监控（main 进程轮询检测；renderer 排队派发）
const watch: JavDesktop["watch"] = {
  state: () => ipcRenderer.invoke("watch-state") as Promise<WatchState>,
  set: (partial: { enabled?: boolean; path?: string; paths?: string[]; pollMs?: number }) =>
    ipcRenderer.invoke("watch-set", partial) as Promise<WatchSetResult>,
  pickDir: () => ipcRenderer.invoke("watch-pick-dir") as Promise<string | null>,
  arm: () => ipcRenderer.invoke("watch-arm") as Promise<WatchState>,
  markProcessed: (p: string) => ipcRenderer.invoke("watch-mark-processed", p) as Promise<void>,
  markFailed: (p: string) => ipcRenderer.invoke("watch-mark-failed", p) as Promise<void>,
  onState: (cb: (s: WatchState) => void): (() => void) => {
    const listener = (_e: unknown, st: WatchState) => cb(st);
    ipcRenderer.on("watch-state", listener);
    return () => {
      ipcRenderer.removeListener("watch-state", listener);
    };
  },
  onCandidate: (cb: (c: WatchCandidate) => void): (() => void) => {
    const listener = (_e: unknown, c: WatchCandidate) => cb(c);
    ipcRenderer.on("watch-candidate", listener);
    return () => {
      ipcRenderer.removeListener("watch-candidate", listener);
    };
  },
};

// 本地服务端集成（main 进程 whenReady 时 fire-and-forget 拉起）
const localServe: JavDesktop["localServe"] = {
  state: () => ipcRenderer.invoke("local-serve-state") as Promise<LocalServeState>,
  onState: (cb: (s: LocalServeState) => void): (() => void) => {
    const listener = (_e: unknown, st: LocalServeState) => cb(st);
    ipcRenderer.on("local-serve-state", listener);
    return () => {
      ipcRenderer.removeListener("local-serve-state", listener);
    };
  },
};

// 音轨缓存（任务表「换服务重跑」：按影片文件名查最近缓存条目）
const audioCache: JavDesktop["audioCache"] = {
  find: (videoName: string) => ipcRenderer.invoke("audio-cache-find", videoName),
};

// 服务端最新版本（GitHub Releases serve-v*；main 侧 TTL + single-flight，永不抛错）
const serveUpdate = (): Promise<import("../core/types").ServeRelease | null> =>
  ipcRenderer.invoke("serve-update");

// 窗口控制（frameless 自定义标题栏；send 即可，无需回包）
const win: WinCtl = {
  minimize: () => { ipcRenderer.send("win-min"); },
  toggleMax: () => { ipcRenderer.send("win-max"); },
  close: () => { ipcRenderer.send("win-close"); },
  onMaxState: (cb: (maximized: boolean) => void): (() => void) => {
    const listener = (_e: unknown, m: boolean) => cb(m);
    ipcRenderer.on("win-max-state", listener);
    return () => {
      ipcRenderer.removeListener("win-max-state", listener);
    };
  },
};

contextBridge.exposeInMainWorld("javDesktop", { ...api, update, upload, watch, localServe, audioCache, serveUpdate, win });
