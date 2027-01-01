"""转写并发（worker 池）测试。

用「慢响应」的假供应商转写（猴补丁 run_moss_task）观测同一时刻 RUNNING 的任务数，
验证串行默认 / 并发派发 / 热调并发 / 挂起跳过 / 取消补位 / stop。

Run: python3 tests/test_concurrency.py  （或随 pytest 收集）
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.engine import Engine  # noqa: E402
from jav_scribe.core.task import TaskStatus  # noqa: E402
from fake_provider import install_fake_provider, provider_cfg  # noqa: E402


def _cfg(concurrency: int | None = None) -> dict:
    cfg = provider_cfg()
    if concurrency is not None:
        cfg["transcribe"]["concurrency"] = concurrency
    return cfg


def _mk_video(tmp: Path, name: str) -> Path:
    v = tmp / name
    v.write_bytes(b"fake")
    return v


def _running_count(engine: Engine) -> int:
    n = 0
    for j in engine.jobs:
        for t in j.files:
            if t.status == TaskStatus.RUNNING:
                n += 1
    return n


def _wait_done(jobs, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(j.done for j in jobs):
            return
        time.sleep(0.05)
    raise AssertionError(f"超时：任务未完成 {[(j.id, [t.status for t in j.files]) for j in jobs]}")


def _observed_max_running(engine: Engine, stop_when, timeout: float = 60.0) -> int:
    """轮询直到 stop_when() 为真，返回期间观察到的最大并发 RUNNING 数。"""
    peak = 0
    deadline = time.time() + timeout
    while time.time() < deadline:
        peak = max(peak, _running_count(engine))
        if stop_when():
            return peak
        time.sleep(0.03)
    raise AssertionError("观测超时")


def test_default_serial(monkeypatch) -> None:
    """未配置并发 → 串行：两任务任何时刻最多 1 个 RUNNING，且都完成。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv")
        engine = Engine(_cfg(), log=lambda s: None)
        try:
            assert engine.concurrency == 1
            j1 = engine.submit([v1])
            j2 = engine.submit([v2])
            peak = _observed_max_running(engine, lambda: j1.done and j2.done)
            assert peak == 1, f"默认应串行，观察到峰值 {peak}"
            assert j1.files[0].status == TaskStatus.DONE
            assert j2.files[0].status == TaskStatus.DONE
        finally:
            engine.stop()
    print("  test_default_serial OK")


def test_parallel_two(monkeypatch) -> None:
    """concurrency=2 → 两个慢任务真正并行（峰值 RUNNING=2）。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv")
        engine = Engine(_cfg(concurrency=2), log=lambda s: None)
        try:
            j1 = engine.submit([v1])
            j2 = engine.submit([v2])
            peak = _observed_max_running(engine, lambda: j1.done and j2.done)
            assert peak == 2, f"应并行 2，观察到峰值 {peak}"
            assert (v1.with_name("a.zh.srt")).is_file()
            assert (v2.with_name("b.zh.srt")).is_file()
        finally:
            engine.stop()
    print("  test_parallel_two OK")


def test_hot_concurrency_change(monkeypatch) -> None:
    """运行中热调 1→2：首任务跑完后，后续两任务并行。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2, v3 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv"), _mk_video(tmp, "c.mkv")
        engine = Engine(_cfg(concurrency=1), log=lambda s: None)
        try:
            j1 = engine.submit([v1])
            j2 = engine.submit([v2])
            j3 = engine.submit([v3])
            # 首任务开跑后把并发提到 2
            while not j1.files[0].started:
                time.sleep(0.02)
            engine.cfg["transcribe"]["concurrency"] = 2
            peak = _observed_max_running(engine, lambda: j1.done and j2.done and j3.done)
            assert peak == 2, f"热调后应观察到并行 2，峰值 {peak}"
            for j in (j1, j2, j3):
                assert j.files[0].status == TaskStatus.DONE, j.files[0].to_dict()
        finally:
            engine.stop()
    print("  test_hot_concurrency_change OK")


