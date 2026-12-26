"""MOSS 识别分块与翻译结果的本地缓存（SQLite）。

识别缓存键 = (配置签名, 分块 PCM 的 sha256)；翻译缓存键 = 设置身份 + 原文的 sha256。
表和旧记录都先校验再使用；缓存损坏不会让任务失败，只当作未命中。
按最近使用顺序淘汰，表内总量超过上限时从最旧记录删起。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

DEFAULT_MAX_ENTRIES = 50_000
DEFAULT_MAX_MB = 512

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS asr_chunks (
        signature TEXT NOT NULL,
        pcm_sha256 TEXT NOT NULL,
        segments TEXT NOT NULL,
        updated_at REAL NOT NULL,
        bytes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (signature, pcm_sha256)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_asr_updated ON asr_chunks(updated_at)",
    """
    CREATE TABLE IF NOT EXISTS translations (
        key TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trans_updated ON translations(updated_at)",
)


def _valid_segments(raw: Any) -> Optional[list[dict[str, Any]]]:
    if not isinstance(raw, list):
        return None
    for item in raw:
        if not isinstance(item, dict):
            return None
        try:
            start = float(item.get("start"))
            end = float(item.get("end"))
        except (TypeError, ValueError):
            return None
        if not (start >= 0 and end >= start):
            return None
        if not isinstance(item.get("text"), str):
            return None
        speaker = item.get("speaker", "")
        if speaker is not None and not isinstance(speaker, str):
            return None
    return raw


class MossCache:
    """进程内共享的缓存；所有方法线程安全，出错时退化为未命中。"""

    def __init__(self, db_path: Path | str, *, max_entries: int = DEFAULT_MAX_ENTRIES,
                 max_mb: int = DEFAULT_MAX_MB) -> None:
        self.db_path = Path(db_path)
        self.max_entries = max(100, int(max_entries))
        self.max_bytes = max(8, int(max_mb)) * 1024 * 1024
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._writes = 0
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            for sql in _SCHEMA:
                self._conn.execute(sql)
            self._conn.commit()
        except sqlite3.DatabaseError:
            self._reset_broken()

    def _reset_broken(self) -> None:
        """数据库文件损坏：挪到 .broken 旁放，重新建一个空库。"""
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None
        try:
            if self.db_path.exists():
                broken = self.db_path.with_name(self.db_path.name + f".broken.{int(time.time())}")
                os.replace(self.db_path, broken)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            for sql in _SCHEMA:
                self._conn.execute(sql)
            self._conn.commit()
        except sqlite3.DatabaseError:
            self._conn = None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.DatabaseError:
                    pass
                self._conn = None

    def asr_get(self, signature: str, pcm_sha256: str) -> Optional[list[dict[str, Any]]]:
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    "SELECT segments FROM asr_chunks WHERE signature = ? AND pcm_sha256 = ?",
                    (signature, pcm_sha256),
                ).fetchone()
                if row is None:
                    return None
                segs = _valid_segments(json.loads(row[0]))
            except (sqlite3.DatabaseError, json.JSONDecodeError, TypeError):
                return None
            if segs is None:
                return None
            try:
                self._conn.execute(
                    "UPDATE asr_chunks SET updated_at = ? WHERE signature = ? AND pcm_sha256 = ?",
                    (time.time(), signature, pcm_sha256),
                )
                if self._writes % 32 == 0:
                    self._conn.commit()
            except sqlite3.DatabaseError:
                pass
            return segs

    def asr_put(self, signature: str, pcm_sha256: str, segments: list[dict[str, Any]]) -> None:
        checked = _valid_segments(segments)
        if checked is None:
            return
        payload = json.dumps(checked, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "INSERT INTO asr_chunks(signature, pcm_sha256, segments, updated_at, bytes) "
                    "VALUES(?,?,?,?,?) "
                    "ON CONFLICT(signature, pcm_sha256) DO UPDATE SET "
                    "segments = excluded.segments, updated_at = excluded.updated_at, bytes = excluded.bytes",
                    (signature, pcm_sha256, payload, time.time(), len(payload.encode("utf-8"))),
                )
                self._writes += 1
                if self._writes % 16 == 0:
                    self._conn.commit()
                self._prune_locked()
            except sqlite3.DatabaseError:
                return

    def trans_get(self, key: str) -> Optional[str]:
        with self._lock:
            if self._conn is None:
                return None
            try:
                row = self._conn.execute(
                    "SELECT text FROM translations WHERE key = ?", (key,)
                ).fetchone()
                if row is None:
                    return None
                return str(row[0])
            except sqlite3.DatabaseError:
                return None

    def trans_put(self, key: str, text: str) -> None:
        if not text:
            return
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "INSERT INTO translations(key, text, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET text = excluded.text, updated_at = excluded.updated_at",
                    (key, text, time.time()),
                )
                self._writes += 1
                if self._writes % 32 == 0:
                    self._conn.commit()
            except sqlite3.DatabaseError:
                return

    def _prune_locked(self) -> None:
        """按总量上限淘汰最旧记录；只在一批写入后做，避免每条都扫表。"""
        if self._conn is None or self._writes % 9 != 0:
            return
        try:
            total = self._conn.execute("SELECT COUNT(*) FROM asr_chunks").fetchone()[0]
            if total > self.max_entries:
                excess = int(total) - self.max_entries
                self._conn.execute(
                    "DELETE FROM asr_chunks WHERE rowid IN "
                    "(SELECT rowid FROM asr_chunks ORDER BY updated_at ASC LIMIT ?)",
                    (excess,),
                )
            size = self._conn.execute("SELECT COALESCE(SUM(bytes),0) FROM asr_chunks").fetchone()[0]
            if int(size) > self.max_bytes:
                # 从最旧开始删到低于 80% 上限
                target = int(size) - int(self.max_bytes * 0.8)
                rows = self._conn.execute(
                    "SELECT rowid, bytes FROM asr_chunks ORDER BY updated_at ASC"
                ).fetchall()
                freed = 0
                ids: list[int] = []
                for rowid, b in rows:
                    ids.append(int(rowid))
                    freed += int(b)
                    if freed >= target:
                        break
                if ids:
                    marks = ",".join("?" for _ in ids)
                    self._conn.execute(f"DELETE FROM asr_chunks WHERE rowid IN ({marks})", ids)
            trans_n = self._conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
            if trans_n > self.max_entries:
                self._conn.execute(
                    "DELETE FROM translations WHERE rowid IN "
                    "(SELECT rowid FROM translations ORDER BY updated_at ASC LIMIT ?)",
                    (int(trans_n) - self.max_entries,),
                )
            self._conn.commit()
        except sqlite3.DatabaseError:
            pass
