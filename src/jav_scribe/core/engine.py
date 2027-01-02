"""Headless pipeline engine (no Qt).

Pipeline per file:
  [pre-check]  skip if <stem>.<lang>.srt already exists
  [pipeline]   识别 → 整理 → 翻译 → 渲染（经「设置 → 模型」里配置的供应商）
  [finalize]   rename/copy outputs to <stem>.<lang>.<ext> next to the source
  [polish]     optional proofread pass via the configured proofread provider

Job/Task 队列、暂停/取消/重试与历史持久化都在这里；模型推理不在本地。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .. import __version__ as _VERSION
from ..constants import (
    ALL_EXTS_SET,
    DEFAULT_LANG_TAG,
)
from .finalize import conflict_policy, existing_lang_sub, finalize_one
from .subprobe import probe_embedded_subs, should_skip_embedded
from .polish import PolishConfig, polish_srt
from . import providers as provider_lib
from .task import TERMINAL_STATUSES, Job, Task, TaskPhase, TaskStatus, new_job_id

LogFn = Callable[[str], None]


# ---------------------------------------------------------------------------
# 任务历史持久化（<data_dir>/jobs.json）
# serve 重建/重启会丢内存任务表，历史任务（含已完成）从此文件恢复。
# 只恢复「全终态」任务——未完成任务的 worker 进程已不存在，恢复会误导用户，
# 由用户重新提交（客户端 uploads.json 保留本地提交/回写跟踪）。
# ---------------------------------------------------------------------------
JOBS_HISTORY_NAME = "jobs.json"
JOBS_HISTORY_MAX = 500  # 磁盘上限（内存表仍为 200，save 时一并修剪）
STATS_NAME = "stats.json"  # 累计终态统计（独立于 200 内存窗，看板统计单一真源）
PAUSE_NAME = "pause.json"  # 队列暂停状态（{"paused": bool}，重启恢复）
BATCH_PAUSE_NAME = "batch-pause.json"  # 批次（主任务）暂停态（{"paused": [batch_id, ...]}，重启恢复）


def job_from_dict(d: dict) -> "Job | None":
    """jobs.json 条目 → Job。字段缺失/非法返回 None（跳过该条，不炸启动）。"""
    try:
        files: list[Task] = []
        for f in d.get("files", []):
            files.append(
                Task(
                    path=Path(str(f.get("path", ""))),
                    status=TaskStatus(str(f.get("status", "pending"))),
                    phase=TaskPhase(str(f.get("phase", "queued"))),
                    progress=float(f.get("progress", 0.0) or 0.0),
                    message=str(f.get("message", "") or ""),
                    output_files=[Path(str(x)) for x in f.get("output_files", [])],
                    duration_s=f.get("duration_s"),
                    speech_s=f.get("speech_s"),
                    position_s=f.get("position_s"),
                    started=f.get("started"),
                    finished=f.get("finished"),
                    oom=bool(f.get("oom", False)),
                    lang_tag=str(f.get("lang_tag", "") or ""),
                    output_mode=str(f.get("output_mode", "") or ""),
                    conflict=str(f.get("conflict", "") or ""),
                    archive_dir=Path(str(f["archive_dir"])) if f.get("archive_dir") else None,
                    archive_modes=[str(x) for x in (f.get("archive_modes") if isinstance(f.get("archive_modes"), list) else [])],
                    retranslate_state=str(f.get("retranslate_state") or ""),
                    retranslate_error=str(f.get("retranslate_error") or ""),
                )
            )
        if not files or "id" not in d:
            return None
        return Job(
            id=str(d["id"]),
            files=files,
            created=float(d.get("created") or time.time()),
            finished=d.get("finished"),
            source_kind=str(d.get("source_kind", "local")),
            label=str(d.get("label", "") or ""),
            cancel_requested=bool(d.get("cancel_requested", False)),
            paused=bool(d.get("paused", False)),
            auto_retries=int(d.get("auto_retries") or 0),
            batch_id=d.get("batch_id"),  # 旧 jobs.json 条目无此字段 → None（天然兼容）
            batch_label=d.get("batch_label"),
        )
    except (KeyError, ValueError, TypeError):
        return None


class Engine:
    def __init__(
        self,
        cfg: dict[str, Any],
        log: Optional[LogFn] = None,
        profile: str = "default",
        data_dir: Optional[Path] = None,
    ) -> None:
        self.cfg = cfg
        self.profile = profile
        self.log = log or print
        self.jobs: list[Job] = []
        self._stop_evt = threading.Event()
        # 转译 worker 池：并发度 = 同时进行的转写任务数（transcribe.concurrency，
        # 1~4）。_sched_lock 统一保护 _workers 与 _pending_jobs。
        self._workers: list[threading.Thread] = []
        self._pending_jobs: list[Job] = []
        self._sched_lock = threading.Lock()
        self._inflight_files: set[Path] = set()
        # retry_job 放行的文件：resubmit 时豁免内嵌字幕判定（一次性）
        self._force_embedded: set[Path] = set()
        self._inflight_lock = threading.Lock()
        # 归档仅重译：同一任务同一文件同时只允许一个重译线程（避免重复翻译互相覆盖）
        self._retranslate_lock = threading.Lock()
        self._retranslating: set[tuple[str, int]] = set()
        self._data_dir = Path(data_dir) if data_dir else None
        self._moss_cache = None
        self._moss_cache_lock = threading.Lock()
        # 任务历史持久化：serve 重建后「已完成」任务仍在任务表可见
        self._jobs_path = Path(data_dir) / JOBS_HISTORY_NAME if data_dir else None
        self._jobs_lock = threading.Lock()
        self._restore_job_history()
        # 累计终态统计（done/skipped/failed，failed=error+canceled，与客户端 UI 口径一致）：
        # 内存任务表只留最近 200 条，大批量任务下客户端按行计数必然少算；
        # serve 在任务收尾时累计并持久化，作为看板统计的单一真源（/health.stats）。
        self._stats = {"done": 0, "skipped": 0, "failed": 0}
        self._counted: set[str] = set()
        self._stats_path = Path(data_dir) / STATS_NAME if data_dir else None
        self._load_stats()
        # 队列暂停（用户面）：运行中任务跑完、不再开新任务；状态持久化重启不丢
        self._paused = False
        self._pause_path = Path(data_dir) / PAUSE_NAME if data_dir else None
        self._load_pause_state()
        # 批次（主任务）级暂停：冻结该 batch 排队子任务（Job 级优雅暂停）；与队列暂停独立可叠加。
        # 状态持久化重启不丢；标记不剪枝——重启后该 batch 在途 Job 不在内存，标记仍须生效（验收 e）。
        self._batch_paused: set[str] = set()
        self._batch_pause_path = Path(data_dir) / BATCH_PAUSE_NAME if data_dir else None
        self._load_batch_pause_state()

    @property
    def engine_kind(self) -> str:
        """识别链路恒定走「设置 → 模型」里配置的供应商。"""
        return "provider"

    @property
    def data_dir(self) -> Optional[Path]:
        """任务历史 / 归档 / 缓存所在的数据目录（None = 使用 ~/.jav_scribe）。"""
        return self._data_dir

    @property
    def concurrency(self) -> int:
        """转写并发度（同时进行的转写任务数），1~4。"""
        try:
            v = int((self.cfg.get("transcribe") or {}).get("concurrency", 1))
        except (TypeError, ValueError):
            v = 1
        return max(1, min(4, v))

    def active_workers(self) -> int:
        """当前正跑任务的 worker 数（≤ 并发度；监控快照用）。"""
        with self._sched_lock:
            return sum(1 for t in self._workers if t.is_alive())

    # ------------------------------------------------------------------
    # Submission
    # ------------------------------------------------------------------
    def expand(self, paths: list[Path | str]) -> list[Path]:
        exts = ALL_EXTS_SET | {".srt"}
        out: list[Path] = []
        seen: set[Path] = set()
        for p in paths:
            p = Path(p).expanduser()
            if p.is_dir():
                for f in sorted(p.rglob("*")):
                    if f.is_file() and f.suffix.lower() in exts:
                        self._add_unique(f, out, seen)
            elif p.is_file() and p.suffix.lower() in exts:
                self._add_unique(p, out, seen)
        return out

    @staticmethod
    def _add_unique(p: Path, out: list[Path], seen: set[Path]) -> None:
        rp = p.resolve()
        if rp in seen:
            return
        seen.add(rp)
        out.append(p)

    def submit(
        self,
        files: list[Path],
        source_kind: str = "local",
        label: str = "",
        run_in_thread: bool = True,
        batch_id: str | None = None,
        batch_label: str | None = None,
    ) -> Job:
        job = Job(id=new_job_id(), files=[Task(path=f) for f in files], source_kind=source_kind, label=label,
                  batch_id=batch_id, batch_label=batch_label)
        self.jobs.append(job)
        if len(self.jobs) > 200:
            self.jobs.pop(0)
        self._save_jobs()
        if run_in_thread:
            # 一律先入队，由 _drain_pending 按并发度派发（有空槽立即开跑）
            with self._sched_lock:
                self._pending_jobs.append(job)
            if self._paused:
                self.log(f"[engine] 任务排队: {job.id}（{len(files)} 个文件）（队列已暂停）")
            self._drain_pending()
        else:
            self._run_job(job)
        return job


    def submit_remote_files(self, files: list[Path], source_name: str,
                             batch_id: str | None = None, batch_label: str | None = None) -> Job:
        return self.submit(files, source_kind="remote", label=source_name,
                           batch_id=batch_id, batch_label=batch_label)

    def retry_job(self, job_id: str) -> "Job | None":
        """重试：SKIPPED 文件（删旧字幕/放行内嵌判定）+ ERROR 文件重新入队。

        返回新任务；无可重试文件（或任务已滚出内存）时返回 None。
        DONE/CANCELED 不可重试。
        """
        job = self.job_by_id(job_id)
        if job is None:
            return None
        lang = self.cfg.get("subtitle", {}).get("lang_tag", DEFAULT_LANG_TAG)
        paths: list[Path] = []
        for task in job.files:
            if task.status == TaskStatus.SKIPPED:
                target = existing_lang_sub(task.path, lang)
                if target is not None:
                    target.unlink(missing_ok=True)
                    self.log(f"[engine] 重新生成：已删除旧字幕 {target}")
                elif str(task.message or "").startswith("跳过："):
                    # 内嵌字幕跳过的任务：无外部字幕可删，放行内嵌判定重生成
                    with self._inflight_lock:
                        self._force_embedded.add(task.path.resolve())
            elif task.status != TaskStatus.ERROR:
                # DONE/CANCELED/PENDING/RUNNING 不重试；ERROR 无副作用，直接重入
                continue
            paths.append(task.path)
        if not paths:
            return None
        self.log(f"[engine] 任务 {job_id} 重新生成 {len(paths)} 个文件")
        return self.submit(paths, source_kind=job.source_kind, label=job.label)

    # ------------------------------------------------------------------
    # 归档：仅重译（跳过识别，复用归档原文）
    # ------------------------------------------------------------------
    def _archive_path(self, job_id: str, task_index: int) -> Path | None:
        """任务归档目录；未配置 data_dir 时返回 None（归档功能不启用）。"""
        if self._data_dir is None:
            return None
        return self._data_dir / "outputs" / str(job_id) / f"{int(task_index):03d}"

    def retranslate_task(self, job_id: str, task_index: int) -> Optional[dict[str, Any]]:
        """按当前设置仅重译归档任务：跳过识别，后台重新翻译并原地更新归档与结果。

        返回 ``{ok, state, task_index}``；job 不存在返回 None。
        失败/取消时恢复 DONE 并保留原结果，仅在行上标记 retranslate_state。
        """
        job = self.job_by_id(job_id)
        if job is None:
            return None
        if task_index < 0 or task_index >= len(job.files):
            return {"ok": False, "state": "invalid_index", "task_index": task_index}
        task = job.files[task_index]
        if task.status != TaskStatus.DONE:
            return {"ok": False, "state": "not_done", "task_index": task_index}
        archive_dir = self._archive_path(job.id, task_index)
        if archive_dir is None or not (archive_dir / "source.cues.json").is_file():
            return {"ok": False, "state": "missing_archive", "task_index": task_index}
        key = (job.id, task_index)
        with self._retranslate_lock:
            if key in self._retranslating:
                return {"ok": False, "state": "running", "task_index": task_index}
            self._retranslating.add(key)
        task.status = TaskStatus.RUNNING
        task.phase = TaskPhase.TRANSLATING
        task.phase_detail = "重译中"
        task.progress = 0.02
        task.message = "重译中"
        task.finished = None
        task.eta_s = None
        task.retranslate_state = "running"
        task.retranslate_error = ""
        job.finished = None
        job.cancel_requested = False
        self.log(f"[engine] 任务 {job.id} 第 {task_index + 1} 个文件开始仅重译（跳过识别）")
        threading.Thread(
            target=self._retranslate_worker,
            args=(job, task, task_index),
            name=f"retranslate-{job.id}-{task_index}",
            daemon=True,
        ).start()
        return {"ok": True, "state": "running", "task_index": task_index}

    def _retranslate_worker(self, job: Job, task: Task, task_index: int) -> None:
        key = (job.id, task_index)
        archive_dir = self._archive_path(job.id, task_index)
        try:
            from .moss.errors import JobCancelledError
            from .moss.pipeline import archive_modes as _archive_modes
            from .moss.pipeline import retranslate_archive_task

            if archive_dir is None:
                raise RuntimeError("归档目录不存在")

            def progress(frac: float, detail: str) -> None:
                task.progress = max(task.progress, min(0.99, float(frac)))
                if detail:
                    task.phase_detail = detail

            result = retranslate_archive_task(
                archive_dir, self.cfg, cache=self._get_moss_cache(), log=self.log,
                cancel_check=lambda: bool(job.cancel_requested or self._stop_evt.is_set()),
                on_progress=progress,
            )
            self._install_retranslate_output(job, task, result)
            task.status = TaskStatus.DONE
            task.phase = TaskPhase.DONE
            task.progress = 1.0
            task.message = "重译完成"
            task.archive_modes = _archive_modes(archive_dir)
            task.retranslate_state = ""
            task.retranslate_error = ""
            self.log(f"[engine] 任务 {job.id} 第 {task_index + 1} 个文件重译完成")
        except Exception as exc:  # noqa: BLE001 - 单文件重译失败不得影响其它任务
            from .moss.errors import JobCancelledError

            task.status = TaskStatus.DONE
            task.phase = TaskPhase.DONE
            task.progress = 1.0
            if isinstance(exc, JobCancelledError):
                task.message = "重译已取消（保留原结果）"
                task.retranslate_state = "canceled"
                task.retranslate_error = ""
                self.log(f"[engine] 任务 {job.id} 第 {task_index + 1} 个文件重译已取消")
            else:
                text = str(exc) or type(exc).__name__
                task.message = f"重译失败（保留原结果）：{text[:300]}"
                task.retranslate_state = "error"
                task.retranslate_error = text[:500]
                self.log(f"[engine] 任务 {job.id} 第 {task_index + 1} 个文件重译失败: {text[:300]}")
        finally:
            task.finished = time.time()
            task.eta_s = None
            with self._retranslate_lock:
                self._retranslating.discard(key)
            job.cancel_requested = False
            job.finished = time.time()
            self._save_jobs()

    def _install_retranslate_output(self, job: Job, task: Task, result: dict[str, Any]) -> None:
        """把重译结果按当前输出设置落位，替换本任务旧结果文件（保留导入源字幕）。"""
        from .moss.srt import write_srt_file

        mode = str(result.get("mode") or "")
        lang = str(result.get("lang_tag") or self._output_lang_tag())
        srt_text = str(result.get("srt") or "")
        if not mode or not srt_text.strip():
            raise RuntimeError("重译结果为空，已保留原输出")
        tmp = task.source.with_name(f"{task.source.stem}.moss-{mode}.srt")
        write_srt_file(tmp, srt_text)
        sub_cfg = dict(self.cfg.get("subtitle") or {})
        sub_cfg["conflict"] = "overwrite"  # 用户显式重译：覆盖本任务旧结果
        marker_meta = self._marker_meta(task, job) if sub_cfg.get("marker", True) else None
        res = finalize_one(
            task.source, [tmp], sub_cfg, log=self.log, marker_meta=marker_meta,
            sanitize=True, lang=lang,
        )
        if not res.final_paths:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(res.message or "重译结果写入失败")
        old_files = list(task.output_files)
        new_files = list(res.final_paths)
        task.output_files = new_files
        new_resolved = {p.resolve() for p in new_files}
        protected = {task.source.resolve(), task.path.resolve()}
        for p in old_files:
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp in new_resolved or rp in protected:
                continue
            if p.is_file() and p.suffix.lower() == ".srt":
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Cancel（用户主动取消：排队任务立即收尾；运行任务设标志，检查点协作中止）
    # ------------------------------------------------------------------
    def cancel_job(self, job_id: str) -> "str | None":
        """取消任务。返回：None=任务不存在；"finished"=已结束；
        "canceled"=排队任务已立即取消；"canceling"=运行中，正在协作中止。"""
        job = self.job_by_id(job_id)
        if job is None:
            return None
        if job.finished is not None:
            return "finished"
        if job.cancel_requested:
            return "canceled" if all(
                t.status in (TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.ERROR, TaskStatus.CANCELED)
                for t in job.files) else "canceling"
        job.cancel_requested = True
        with self._sched_lock:
            in_queue = job in self._pending_jobs
            if in_queue:
                self._pending_jobs.remove(job)
        if in_queue:
            self._cancel_pending_tasks(job, "已取消")
            job.finished = time.time()
            self._count_terminals([job])
            self._save_jobs()
            self.log(f"[engine] 任务 {job.id} 已取消（排队中，未占用推理资源）")
            self._drain_pending()  # 腾出位置，让后续任务立即补位
            return "canceled"
        self.log(f"[engine] 任务 {job.id} 收到取消请求（运行中，将在检查点中止）")
        return "canceling"

    @staticmethod
    def _cancel_pending_tasks(job: "Job", msg: str) -> None:
        now = time.time()
        for t in job.files:
            if t.status == TaskStatus.PENDING:
                t.status = TaskStatus.CANCELED
                t.message = msg
                t.finished = now
                t.eta_s = None

    # ------------------------------------------------------------------
    # 暂停 / 继续（用户面：队列级 + 单任务级）
    # ------------------------------------------------------------------
    @property
    def paused(self) -> bool:
        return self._paused

    def _load_pause_state(self) -> None:
        if self._pause_path is None or not self._pause_path.exists():
            return
        try:
            raw = json.loads(self._pause_path.read_text(encoding="utf-8"))
            self._paused = bool(raw.get("paused", False))
            if self._paused:
                self.log("[engine] 队列处于暂停状态（重启前已暂停）")
        except (OSError, ValueError, TypeError) as e:
            self.log(f"[engine] 暂停状态读取失败（忽略）: {e}")

    def _save_pause_state(self) -> None:
        if self._pause_path is None:
            return
        try:
            tmp = self._pause_path.with_name(self._pause_path.name + ".tmp")
            tmp.write_text(json.dumps({"paused": self._paused}), encoding="utf-8")
            os.replace(tmp, self._pause_path)
        except OSError as e:
            self.log(f"[engine] 暂停状态写入失败（忽略）: {e}")

    def pause_queue(self) -> bool:
        """暂停队列：运行中任务跑完，不再开新任务。返回是否从非暂停切换为暂停。"""
        if self._paused:
            return False
        self._paused = True
        self._save_pause_state()
        self.log("[engine] 队列已暂停（运行中任务继续跑完）")
        return True

    def resume_queue(self) -> bool:
        """继续队列。返回是否从暂停切换为继续。"""
        if not self._paused:
            return False
        self._paused = False
        self._save_pause_state()
        self.log("[engine] 队列已继续")
        self._drain_pending()
        return True

    def pause_job(self, job_id: str) -> "str | None":
        """挂起单个排队任务。返回：None=不存在；"finished"=已结束；
        "running"=运行中不可挂起；"paused"=已挂起。

        判定与置位都在 _sched_lock 内原子完成：与 _pipeline 的开跑提交
        （committed 位）互斥，杜绝「drain 派发后、开跑前」的挂起丢失窗口。
        """
        job = self.job_by_id(job_id)
        if job is None:
            return None
        if job.finished is not None or job.done:
            return "finished"
        with self._sched_lock:
            if job.committed or job.current() is not None or job.cancel_requested:
                return "running"
            job.paused = True
        self._save_jobs()
        self.log(f"[engine] 任务 {job.id} 已挂起（排队中）")
        return "paused"

    def resume_job(self, job_id: str) -> "str | None":
        """恢复单个挂起任务。返回：None=不存在；"finished"=已结束；
        "not_paused"=未在挂起状态；"resumed"=已恢复。"""
        job = self.job_by_id(job_id)
        if job is None:
            return None
        if job.finished is not None or job.done:
            return "finished"
        if not job.paused:
            return "not_paused"
        job.paused = False
        self._save_jobs()
        self.log(f"[engine] 任务 {job.id} 已恢复排队")
        self._drain_pending()
        return "resumed"

    # ------------------------------------------------------------------
    # 批次（主任务）级暂停 / 继续 / 取消（S2：Job 级优雅暂停）
    # ------------------------------------------------------------------
    def _load_batch_pause_state(self) -> None:
        if self._batch_pause_path is None or not self._batch_pause_path.exists():
            return
        try:
            raw = json.loads(self._batch_pause_path.read_text(encoding="utf-8"))
            for v in raw.get("paused", []):
                if isinstance(v, str) and v:
                    self._batch_paused.add(v)
            if self._batch_paused:
                self.log(f"[engine] 已恢复 {len(self._batch_paused)} 个 batch 暂停态（重启前已暂停）")
        except (OSError, ValueError, TypeError) as e:
            self.log(f"[engine] batch 暂停状态读取失败（忽略）: {e}")

    def _save_batch_pause(self) -> None:
        if self._batch_pause_path is None:
            return
        try:
            tmp = self._batch_pause_path.with_name(self._batch_pause_path.name + ".tmp")
            tmp.write_text(json.dumps({"paused": sorted(self._batch_paused)}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self._batch_pause_path)
        except OSError as e:
            self.log(f"[engine] batch 暂停状态写入失败（忽略）: {e}")

    @property
    def batch_paused_ids(self) -> list[str]:
        return sorted(self._batch_paused)

    def _job_frozen(self, job: "Job") -> bool:
        """Job 级冻结判定：单任务挂起或其所属 batch 暂停（须在 _sched_lock 内调用）。"""
        return job.paused or (job.batch_id is not None and job.batch_id in self._batch_paused)

    def batch_pause(self, batch_id: str) -> bool:
        """暂停主任务：在跑子任务跑完、排队子任务不开跑。返回是否从非暂停切换为暂停。

        判定与置位都在 _sched_lock 内原子完成：与 _pipeline 的开跑提交（committed 位）
        互斥，杜绝「暂停成功但任务刚好开跑」的冻结丢失窗口。
        """
        with self._sched_lock:
            if batch_id in self._batch_paused:
                return False
            self._batch_paused.add(batch_id)
        self._save_batch_pause()
        self.log(f"[engine] 主任务 {batch_id} 已暂停（在跑子任务继续跑完）")
        return True

    def batch_resume(self, batch_id: str) -> bool:
        """继续主任务：解冻该 batch 排队子任务并补派。返回是否从暂停切换为继续。"""
        with self._sched_lock:
            if batch_id not in self._batch_paused:
                return False
            self._batch_paused.discard(batch_id)
        self._save_batch_pause()
        self.log(f"[engine] 主任务 {batch_id} 已继续")
        self._drain_pending()
        return True

    def batch_cancel(self, batch_id: str) -> dict:
        """取消主任务：batch 内未开始子任务的 PENDING 文件 → CANCELED（主任务已取消）。

        在跑子任务不动：不置 cancel_requested、不做协作中止（PRD 钉死语义）。
        取消同时清该 batch 暂停标记。返回 {"canceled_jobs": n, "canceled_files": m}。
        """
        now = time.time()
        canceled_jobs = 0
        canceled_files = 0
        with self._sched_lock:
            for job in self.jobs:
                if job.batch_id != batch_id or job.done:
                    continue
                if job in self._pending_jobs:
                    self._pending_jobs.remove(job)
                touched = 0
                for t in job.files:
                    if t.status == TaskStatus.PENDING:
                        t.status = TaskStatus.CANCELED
                        t.message = "主任务已取消"
                        t.finished = now
                        t.eta_s = None
                        touched += 1
                if touched:
                    canceled_files += touched
                if job.done:
                    job.finished = job.finished or now
                    self._count_terminals([job])
                    canceled_jobs += 1
            self._batch_paused.discard(batch_id)
        self._save_jobs()
        self._save_batch_pause()
        if canceled_jobs or canceled_files:
            self.log(f"[engine] 主任务 {batch_id} 已取消：{canceled_jobs} 个子任务、{canceled_files} 个文件（在跑的不受影响）")
        self._drain_pending()
        return {"canceled_jobs": canceled_jobs, "canceled_files": canceled_files}

    def cleanup_finished(self) -> int:
        """清理已完成任务：删本引擎任务表内全部终态任务（done/skipped/error/canceled），
        落盘 jobs.json 同步收缩。供客户端「清理已完成」fan-out 调用（POST /jobs/cleanup）。
        非终态任务不动；清理同时把累计统计归零（stats.json 与 _counted 同步清空落盘）——
        看板 chip 计数以此为单一真源，清理后必须回零，否则列表已空、筛选条仍显示
        终身累计数（幽灵计数）；归零后新终态任务从 0 重计。
        被清任务后续 retry → 404「任务不存在或已过期」（语义不变）。返回删除条数。
        """
        removed = 0
        left = 0
        with self._sched_lock:
            kept = []
            for job in self.jobs:
                if job.done:
                    removed += 1
                else:
                    kept.append(job)
            if removed:
                self.jobs = kept
                left = len(self.jobs)
                self._save_jobs()
        if removed:
            # 统计单一真源同步归零（_save_stats 要求持有 _jobs_lock）
            with self._jobs_lock:
                self._stats = {"done": 0, "skipped": 0, "failed": 0}
                self._counted = set()
                self._save_stats()
            self.log(f"[engine] 已清理终态任务 {removed} 个（任务表剩 {left} 个，累计统计归零）")
        return removed

    def _restore_job_history(self) -> None:
        if self._jobs_path is None or not self._jobs_path.exists():
            return
        try:
            raw = json.loads(self._jobs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            self.log(f"[engine] 任务历史读取失败（忽略）: {e}")
            return
        if not isinstance(raw, list):
            return
        restored = 0
        for d in raw[-JOBS_HISTORY_MAX:]:
            if not isinstance(d, dict):
                continue
            job = job_from_dict(d)
            if job is None or not job.done:
                continue  # 未完成任务不恢复（worker 已随进程消亡，重新提交即可）
            self.jobs.append(job)
            restored += 1
        if self.jobs:
            self.jobs = self.jobs[-200:]
        if restored:
            self.log(f"[engine] 已恢复历史任务 {restored} 个（{self._jobs_path.name}）")

    def _save_jobs(self) -> None:
        if self._jobs_path is None:
            return
        with self._jobs_lock:
            try:
                payload = [j.to_dict(detail=True) for j in self.jobs[-JOBS_HISTORY_MAX:]]
                tmp = self._jobs_path.with_name(self._jobs_path.name + ".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self._jobs_path)
            except OSError as e:
                self.log(f"[engine] 任务历史写入失败（忽略）: {e}")

    # ------------------------------------------------------------------
    # 累计终态统计（stats.json）
    # ------------------------------------------------------------------
    def _load_stats(self) -> None:
        if self._stats_path is None:
            return
        if self._stats_path.exists():
            try:
                raw = json.loads(self._stats_path.read_text(encoding="utf-8"))
                for k in ("done", "skipped", "failed"):
                    v = raw.get(k, 0)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                        self._stats[k] = int(v)
                c = raw.get("counted")
                if isinstance(c, list):
                    self._counted = {str(x) for x in c}
            except (OSError, ValueError, TypeError) as e:
                self.log(f"[engine] 统计读取失败（清零重来）: {e}")
                self._stats = {"done": 0, "skipped": 0, "failed": 0}
                self._counted = set()
            return
        # 旧版升级：stats.json 缺失但任务表已恢复 → 从恢复的全终态任务计基线
        self._count_terminals(self.jobs)

    def _count_terminals(self, jobs: list["Job"]) -> None:
        """累计任务终态文件计数（幂等：counted 集合按 job.id:序号 去重，
        多收尾路径/重试/取消交接不会重复计）。任务收尾时调用——不依赖
        200 内存窗，被窗口挤出的任务收尾也能计入。"""
        changed = False
        with self._jobs_lock:
            for job in jobs:
                for idx, t in enumerate(job.files):
                    if t.status not in TERMINAL_STATUSES:
                        continue
                    key = f"{job.id}:{idx}"
                    if key in self._counted:
                        continue
                    self._counted.add(key)
                    if t.status == TaskStatus.DONE:
                        self._stats["done"] += 1
                    elif t.status == TaskStatus.SKIPPED:
                        self._stats["skipped"] += 1
                    else:  # ERROR / CANCELED
                        self._stats["failed"] += 1
                    changed = True
            if changed:
                self._save_stats()

    def _save_stats(self) -> None:
        """调用方需已持有 _jobs_lock。"""
        if self._stats_path is None:
            return
        try:
            payload = {**self._stats, "counted": sorted(self._counted)}
            tmp = self._stats_path.with_name(self._stats_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._stats_path)
        except OSError as e:
            self.log(f"[engine] 统计写入失败（忽略）: {e}")

    def stats(self) -> dict:
        """累计终态统计（客户端看板统计单一真源）。"""
        with self._jobs_lock:
            return dict(self._stats)

    def stop(self) -> None:
        self._stop_evt.set()

    # ------------------------------------------------------------------
    # Job execution
    # ------------------------------------------------------------------
    def _run_job(self, job: Job) -> None:
        if job.paused or (job.batch_id is not None and job.batch_id in self._batch_paused):
            # 交接窗口：drain 弹出后、开跑前被挂起 / batch 被暂停 → 回到队首，不占推理资源
            with self._sched_lock:
                self._pending_jobs.insert(0, job)
            self.log(f"[engine] 任务 {job.id} 已冻结（开跑前）")
            self._release_slot()
            return
        if job.cancel_requested:
            # 交接窗口：drain 弹出后、开跑前被取消 → 立即收尾，不占推理资源
            self._cancel_pending_tasks(job, "已取消")
            job.finished = time.time()
            self._count_terminals([job])
            self._save_jobs()
            self.log(f"[engine] 任务 {job.id} 已取消（开跑前）")
            self._release_slot()
            return
        self.log(f"[engine] ===== 任务 {job.id} 开始（{len(job.files)} 个文件） =====")
        try:
            self._pipeline(job)
        finally:
            # job 在开跑门前被冻结重排队首时不做终态收尾（finished/统计/落盘）——
            # 它还在途，由重派发的那一轮收尾（统计计数按 job.id:序号 幂等去重）
            with self._sched_lock:
                requeued = job in self._pending_jobs
            if not requeued:
                job.finished = time.time()
                self._count_terminals([job])
                self._save_jobs()
                self.log(f"[engine] ===== 任务 {job.id} 结束 =====")
            self._release_slot()

    def _release_slot(self) -> None:
        """worker 退出：把自己移出池并补派队列（槽位释放的唯一出口）。"""
        with self._sched_lock:
            try:
                self._workers.remove(threading.current_thread())
            except ValueError:
                pass
        self._drain_pending()

    def _drain_pending(self) -> None:
        """按并发度补派：有空槽就从队头取非挂起任务开 worker（挂起者移尾）。"""
        if self._paused or self._stop_evt.is_set():
            return
        while True:
            with self._sched_lock:
                self._workers = [t for t in self._workers if t.is_alive()]
                cap = self.concurrency
                if len(self._workers) >= cap:
                    return
                job = None
                while self._pending_jobs:
                    cand = self._pending_jobs.pop(0)
                    if cand.done:
                        continue  # 队列里已收尾的 Job（取消等路径）：直接丢弃不派发
                    if self._job_frozen(cand):
                        if all(self._job_frozen(j) for j in self._pending_jobs):
                            # 全被冻结（挂起/batch 暂停）：放回去，等 resume
                            self._pending_jobs.insert(0, cand)
                            return
                        self._pending_jobs.append(cand)  # 移尾，找下一个
                        continue
                    job = cand
                    break
                if job is None:
                    return
                w = threading.Thread(target=self._run_job, args=(job,), daemon=True)
                self._workers.append(w)
                self.log(f"[engine] 派发任务 {job.id}（在途 {len(self._workers)}/{cap}）")
            w.start()

    def _precheck_job(self, job: Job, lang: str, sub_cfg: dict, mode: str) -> list[Task]:
        """预检：逐文件定跳过语义（已存在字幕 / 内嵌字幕 / 在途冲突）。

        必须在任何转写之前完成，否则应跳过的文件会被顺带处理。
        """
        ready: list[Task] = []
        for task in job.files:
            if task.status != TaskStatus.PENDING:
                continue
            if self._stop_evt.is_set() or job.cancel_requested:
                task.status = TaskStatus.CANCELED
                task.message = "已取消"
                task.finished = time.time()
                continue
            key = task.path.resolve()
            forced = False
            with self._inflight_lock:
                # retry_job 放行的文件豁免内嵌判定（一次性消费）
                if key in self._force_embedded:
                    self._force_embedded.discard(key)
                    forced = True
            target = existing_lang_sub(task.path, lang)
            if target is not None and conflict_policy(sub_cfg) == "skip":
                task.status = TaskStatus.SKIPPED
                task.phase = TaskPhase.DONE
                task.progress = 1.0
                task.message = f"已存在 {target}"
                task.finished = time.time()
                self.log(f"[engine] 跳过（字幕已存在）: {task.path.name}")
                continue
            if not forced and mode != "off" and task.path.suffix.lower() != ".srt":
                subs = probe_embedded_subs(task.path, log=self.log)
                skip, reason = should_skip_embedded(
                    sub_cfg, [x["language"] for x in subs]
                )
                if skip:
                    task.status = TaskStatus.SKIPPED
                    task.phase = TaskPhase.DONE
                    task.progress = 1.0
                    task.message = f"跳过：{reason}"
                    task.finished = time.time()
                    self.log(f"[engine] 跳过（内嵌字幕）: {task.path.name} {reason}")
                    continue
            with self._inflight_lock:
                if key in self._inflight_files:
                    # 同一文件正被其他任务处理（watcher 重扫/重复提交），跳过
                    task.status = TaskStatus.SKIPPED
                    task.phase = TaskPhase.DONE
                    task.progress = 1.0
                    task.message = "其他任务正在处理，已跳过"
                    task.finished = time.time()
                    self.log(f"[engine] 跳过（其他任务正在处理）: {task.path.name}")
                    continue
                self._inflight_files.add(key)
            ready.append(task)
        return ready

    # ------------------------------------------------------------------
    # 供应商链路：识别 → 整理 → 翻译 → 输出（每个文件串行）
    # ------------------------------------------------------------------
    def _output_lang_tag(self) -> str:
        sub = self.cfg.get("subtitle", {})
        if self._output_mode() == "ja_only":
            return "ja"
        return str(sub.get("lang_tag") or DEFAULT_LANG_TAG) or DEFAULT_LANG_TAG

    def _output_mode(self) -> str:
        """字幕输出模式：zh / ja_only / bilingual（非法值回落 zh，与 pipeline 同口径）。"""
        mode = str(self.cfg.get("subtitle", {}).get("output_mode") or "zh").strip().lower()
        return mode if mode in ("zh", "ja_only", "bilingual") else "zh"

    def _get_moss_cache(self):
        with self._moss_cache_lock:
            if self._moss_cache is None:
                from .moss.cache import MossCache

                base = self._data_dir if self._data_dir is not None else Path.home() / ".jav_scribe"
                self._moss_cache = MossCache(base / "cache" / "asr-chunks.db")
            return self._moss_cache

    def _pipeline(self, job: Job) -> None:
        # 开跑门：与 pause_job 同一把锁，commit / requeue 二选一，零竞态窗口。
        # 若挂起发生在 drain 派发之后、此处提交之前 → 回到队首重排，不占资源。
        with self._sched_lock:
            if job.paused or (job.batch_id is not None and job.batch_id in self._batch_paused):
                self._pending_jobs.insert(0, job)
                job.committed = False
                requeue = True
            else:
                job.committed = True
                requeue = False
        if requeue:
            self.log(f"[engine] 任务 {job.id} 已冻结（开跑前，重新排队）")
            self._release_slot()
            return

        sub_cfg = self.cfg.get("subtitle", {})
        lang = self._output_lang_tag()
        mode = str(sub_cfg.get("skip_embedded", "target") or "target").lower()
        out_mode = self._output_mode()
        conflict = conflict_policy(sub_cfg)
        # 输出约定先写到每个任务上：预检跳过 / 失败的任务行也能让客户端按同一口径
        # 命名与判断冲突（正常完成时 _finalize_task 再按实际结果刷新）。
        for task in job.files:
            task.lang_tag = lang
            task.output_mode = out_mode
            task.conflict = conflict
        ready = self._precheck_job(job, lang, sub_cfg, mode)
        ready_ids = {id(t) for t in ready}
        for idx, task in enumerate(job.files):
            if id(task) not in ready_ids:
                continue
            if job.cancel_requested or self._stop_evt.is_set():
                task.status = TaskStatus.CANCELED
                task.message = "已取消" if job.cancel_requested else "服务停止"
                task.finished = time.time()
                with self._inflight_lock:
                    self._inflight_files.discard(task.path.resolve())
                continue
            try:
                self._process_one_provider(job, task, idx)
            finally:
                with self._inflight_lock:
                    self._inflight_files.discard(task.path.resolve())
        self._polish_job(job)

    def _process_one_provider(self, job: Job, task: Task, task_index: int) -> None:
        task.started = time.time()
        task.status = TaskStatus.RUNNING
        task.live_phase = "provider"
        task.live_phase_started = task.started
        task.phase = TaskPhase.QUEUED
        task.phase_detail = "准备中"
        task.progress = 0.0
        task.eta_s = None
        task.finished = None

        def phase(name: str) -> None:
            if name == "transcribing":
                task.phase = TaskPhase.SUBTITLING
                task.phase_detail = "转写日语"
            elif name == "translating":
                task.phase = TaskPhase.TRANSLATING
                task.phase_detail = "翻译中文"
            elif name == "rendering":
                task.phase = TaskPhase.FINALIZING
                task.phase_detail = "排版字幕"

        def progress(frac: float, detail: str) -> None:
            task.progress = max(task.progress, min(0.99, float(frac)))
            if detail:
                task.phase_detail = detail

        cancel_check = lambda: bool(job.cancel_requested or self._stop_evt.is_set())
        try:
            from .moss.errors import JobCancelledError as ProviderCancelledError
            from .moss.pipeline import run_moss_task

            result = run_moss_task(
                task.source, self.cfg, data_dir=self._data_dir, job_id=job.id, task_index=task_index,
                cache=self._get_moss_cache(), log=self.log, cancel_check=cancel_check,
                on_phase=phase, on_progress=progress,
            )
            dur = result.get("duration_s")
            if dur:
                task.duration_s = float(dur)
            task.output_files = [Path(result["out_path"])]
            task.lang_tag = str(result.get("lang_tag") or self._output_lang_tag())
            task.output_mode = str(result.get("mode") or task.output_mode or self._output_mode())
            archive_dir = result.get("archive_dir")
            task.archive_dir = Path(archive_dir) if archive_dir else None
            modes = result.get("archive_modes")
            if isinstance(modes, list) and modes:
                task.archive_modes = [str(m) for m in modes]
            elif task.archive_dir is not None:
                from .moss.pipeline import archive_modes as _archive_modes

                task.archive_modes = _archive_modes(task.archive_dir)
            self._finalize_task(task, task.lang_tag, job)
            task.status = TaskStatus.DONE
            task.message = "完成"
            task.progress = 1.0
            task.phase = TaskPhase.DONE
        except ImportError as exc:
            task.status = TaskStatus.ERROR
            task.message = f"转写链路依赖缺失：{exc}（需安装 numpy 与 opencc 后重试）"
            self.log(f"[provider] {task.message}")
        except ProviderCancelledError as exc:
            task.status = TaskStatus.CANCELED
            task.message = "已取消" if job.cancel_requested else "服务停止"
            self.log(f"[provider] {task.path.name} 已中止: {exc}")
        except Exception as exc:  # noqa: BLE001 - 单文件失败不得拖垮整个队列
            text = str(exc) or type(exc).__name__
            if job.cancel_requested or self._stop_evt.is_set():
                task.status = TaskStatus.CANCELED
                task.message = "已取消" if job.cancel_requested else "服务停止"
                self.log(f"[provider] {task.path.name} 已中止: {text[:500]}")
            else:
                task.status = TaskStatus.ERROR
                task.message = text[:500]
                self.log(f"[provider] {task.path.name} 失败: {text[:500]}")
        finally:
            task.finished = time.time()
            task.eta_s = None

    def _finalize_task(self, task: Task, lang: str, job: Job) -> None:
        task.phase = TaskPhase.FINALIZING
        written = [p for p in task.output_files]
        sub_cfg = self.cfg.get("subtitle", {})
        task.lang_tag = lang
        task.conflict = conflict_policy(sub_cfg)
        meta = self._marker_meta(task, job) if sub_cfg.get("marker", True) else None
        res = finalize_one(
            task.source, written, sub_cfg, log=self.log, marker_meta=meta,
            sanitize=True, lang=lang,
        )
        task.output_files = res.final_paths or task.output_files
        if res.skipped:
            task.message = f"目标已存在: {res.skipped[0].name}"
        elif res.final_paths:
            task.message = "完成"

    def _marker_meta(self, task: Task, job: Job) -> dict:
        """指纹元数据：版本/引擎/job/时间/音轨 sha1/源大小。"""
        audio_sha1 = "-"
        src = task.source
        # 远程上传走内容寻址 inbox：<sha1>.<ext>，stem 即音轨 sha1
        if re.fullmatch(r"[0-9a-f]{40}", src.stem) and src.suffix.lower() in (
            ".opus", ".m4a", ".mp3", ".wav", ".flac", ".aac", ".ogg", ".mp4", ".mkv",
        ):
            audio_sha1 = src.stem
        if audio_sha1 == "-":
            # 本地 watch/run：客户端可能在源旁留 .javscribe.opus 侧车
            sidecar = src.with_name(src.stem + ".javscribe.opus")
            if sidecar.is_file():
                try:
                    h = hashlib.sha1()
                    with open(sidecar, "rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            h.update(chunk)
                    audio_sha1 = h.hexdigest()
                except OSError:
                    pass
        src_size = "-"
        try:
            src_size = task.path.stat().st_size
        except OSError:
            pass
        return {
            "version": _VERSION,
            "engine": self.profile,
            "job_id": job.id,
            "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "audio_sha1": audio_sha1,
            "src_size": src_size,
        }

    # ------------------------------------------------------------------
    # Stage 4: optional proofread (roles.proofread)
    # ------------------------------------------------------------------
    def _polish_job(self, job: Job) -> None:
        role = provider_lib.resolve_role(self.cfg, provider_lib.ROLE_PROOFREAD)
        if role is None:
            return
        pol = self.cfg.get("polish", {})
        cfg = PolishConfig(
            base_url=role.api_root,
            api_key=role.api_key,
            model=role.model,
            batch_lines=int(pol.get("batch_lines", 60)),
            timeout_s=int(pol.get("timeout_s", 600)),
        )
        for t in job.files:
            if t.status != TaskStatus.DONE:
                continue
            for p in t.output_files:
                if p.suffix.lower() == ".srt" and p.is_file():
                    t.phase = TaskPhase.POLISHING
                    try:
                        polish_srt(p, cfg, log=self.log)
                    except Exception as e:
                        self.log(f"[polish] 失败（保留原字幕）: {e}")
            t.phase = TaskPhase.DONE

    # ------------------------------------------------------------------
    # API helpers
    # ------------------------------------------------------------------
    def job_by_id(self, job_id: str) -> Job | None:
        for j in self.jobs:
            if j.id == job_id:
                return j
        return None

    def result_srt_bytes(self, job: Job) -> bytes | None:
        for t in job.files:
            for p in t.output_files:
                if p.suffix.lower() == ".srt" and p.is_file():
                    return p.read_bytes()
        return None

    def snapshot(self) -> dict:
        return {
            "profile": self.profile,
            "device": "provider",
            "jobs": [j.to_dict() for j in self.jobs],
        }
