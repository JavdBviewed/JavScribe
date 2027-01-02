"""Plain task model for the headless engine.

Canonical state container used by core/engine.py and the progress API.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class TaskStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    SKIPPED = "skipped"
    CANCELED = "canceled"


# 终态集合：done/skipped/error/canceled——任务（job）不再变化。
TERMINAL_STATUSES = (TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.ERROR, TaskStatus.CANCELED)


class TaskPhase(Enum):
    QUEUED = "queued"
    RESTORING = "restoring"
    RESTORED = "restored"
    SUBTITLING = "subtitling"
    TRANSLATING = "translating"
    FINALIZING = "finalizing"
    POLISHING = "polishing"
    DONE = "done"


@dataclass
class Task:
    path: Path
    status: TaskStatus = TaskStatus.PENDING
    phase: TaskPhase = TaskPhase.QUEUED
    progress: float = 0.0
    message: str = ""
    restored_path: Path | None = None
    output_files: list[Path] = field(default_factory=list)
    duration_s: float | None = None  # media duration of current source
    speech_s: float | None = None    # VAD-detected speech duration
    position_s: float | None = None  # processed up to (timeline position)
    phase_detail: str = ""           # 当前子阶段文案（模型加载/语音检测/转写中…）
    eta_s: float | None = None       # 预估剩余秒数（RTF 估算）
    est_transcribe_s: float | None = None  # 转写阶段预估总墙钟
    transcribe_started: float | None = None  # 转写阶段起点（wall）
    live_phase: str = "preparing"   # preparing|vad|transcribing|finalizing|polishing
    live_phase_started: float | None = None
    last_progress_at: float | None = None  # 最后一个真实片段位置时刻
    started: float | None = None
    finished: float | None = None
    oom: bool = False  # 转译失败时命中 CUDA OOM 签名（serve 0.2.12：可读提示/自动重试依据）
    # 输出约定（供客户端写回/下载按同口径命名与处理冲突）：
    # lang_tag = 实际落盘语言标签（ja_only→ja，其余 subtitle.lang_tag）；
    # output_mode = zh / ja_only / bilingual；conflict = 实际生效策略（auto 已解析）
    lang_tag: str = ""
    output_mode: str = ""
    conflict: str = ""
    archive_dir: Path | None = None  # MOSS 归档目录（outputs/<job_id>/<序号>）
    archive_modes: list[str] = field(default_factory=list)  # 归档内可导出的模式（zh/bilingual/ja_only）
    retranslate_state: str = ""  # 归档仅重译状态："" | running | error | canceled
    retranslate_error: str = ""  # 最近一次仅重译失败原因

    @property
    def source(self) -> Path:
        return self.restored_path or self.path

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "name": self.path.name,
            "status": self.status.value,
            "phase": self.phase.value,
            "progress": round(self.progress, 4),
            "message": self.message,
            "duration_s": self.duration_s,
            "speech_s": self.speech_s,
            "position_s": self.position_s,
            "position": _fmt_ts(self.position_s),
            "phase_detail": self.phase_detail,
            "eta_s": round(self.eta_s, 1) if self.eta_s is not None else None,
            "est_transcribe_s": round(self.est_transcribe_s, 1) if self.est_transcribe_s is not None else None,
            "output_files": [str(p) for p in self.output_files],
            "started": self.started,
            "finished": self.finished,
            "oom": self.oom,
            "lang_tag": self.lang_tag,
            "output_mode": self.output_mode,
            "conflict": self.conflict,
            "archive_dir": str(self.archive_dir) if self.archive_dir else None,
            "archive_modes": list(self.archive_modes),
            "retranslate_state": self.retranslate_state,
            "retranslate_error": self.retranslate_error,
        }


@dataclass
class Job:
    id: str
    files: list[Task]
    created: float = field(default_factory=time.time)
    finished: float | None = None
    source_kind: str = "local"  # local | watch | remote
    label: str = ""
    cancel_requested: bool = False  # 用户取消：排队任务立即收尾，运行任务由各检查点协作中止
    paused: bool = False  # 用户挂起：仅排队任务可挂起，恢复后重新排队
    committed: bool = False  # 运行时：已越过开跑门（pause 与 commit 同锁互斥的权威位）
    auto_retries: int = 0  # OOM 自动重试次数（serve 0.2.12：上限 1，防循环）
    batch_id: str | None = None  # 主任务（batch）归属：扫描/文件夹上传时客户端生成（None=单文件不套壳）
    batch_label: str | None = None  # 主任务展示标签（客户端生成，如公共父目录名）

    @property
    def done(self) -> bool:
        # 全终态（含 error）才算结束——全失败任务也要显示「已完成/失败」，不再卡 running
        return all(t.status in TERMINAL_STATUSES for t in self.files)

    @property
    def finished_ts(self) -> float | None:
        if self.finished is not None:
            return self.finished
        return max((t.finished or 0) for t in self.files) if any(t.finished for t in self.files) else None

    def current(self) -> Task | None:
        for t in self.files:
            if t.status == TaskStatus.RUNNING:
                return t
        return None

    def to_dict(self, detail: bool = False) -> dict:
        d = {
            "id": self.id,
            "created": self.created,
            "finished": self.finished_ts,
            "source_kind": self.source_kind,
            "label": self.label,
            "total": len(self.files),
            "done": sum(1 for t in self.files if t.status == TaskStatus.DONE),
            "skipped": sum(1 for t in self.files if t.status == TaskStatus.SKIPPED),
            "failed": sum(1 for t in self.files if t.status == TaskStatus.ERROR),
            "canceled": sum(1 for t in self.files if t.status == TaskStatus.CANCELED),
            "cancel_requested": self.cancel_requested,
            "paused": self.paused,
            "auto_retries": self.auto_retries,
            "batch_id": self.batch_id,
            "batch_label": self.batch_label,
            "state": "running" if not self.done else "finished",
        }
        cur = self.current()
        if cur is not None:
            d["current"] = cur.to_dict()
        if detail:
            d["files"] = [t.to_dict() for t in self.files]
        return d


def new_job_id() -> str:
    return time.strftime("%Y%m%d-") + uuid.uuid4().hex[:6]


def _fmt_ts(s: float | None) -> str:
    if s is None:
        return ""
    s = int(s)
    return f"{s // 60:02d}:{s % 60:02d}"
