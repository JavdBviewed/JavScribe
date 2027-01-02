"""本机占用统计与手动清理（设置 → 存储与清理）。

只统计 / 清理 JavScribe 自己管理的目录，不扫描用户媒体目录：
  - 日语识别缓存：<data_dir>/cache/asr-chunks.db 的 asr_chunks 表（内容字节）
  - 中文翻译缓存：同一 SQLite 库的 translations 表（内容字节）
                    SQLite 的页 / WAL 开销不计入分类占用，空库即 0
  - 任务归档：<data_dir>/outputs（pipeline 写入的原文 / 译文 / 各模式字幕）
  - 临时与日志：<inbox_dir> 顶层上传缓存与失败上传残留、<data_dir>/tmp、
                 损坏缓存备份（*.broken.*）、<data_dir> 下的 *.log 与 logs/

手动清理语义（POST /storage/cleanup）：
  - 正在排队 / 运行的任务（pending/running）引用的路径一律跳过；所有仍在
    任务表里的任务的 output_files（已生成、可下载 / 可写回的字幕）也保留。
  - 归档只删非活跃任务的 <data_dir>/outputs/<job_id>；已经写回影片旁的
    成品字幕不在管理目录内，任何清理都不会触碰。
  - 清空缓存表只会让之后的任务重新识别 / 翻译一次，不破坏在跑任务。
  - 临时与日志：inbox 顶层缓存文件（活跃任务引用与有主任务产出的除外）、
    10 分钟内仍可能在上传中的 .upload.* 残留跳过、损坏缓存备份、tmp/，
    以及早于缓存保留天数的日志文件（当前仍在写入的日志不会过期）。
  - 目录 / 数据库不存在、空库、损坏库一律返回 0，不向调用方抛异常。
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

from . import retention as retentionlib

if TYPE_CHECKING:
    from .engine import Engine

# 分类键：与客户端 / 接口约定一致（顺序即展示顺序）
ASR_CACHE = "asr_cache"
TRANSLATION_CACHE = "translation_cache"
ARCHIVE = "archive"
TEMP = "temp"
CATEGORY_ORDER = (ASR_CACHE, TRANSLATION_CACHE, ARCHIVE, TEMP)
CATEGORY_LABELS: dict[str, str] = {
    ASR_CACHE: "日语识别缓存",
    TRANSLATION_CACHE: "中文翻译缓存",
    ARCHIVE: "任务归档",
    TEMP: "临时与日志",
}

# 上传中的 .upload.* 残留保护窗口（秒）：刚写出的临时文件交给上传请求自己收尾
UPLOAD_INFLIGHT_GRACE_S = 10 * 60
# 日志按缓存保留天数判断过期：超过 N 天未写入才删除
DEFAULT_RETENTION_DAYS = 7

_CACHE_EXTS: set[str] = retentionlib.CACHE_EXTS


@dataclass(frozen=True)
class StoragePaths:
    data_dir: Path
    inbox_dir: Path
    cache_db: Path
    archive_dir: Path


def resolve_paths(engine: "Engine", inbox_dir: Optional[Path] = None) -> StoragePaths:
    """解析本机数据目录：优先引擎 data_dir，其次 ~/.jav_scribe；inbox 跟随参数。"""
    raw = getattr(engine, "data_dir", None)
    if raw is None:
        raw = getattr(engine, "_data_dir", None)
    data_dir = Path(raw) if raw else Path.home() / ".jav_scribe"
    inbox = Path(inbox_dir) if inbox_dir is not None else Path(data_dir) / "inbox"
    cache_obj = getattr(engine, "_moss_cache", None)
    db_attr = getattr(cache_obj, "db_path", None)
    cache_db = Path(db_attr) if db_attr else data_dir / "cache" / "asr-chunks.db"
    return StoragePaths(data_dir=data_dir, inbox_dir=inbox, cache_db=cache_db,
                        archive_dir=data_dir / "outputs")


def _retention_days(engine: "Engine") -> int:
    try:
        days = int((engine.cfg.get("storage") or {}).get("retention_days", DEFAULT_RETENTION_DAYS))
    except (AttributeError, TypeError, ValueError):
        days = DEFAULT_RETENTION_DAYS
    return max(1, days)


# ---------------------------------------------------------------------------
# 路径与占用
# ---------------------------------------------------------------------------
def _db_footprint(db_path: Path) -> int:
    """SQLite 缓存库实际占盘字节：主库 + WAL + 共享内存索引。"""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def _table_stats(conn: sqlite3.Connection, table: str) -> tuple[int, int]:
    """返回 (行数, 内容字节数)；表不存在或读取失败返回 (0, 0)。"""
    try:
        if table == "asr_chunks":
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM asr_chunks"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(text AS BLOB))), 0) FROM translations"
            ).fetchone()
    except sqlite3.DatabaseError:
        return (0, 0)
    if row is None:
        return (0, 0)
    try:
        return (int(row[0] or 0), int(row[1] or 0))
    except (TypeError, ValueError):
        return (0, 0)


def _open_cache_db(db_path: Path) -> Optional[sqlite3.Connection]:
    if not db_path.is_file() or db_path.is_symlink():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.DatabaseError:
        return None


def _cache_content(db_path: Path) -> tuple[tuple[int, int], tuple[int, int]]:
    """返回 (asr (行数, 内容字节), translation (行数, 内容字节))。"""
    conn = _open_cache_db(db_path)
    if conn is None:
        return ((0, 0), (0, 0))
    try:
        return (_table_stats(conn, "asr_chunks"), _table_stats(conn, "translations"))
    finally:
        try:
            conn.close()
        except sqlite3.DatabaseError:
            pass


def _walk_files(root: Path) -> list[tuple[Path, int]]:
    """递归收集普通文件（跳过符号链接，避免越出受管目录）。"""
    out: list[tuple[Path, int]] = []
    try:
        if not root.is_dir() or root.is_symlink():
            return out
    except OSError:
        return out
    stack: list[Path] = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            try:
                if p.is_symlink():
                    continue
                if p.is_dir():
                    stack.append(p)
                elif p.is_file():
                    out.append((p, p.stat().st_size))
            except OSError:
                continue
    return out


def _inbox_candidates(inbox_dir: Path) -> list[Path]:
    """inbox 顶层可能属于本机缓存的文件：音轨/字幕缓存与 .upload.* 残留。"""
    out: list[Path] = []
    try:
        if not inbox_dir.is_dir() or inbox_dir.is_symlink():
            return out
        entries = list(inbox_dir.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if p.is_symlink() or not p.is_file():
                continue
        except OSError:
            continue
        name = p.name
        ext = p.suffix.lower().lstrip(".")
        if name.startswith(".upload.") or ext in _CACHE_EXTS:
            out.append(p)
    return out


def _broken_backups(cache_db: Path) -> list[Path]:
    parent = cache_db.parent
    prefix = cache_db.name + ".broken."
    try:
        if not parent.is_dir():
            return []
        entries = list(parent.iterdir())
    except OSError:
        return []
    out: list[Path] = []
    for p in entries:
        try:
            if p.is_symlink() or not p.is_file():
                continue
        except OSError:
            continue
        if p.name.startswith(prefix):
            out.append(p)
    return out


def _log_files(data_dir: Path) -> list[Path]:
    """受管日志：data_dir 顶层 *.log 与 data_dir/logs 下的 *.log。"""
    out: list[Path] = []
    try:
        if data_dir.is_dir() and not data_dir.is_symlink():
            for p in data_dir.iterdir():
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                except OSError:
                    continue
                if p.suffix.lower() == ".log":
                    out.append(p)
    except OSError:
        pass
    logs_dir = data_dir / "logs"
    for p, _size in _walk_files(logs_dir):
        if p.suffix.lower() == ".log":
            out.append(p)
    return out


def _temp_files(paths: StoragePaths) -> tuple[list[Path], list[Path], list[Path], list[Path]]:
    """返回 (inbox 候选, tmp 目录文件, 损坏缓存备份, 日志文件)。"""
    inbox = _inbox_candidates(paths.inbox_dir)
    tmp_files = [p for p, _s in _walk_files(paths.data_dir / "tmp")]
    broken = _broken_backups(paths.cache_db)
    logs = _log_files(paths.data_dir)
    return (inbox, tmp_files, broken, logs)


def _path_size(p: Path) -> int:
    try:
        return int(p.stat().st_size)
    except OSError:
        return 0


def collect_usage(engine: "Engine", inbox_dir: Optional[Path] = None) -> dict[str, Any]:
    """统计本机占用（GET /storage/usage）。任何目录 / 库缺失都按 0 返回。"""
    paths = resolve_paths(engine, inbox_dir)
    (asr_n, asr_logical), (tr_n, tr_logical) = _cache_content(paths.cache_db)
    # 分类占用用表内容字节：空库 / 缺失库自然为 0（SQLite 页开销不计入分类）
    asr_bytes, tr_bytes = asr_logical, tr_logical

    archive_files = _walk_files(paths.archive_dir)
    archive_bytes = sum(size for _p, size in archive_files)

    inbox, tmp_files, broken, logs = _temp_files(paths)
    temp_paths = list(dict.fromkeys([*inbox, *tmp_files, *broken, *logs]))
    temp_bytes = sum(_path_size(p) for p in temp_paths)

    buckets: dict[str, tuple[int, int, str]] = {
        ASR_CACHE: (asr_bytes, asr_n, str(paths.cache_db)),
        TRANSLATION_CACHE: (tr_bytes, tr_n, str(paths.cache_db)),
        ARCHIVE: (archive_bytes, len(archive_files), str(paths.archive_dir)),
        TEMP: (temp_bytes, len(temp_paths), str(paths.data_dir)),
    }
    categories = [
        {
            "key": key,
            "label": CATEGORY_LABELS[key],
            "bytes": buckets[key][0],
            "items": buckets[key][1],
            "path": buckets[key][2],
        }
        for key in CATEGORY_ORDER
    ]
    return {
        "ok": True,
        "data_dir": str(paths.data_dir),
        "inbox_dir": str(paths.inbox_dir),
        "archive_dir": str(paths.archive_dir),
        "cache_db": str(paths.cache_db),
        "total_bytes": sum(int(c["bytes"]) for c in categories),
        "categories": categories,
    }


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------
def validate_categories(raw: Any) -> list[str]:
    """校验 POST /storage/cleanup 的 categories；省略 = 全部分类。"""
    if raw is None:
        return list(CATEGORY_ORDER)
    if not isinstance(raw, list) or not raw:
        raise ValueError("categories 需要非空数组")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in CATEGORY_ORDER:
            raise ValueError(f"不支持的分类: {item!r}")
        if item not in out:
            out.append(item)
    return out


def _protected_paths(engine: "Engine") -> tuple[set[str], set[str]]:
    """返回 (所有不可删路径, 活跃任务 id)。

    不可删路径 = 排队/运行任务引用的路径 + 任务表内所有任务的 output_files
    （已完成任务的结果字幕仍可下载 / 写回，清理不得破坏）。
    """
    protected = set(retentionlib.active_source_paths(engine))
    jobs = list(getattr(engine, "jobs", None) or [])
    for job in jobs:
        for t in getattr(job, "files", None) or []:
            for p in getattr(t, "output_files", None) or []:
                if p is not None:
                    protected.add(str(p))
    active_ids = {str(job.id) for job in jobs if not job.done}
    return protected, active_ids


def _remove_tree(root: Path, protected: set[str]) -> tuple[int, int, int]:
    """删除目录树；返回 (删除文件数, 释放字节数, 跳过数)。符号链接不跟随、不删除。"""
    deleted = 0
    freed = 0
    skipped = 0
    stack: list[Path] = [root]
    order: list[Path] = []
    while stack:
        d = stack.pop()
        order.append(d)
        try:
            entries = list(d.iterdir())
        except OSError:
            skipped += 1
            continue
        for p in entries:
            try:
                if p.is_symlink():
                    skipped += 1
                elif p.is_dir():
                    stack.append(p)
                elif p.is_file():
                    if str(p) in protected:
                        skipped += 1
                        continue
                    size = p.stat().st_size
                    try:
                        p.unlink()
                    except OSError:
                        skipped += 1
                        continue
                    deleted += 1
                    freed += size
            except OSError:
                skipped += 1
    for d in reversed(order):
        try:
            d.rmdir()
        except OSError:
            pass
    return (deleted, freed, skipped)


def _cleanup_archive(paths: StoragePaths, protected: set[str],
                     active_ids: set[str]) -> tuple[int, int, int]:
    deleted = freed = skipped = 0
    try:
        if not paths.archive_dir.is_dir() or paths.archive_dir.is_symlink():
            return (0, 0, 0)
        entries = list(paths.archive_dir.iterdir())
    except OSError:
        return (0, 0, 0)
    for entry in entries:
        try:
            if entry.is_symlink():
                skipped += 1
                continue
            if entry.is_dir():
                if entry.name in active_ids:
                    skipped += 1
                    continue
                d, f, s = _remove_tree(entry, protected)
                deleted += d
                freed += f
                skipped += s
            elif entry.is_file():
                if str(entry) in protected:
                    skipped += 1
                    continue
                size = entry.stat().st_size
                try:
                    entry.unlink()
                except OSError:
                    skipped += 1
                    continue
                deleted += 1
                freed += size
        except OSError:
            skipped += 1
    return (deleted, freed, skipped)


def _cleanup_temp(paths: StoragePaths, protected: set[str],
                  retention_days: int, now: float) -> tuple[int, int, int]:
    deleted = freed = skipped = 0
    inbox, tmp_files, broken, logs = _temp_files(paths)
    cutoff = now - retention_days * 86400

    def _unlink(p: Path) -> bool:
        nonlocal deleted, freed, skipped
        if str(p) in protected:
            skipped += 1
            return False
        try:
            size = p.stat().st_size
            p.unlink()
        except OSError:
            skipped += 1
            return False
        deleted += 1
        freed += size
        return True

    for p in inbox:
        try:
            # 上传中的临时文件可能还在被写：刚生成的不动
            if p.name.startswith(".upload.") and now - p.stat().st_mtime < UPLOAD_INFLIGHT_GRACE_S:
                skipped += 1
                continue
        except OSError:
            skipped += 1
            continue
        _unlink(p)
    for p in tmp_files:
        _unlink(p)
    for p in broken:
        _unlink(p)
    for p in logs:
        try:
            if p.stat().st_mtime >= cutoff:
                skipped += 1
                continue
        except OSError:
            skipped += 1
            continue
        _unlink(p)
    return (deleted, freed, skipped)


def _vacuum_cache_db(db_path: Path) -> None:
    """回收 SQLite 已删页：checkpoint + VACUUM（失败只忽略，记录数已提交）。"""
    conn = _open_cache_db(db_path)
    if conn is None:
        return
    try:
        for sql in ("PRAGMA wal_checkpoint(TRUNCATE)", "VACUUM", "PRAGMA wal_checkpoint(TRUNCATE)"):
            try:
                conn.execute(sql)
                conn.commit()
            except sqlite3.DatabaseError:
                pass
    finally:
        try:
            conn.close()
        except sqlite3.DatabaseError:
            pass


def _clear_cache_table(db_path: Path, table: str) -> tuple[int, int]:
    """清空单张缓存表并回收磁盘；返回 (删除行数, 实际释放字节数)。"""
    if not db_path.is_file() or db_path.is_symlink():
        return (0, 0)
    before = _db_footprint(db_path)
    deleted = 0
    conn = _open_cache_db(db_path)
    if conn is not None:
        try:
            try:
                row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                deleted = int(row[0] or 0) if row else 0
            except sqlite3.DatabaseError:
                deleted = 0
            if deleted:
                try:
                    conn.execute(f"DELETE FROM {table}")
                    conn.commit()
                except sqlite3.DatabaseError:
                    deleted = 0
                    try:
                        conn.rollback()
                    except sqlite3.DatabaseError:
                        pass
        finally:
            try:
                conn.close()
            except sqlite3.DatabaseError:
                pass
    _vacuum_cache_db(db_path)
    freed = max(0, before - _db_footprint(db_path))
    return (deleted, freed)


def cleanup_storage(
    engine: "Engine",
    categories: Iterable[str],
    inbox_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """按分类清理本机占用（POST /storage/cleanup）。返回释放空间 / 删除数。"""
    paths = resolve_paths(engine, inbox_dir)
    wanted = list(dict.fromkeys(categories))
    protected, active_ids = _protected_paths(engine)
    retention_days = _retention_days(engine)
    now = time.time()

    results: dict[str, tuple[int, int, int]] = {}
    for cat in CATEGORY_ORDER:
        if cat not in wanted:
            results[cat] = (0, 0, 0)
            continue
        if cat == ASR_CACHE:
            deleted, freed = _clear_cache_table(paths.cache_db, "asr_chunks")
            results[cat] = (deleted, freed, 0)
        elif cat == TRANSLATION_CACHE:
            deleted, freed = _clear_cache_table(paths.cache_db, "translations")
            results[cat] = (deleted, freed, 0)
        elif cat == ARCHIVE:
            results[cat] = _cleanup_archive(paths, protected, active_ids)
        else:
            results[cat] = _cleanup_temp(paths, protected, retention_days, now)

    try:
        total_deleted = sum(r[0] for r in results.values())
        total_freed = sum(r[1] for r in results.values())
        total_skipped = sum(r[2] for r in results.values())
        if total_deleted:
            log = getattr(engine, "log", None)
            if callable(log):
                log(f"[storage] 清理 {total_deleted} 项，释放 {total_freed / 1048576:.1f} MB")
    except Exception:  # 日志失败不影响返回
        pass

    out_categories = [
        {
            "key": key,
            "label": CATEGORY_LABELS[key],
            "freed_bytes": results[key][1],
            "deleted": results[key][0],
            "skipped": results[key][2],
        }
        for key in CATEGORY_ORDER
    ]
    return {
        "ok": True,
        "categories": out_categories,
        "freed_bytes": sum(int(c["freed_bytes"]) for c in out_categories),
        "deleted": sum(int(c["deleted"]) for c in out_categories),
        "skipped": sum(int(c["skipped"]) for c in out_categories),
        "usage": collect_usage(engine, inbox_dir),
    }


def cleanup_all(engine: "Engine", inbox_dir: Optional[Path] = None) -> dict[str, Any]:
    """清理全部分类（仅供测试 / 运维脚本复用）。"""
    return cleanup_storage(engine, CATEGORY_ORDER, inbox_dir)
