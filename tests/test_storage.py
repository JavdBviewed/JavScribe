"""本机占用统计与手动清理（/storage/usage、/storage/cleanup）测试。

Run:  python3 tests/test_storage.py
Covers: 四类占用（识别缓存 / 翻译缓存 / 任务归档 / 临时与日志）统计、
活跃任务与 output_files 保护、写回影片旁的成品不触碰、归档按任务清理、
缓存清空 + 释放空间、日志按保留天数过期、缺失目录 / 空库 / 损坏库返回 0、
HTTP 接口（GET usage / POST cleanup / 非法分类 400）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss.cache import MossCache  # noqa: E402
from jav_scribe.core.progress_api import ProgressHTTP  # noqa: E402
from jav_scribe.core.storage import (  # noqa: E402
    cleanup_storage,
    collect_usage,
)
from jav_scribe.core.task import Job, Task, TaskStatus  # noqa: E402

DAY = 86400


def _file(p: Path, size: int = 100, age_days: float = 0.0) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    ts = time.time() - age_days * DAY
    os.utime(p, (ts, ts))
    return p


class FakeEngine:
    def __init__(self, cfg: dict, jobs: list | None = None, data_dir: Path | None = None) -> None:
        self.cfg = cfg
        self.jobs = jobs or []
        self.logs: list[str] = []
        self._data_dir = data_dir
        self.paused = False
        self.batch_paused_ids: list[str] = []

    @property
    def data_dir(self) -> Path | None:
        return self._data_dir

    def log(self, msg: str) -> None:
        self.logs.append(msg)


def _by_key(usage: dict) -> dict[str, dict]:
    return {c["key"]: c for c in usage["categories"]}


def _make_env(td: Path):
    data = td / "data"
    inbox = td / "inbox"
    data.mkdir()
    inbox.mkdir()

    # 缓存库：2 条识别 + 2 条翻译
    cache = MossCache(data / "cache" / "asr-chunks.db")
    cache.asr_put("sig1", "pcm1", [{"start": 0.0, "end": 1.0, "speaker": "", "text": "あ" * 5000}])
    cache.asr_put("sig2", "pcm2", [{"start": 0.0, "end": 1.0, "speaker": "", "text": "い" * 5000}])
    cache.trans_put("k1", "你" * 8000)
    cache.trans_put("k2", "好" * 1000)
    # MossCache 批量写按 16/32 条提交；测试里显式提交后才能被其它连接统计到
    assert cache._conn is not None
    cache._conn.commit()
    cache.close()

    # 归档：活跃任务目录 + 终态任务目录
    active_arch = data / "outputs" / "job-active" / "000"
    done_arch = data / "outputs" / "job-done" / "000"
    _file(active_arch / "source.cues.json", 120)
    _file(done_arch / "subtitles.zh.srt", 300)
    _file(done_arch / "meta.json", 60)

    # inbox：活跃任务音频、普通缓存、已完成任务结果字幕、上传残留、非缓存文件
    busy = _file(inbox / "busy.opus", 80)
    old = _file(inbox / "old.mp4.opus", 40)
    done_srt = _file(inbox / "done.zh.srt", 90)
    _file(inbox / "video.mp4", 500)  # 非缓存扩展名：不计、不动
    old_upload = _file(inbox / ".upload.1.2.3.opus", 30, age_days=1)
    recent_upload = _file(inbox / ".upload.1.2.4.opus", 31)

    # 临时与日志
    broken = _file(data / "cache" / "asr-chunks.db.broken.1", 20, age_days=10)
    tmp_file = _file(data / "tmp" / "leftover.bin", 25)
    old_log = _file(data / "serve.log", 70, age_days=8)
    fresh_log = _file(data / "fresh.log", 71)
    old_dir_log = _file(data / "logs" / "jav-scribe-old.log", 72, age_days=8)
    new_dir_log = _file(data / "logs" / "jav-scribe-new.log", 73)

    # 写回影片旁的成品字幕（管理目录之外）：任何清理都不许触碰
    written_back = _file(td / "movie.zh.srt", 110, age_days=30)

    active_task = Task(
        path=busy, status=TaskStatus.RUNNING, restored_path=busy,
        output_files=[],
    )
    done_task = Task(
        path=inbox / "done-video.mp4", status=TaskStatus.DONE,
        output_files=[done_srt],
    )
    jobs = [Job(id="job-active", files=[active_task]), Job(id="job-done", files=[done_task])]
    engine = FakeEngine({"storage": {"retention_days": 7}}, jobs=jobs, data_dir=data)
    paths = {
        "data": data, "inbox": inbox, "busy": busy, "old": old, "done_srt": done_srt,
        "old_upload": old_upload, "recent_upload": recent_upload, "broken": broken,
        "tmp_file": tmp_file, "old_log": old_log, "fresh_log": fresh_log,
        "old_dir_log": old_dir_log, "new_dir_log": new_dir_log,
        "active_arch": active_arch.parent, "done_arch": done_arch.parent,
        "written_back": written_back,
    }
    return engine, paths


def test_usage_categories_and_empty() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        # 空目录 / 不存在的目录：全 0，不抛
        empty = FakeEngine({"storage": {"retention_days": 7}}, data_dir=td / "nope")
        usage = collect_usage(empty, td / "no-inbox")
        assert usage["ok"] is True
        assert usage["total_bytes"] == 0
        for c in usage["categories"]:
            assert c["bytes"] == 0 and c["items"] == 0, c
        assert [c["key"] for c in usage["categories"]] == [
            "asr_cache", "translation_cache", "archive", "temp"
        ]
        assert [c["label"] for c in usage["categories"]] == [
            "日语识别缓存", "中文翻译缓存", "任务归档", "临时与日志"
        ]
        assert usage["archive_dir"].endswith("outputs")

        engine, p = _make_env(td)
        u = _by_key(collect_usage(engine, p["inbox"]))
        assert u["asr_cache"]["items"] == 2 and u["asr_cache"]["bytes"] > 0
        assert u["translation_cache"]["items"] == 2 and u["translation_cache"]["bytes"] > 0
        # 归档：活跃 + 终态两个任务目录的文件
        assert u["archive"]["items"] == 3
        assert u["archive"]["bytes"] == 120 + 300 + 60
        # 临时：inbox 缓存 4（busy/old/done_srt/old_upload/recent_upload 共 5）+ tmp 1 + broken 1 + 日志 4
        assert u["temp"]["items"] == 5 + 1 + 1 + 4, u["temp"]
        assert u["temp"]["bytes"] == 80 + 40 + 90 + 30 + 31 + 25 + 20 + 70 + 71 + 72 + 73
        full = collect_usage(engine, p["inbox"])
        assert full["total_bytes"] == sum(c["bytes"] for c in full["categories"])
    print("test_usage_categories_and_empty PASSED")


def test_cleanup_cache_tables() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        engine, p = _make_env(td)
        before = _by_key(collect_usage(engine, p["inbox"]))
        res = cleanup_storage(engine, ["asr_cache", "translation_cache"], p["inbox"])
        assert res["ok"] is True
        by = {c["key"]: c for c in res["categories"]}
        assert by["asr_cache"]["deleted"] == 2
        assert by["translation_cache"]["deleted"] == 2
        assert by["archive"]["deleted"] == 0 and by["temp"]["deleted"] == 0
        assert res["deleted"] == 4
        assert res["freed_bytes"] > 0
        # 表已清空：再次 usage 为 0（空库返回 0）
        after = _by_key(collect_usage(engine, p["inbox"]))
        assert after["asr_cache"]["bytes"] == 0 and after["asr_cache"]["items"] == 0
        assert after["translation_cache"]["bytes"] == 0 and after["translation_cache"]["items"] == 0
        assert before["archive"]["bytes"] == after["archive"]["bytes"]
        # 再清一次：删除 0，不报错
        res2 = cleanup_storage(engine, ["asr_cache", "translation_cache"], p["inbox"])
        assert res2["deleted"] == 0
        assert any("清理" in m for m in engine.logs)
    print("test_cleanup_cache_tables PASSED")


def test_cleanup_archive_and_temp_protection() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        engine, p = _make_env(td)
        res = cleanup_storage(engine, ["archive", "temp"], p["inbox"])
        by = {c["key"]: c for c in res["categories"]}
        # 归档：终态任务目录删掉（2 文件），活跃任务目录保留
        assert by["archive"]["deleted"] == 2
        assert not p["done_arch"].exists()
        assert p["active_arch"].exists()
        assert (p["active_arch"] / "000" / "source.cues.json").exists()
        # 临时：busy（活跃任务）与 done_srt（output_files）保留；video.mp4 不是候选不动
        assert p["busy"].exists() and p["done_srt"].exists()
        assert not p["old"].exists()
        assert p["recent_upload"].exists(), "刚生成的上传残留视为上传中，跳过"
        assert not p["old_upload"].exists()
        assert not p["broken"].exists()
        assert not p["tmp_file"].exists()
        # 日志：过期删除，新的保留
        assert not p["old_log"].exists() and p["fresh_log"].exists()
        assert not p["old_dir_log"].exists() and p["new_dir_log"].exists()
        # 写回影片旁的成品字幕永远不碰
        assert p["written_back"].exists()
        assert by["archive"]["skipped"] >= 1
        assert by["temp"]["skipped"] >= 3  # busy / done_srt / recent_upload / 新日志
        # 清后占用：归档只剩活跃任务文件，临时只剩受保护文件
        u = _by_key(collect_usage(engine, p["inbox"]))
        assert u["archive"]["items"] == 1 and u["archive"]["bytes"] == 120
        assert u["temp"]["items"] == 5  # busy / done_srt / recent_upload / fresh_log / new_dir_log
        assert u["temp"]["bytes"] == 80 + 90 + 31 + 71 + 73
    print("test_cleanup_archive_and_temp_protection PASSED")


def test_cleanup_all_and_unknown_category() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        engine, p = _make_env(td)
        res = cleanup_storage(engine, ["asr_cache", "translation_cache", "archive", "temp"], p["inbox"])
        assert res["categories"] and all(c["deleted"] >= 0 for c in res["categories"])
        assert res["usage"]["total_bytes"] == sum(c["bytes"] for c in res["usage"]["categories"])
        from jav_scribe.core.storage import validate_categories

        assert validate_categories(None) == ["asr_cache", "translation_cache", "archive", "temp"]
        try:
            validate_categories(["nope"])
        except ValueError as ex:
            assert "不支持的分类" in str(ex)
        else:
            raise AssertionError("未知分类应被拒绝")
        try:
            validate_categories([])
        except ValueError:
            pass
        else:
            raise AssertionError("空分类应被拒绝")
    print("test_cleanup_all_and_unknown_category PASSED")


def test_corrupt_cache_db_is_zero() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        data = td / "data"
        (data / "cache").mkdir(parents=True)
        (data / "cache" / "asr-chunks.db").write_bytes(b"not a sqlite database")
        engine = FakeEngine({"storage": {"retention_days": 7}}, data_dir=data)
        usage = collect_usage(engine, td / "inbox")
        assert usage["total_bytes"] == 0
        res = cleanup_storage(engine, ["asr_cache", "translation_cache"], td / "inbox")
        assert res["ok"] is True
        assert res["deleted"] == 0
    print("test_corrupt_cache_db_is_zero PASSED")


def _http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        return ex.code, json.loads(ex.read().decode())


def test_http_storage_endpoints() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        engine, p = _make_env(td)
        http = ProgressHTTP(
            engine, host="127.0.0.1", port=0, profile="server",
            inbox_dir=p["inbox"],
        )
        http.start()
        base = f"http://127.0.0.1:{http.server.server_address[1]}"
        try:
            code, usage = _http("GET", base + "/storage/usage")
            assert code == 200 and usage["ok"] is True
            by = _by_key(usage)
            assert by["asr_cache"]["items"] == 2
            assert by["archive"]["items"] == 3

            code, bad = _http("POST", base + "/storage/cleanup", {"categories": ["nope"]})
            assert code == 400 and "不支持的分类" in bad["error"]

            code, res = _http("POST", base + "/storage/cleanup", {"categories": ["archive", "temp"]})
            assert code == 200 and res["ok"] is True
            assert res["deleted"] >= 4
            assert res["freed_bytes"] > 0
            assert res["usage"]["ok"] is True
            assert not p["done_arch"].exists()
            assert p["active_arch"].exists()
            assert p["busy"].exists() and p["done_srt"].exists()
            assert p["written_back"].exists()

            # 省略 categories = 全部分类
            code, res2 = _http("POST", base + "/storage/cleanup", {})
            assert code == 200 and res2["ok"] is True
            assert {c["key"] for c in res2["categories"]} == {
                "asr_cache", "translation_cache", "archive", "temp"
            }

            # 空 / 缺失目录：200 全 0，不 500
            empty_engine = FakeEngine({"storage": {"retention_days": 7}}, data_dir=td / "missing")
            empty_http = ProgressHTTP(empty_engine, host="127.0.0.1", port=0,
                                      inbox_dir=td / "missing-inbox")
            empty_http.start()
            try:
                ebase = f"http://127.0.0.1:{empty_http.server.server_address[1]}"
                code, eu = _http("GET", ebase + "/storage/usage")
                assert code == 200 and eu["total_bytes"] == 0
                code, er = _http("POST", ebase + "/storage/cleanup", {"categories": ["archive", "temp"]})
                assert code == 200 and er["deleted"] == 0 and er["freed_bytes"] == 0
            finally:
                empty_http.stop()
        finally:
            http.stop()
    print("test_http_storage_endpoints PASSED")


if __name__ == "__main__":
    test_usage_categories_and_empty()
    test_cleanup_cache_tables()
    test_cleanup_archive_and_temp_protection()
    test_cleanup_all_and_unknown_category()
    test_corrupt_cache_db_is_zero()
    test_http_storage_endpoints()
    print("ALL STORAGE TESTS PASSED")