def test_paused_job_skipped_in_pool(monkeypatch) -> None:
    """并发=1：队头任务被挂起时，worker 应越过它取下一个任务。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2, v3 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv"), _mk_video(tmp, "c.mkv")
        engine = Engine(_cfg(concurrency=1), log=lambda s: None)
        try:
            j1 = engine.submit([v1])
            j2 = engine.submit([v2])
            j3 = engine.submit([v3])
            # j1 已开跑（占满唯一槽位）时挂起 j2：此时 j2 必在排队，判定确定
            while j1.files[0].started is None:
                time.sleep(0.02)
            assert engine.pause_job(j2.id) == "paused", "j2 应处于排队可挂起状态"
            _wait_done([j1])
            # j1 结束后：j2 挂起被跳过，j3 开跑
            deadline = time.time() + 30
            while time.time() < deadline and j3.files[0].started is None:
                time.sleep(0.02)
            assert j3.files[0].started is not None, "j2 挂起不应阻塞 j3"
            assert j2.files[0].status == TaskStatus.PENDING, "挂起者保持排队"
            assert engine.resume_job(j2.id) == "resumed"
            _wait_done([j2, j3])
            assert j2.files[0].status == TaskStatus.DONE
        finally:
            engine.stop()
    print("  test_paused_job_skipped_in_pool OK")


def test_pause_commit_race(monkeypatch) -> None:
    """竞态回归：pause 与开跑提交（committed）同锁互斥。"""
    install_fake_provider(monkeypatch, delay=0.15)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        saw_paused = saw_running = False
        for _ in range(40):
            d = tmp / f"iter{time.time_ns()}"
            d.mkdir(parents=True, exist_ok=True)
            v1 = _mk_video(d, "a.mkv")
            v2 = _mk_video(d, "b.mkv")
            engine = Engine(_cfg(concurrency=1), log=lambda s: None)
            try:
                j1 = engine.submit([v1])
                j2 = engine.submit([v2])
                res = None
                deadline = time.time() + 10
                while time.time() < deadline:
                    if j1.done:
                        res = engine.pause_job(j2.id)
                        if res == "paused":
                            assert j2.files[0].status == TaskStatus.PENDING, "paused 成功必须保持排队"
                            saw_paused = True
                        elif res == "running":
                            saw_running = True
                        else:
                            raise AssertionError(f"意外返回: {res}")
                        break
                    time.sleep(0.001)
                assert res in ("paused", "running"), "窗口内未能观测到交接"
                if res == "paused":
                    assert engine.resume_job(j2.id) == "resumed"
                _wait_done([j1, j2])
                assert j2.files[0].status == TaskStatus.DONE
            finally:
                engine.stop()
        print(f"    （观测到 paused 交接 {saw_paused} / running 交接 {saw_running}）")
    print("  test_pause_commit_race OK")


def test_cancel_queued_releases_slot(monkeypatch) -> None:
    """并发=1：取消排队任务后，其后的任务应立即补位（不等 worker 结束）。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2, v3 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv"), _mk_video(tmp, "c.mkv")
        engine = Engine(_cfg(concurrency=1), log=lambda s: None)
        try:
            j1 = engine.submit([v1])
            j2 = engine.submit([v2])
            j3 = engine.submit([v3])
            while not j1.files[0].started:
                time.sleep(0.02)
            assert engine.cancel_job(j2.id) == "canceled"
            # j1 仍在跑（1.2s 慢响应），j3 应已补位开跑
            deadline = time.time() + 5
            while time.time() < deadline and j3.files[0].started is None:
                time.sleep(0.02)
            assert j3.files[0].started is not None, "取消排队任务后 j3 应立即补位"
            _wait_done([j1, j3])
            assert j2.files[0].status == TaskStatus.CANCELED
        finally:
            engine.stop()
    print("  test_cancel_queued_releases_slot OK")


def test_stop_cancels_running(monkeypatch) -> None:
    """stop() 应让在途转写协作中止（并发 2 双任务场景）。"""
    install_fake_provider(monkeypatch, delay=1.2)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v1, v2 = _mk_video(tmp, "a.mkv"), _mk_video(tmp, "b.mkv")
        engine = Engine(_cfg(concurrency=2), log=lambda s: None)
        j1 = engine.submit([v1])
        j2 = engine.submit([v2])
        deadline = time.time() + 30
        while time.time() < deadline and not (
            j1.files[0].started and j2.files[0].started
        ):
            time.sleep(0.02)
        assert j1.files[0].started and j2.files[0].started, "应双任务并行在途"
        engine.stop()
        _wait_done([j1, j2], timeout=30)
        assert j1.files[0].status == TaskStatus.CANCELED, j1.files[0].to_dict()
        assert j2.files[0].status == TaskStatus.CANCELED, j2.files[0].to_dict()
    print("  test_stop_cancels_running OK")


def test_concurrency_range() -> None:
    """并发度读取 transcribe.concurrency：1~4 夹取。"""
    engine = Engine({"transcribe": {"concurrency": 2}}, log=lambda s: None)
    try:
        assert engine.concurrency == 2
        engine.cfg["transcribe"]["concurrency"] = 99
        assert engine.concurrency == 4
        engine.cfg["transcribe"]["concurrency"] = 0
        assert engine.concurrency == 1
    finally:
        engine.stop()
    print("  test_concurrency_range OK")


def main() -> None:
    print("请用 pytest 运行本文件")


if __name__ == "__main__":
    main()
