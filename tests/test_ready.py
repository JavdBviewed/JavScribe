"""GET /ready 组件就绪自检（供应商化后版本）。

Run:  python3 tests/test_ready.py
Covers: 用途供应商齐全 → ready=true；缺转写/翻译 → fail + ready=false；
校对可选 → off；ja_only 时翻译不要求；代理字段凭据掩码。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.progress_api import ProgressHTTP  # noqa: E402
from jav_scribe.core import readiness as readinesslib  # noqa: E402


class FakeEngine:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.jobs: list = []
        self.paused = False

    def log(self, _msg: str) -> None:
        pass

    def stats(self) -> dict:
        return {"done": 0, "skipped": 0, "failed": 0}


def _cfg(watch: Path, *, mode: str = "zh", with_translation: bool = True,
         with_proofread: bool = False) -> dict:
    roles = {
        "transcription": {"provider": "p1", "model": "asr"},
        "translation": {"provider": "p1" if with_translation else "", "model": "mt" if with_translation else ""},
        "proofread": {"provider": "p1" if with_proofread else "", "model": "pf" if with_proofread else ""},
    }
    return {
        "providers": [
            {"id": "p1", "name": "测试供应商", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"},
        ],
        "roles": roles,
        "subtitle": {"formats": ["srt"], "lang_tag": "zh", "naming": "rename", "output_mode": mode},
        "watch": {"dirs": [str(watch)], "interval_s": 10},
    }


def _ready(base: str) -> dict:
    with urllib.request.urlopen(base + "/ready", timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode())


def _expect_ffmpeg() -> bool:
    from jav_scribe.core.ffmpeg_tools import resolve_ffmpeg

    return resolve_ffmpeg() is not None


def test_all_ready() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        watch = td / "watch"
        watch.mkdir()
        cfg = _cfg(watch)
        engine = FakeEngine(cfg)
        http = ProgressHTTP(engine, host="127.0.0.1", port=0, profile="server", inbox_dir=td / "inbox")
        http.start()
        try:
            rep = _ready(f"http://127.0.0.1:{http.server.server_address[1]}")
        finally:
            http.stop()
    assert rep["ok"] is True
    assert rep["device"] == "provider"
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["transcription"]["status"] == "ok"
    assert by_key["translation"]["status"] == "ok"
    assert by_key["watch"]["status"] == "ok"
    assert by_key["ffmpeg"]["status"] == ("ok" if _expect_ffmpeg() else "fail")
    assert by_key["disk"]["status"] in ("ok", "warn")
    # 可选：校对未配置 → off
    assert by_key["proofread"]["status"] == "off" and by_key["proofread"]["required"] is False
    # 本地模型/VAD/GPU/Emby/JASNA 检查不再存在
    for gone in ("model", "vad", "fe", "gpu", "polish", "emby", "jasna", "moss_runtime"):
        assert gone not in by_key, gone
    assert rep["ready"] == all(i["status"] == "ok" for i in rep["items"] if i["required"])


def test_missing_provider_fails() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        watch = td / "watch"
        watch.mkdir()
        cfg = _cfg(watch, with_translation=False)
        rep = readinesslib.build_readiness_report(cfg)
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["transcription"]["status"] == "ok"
    assert by_key["translation"]["status"] == "fail"
    assert by_key["translation"]["required"] is True
    assert "设置 → 模型" in by_key["translation"]["detail"]
    assert rep["ready"] is False


def test_missing_transcription_fails() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        watch = td / "watch"
        watch.mkdir()
        cfg = _cfg(watch)
        cfg["roles"]["transcription"] = {"provider": "", "model": ""}
        rep = readinesslib.build_readiness_report(cfg)
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["transcription"]["status"] == "fail"
    assert rep["ready"] is False


def test_ja_only_translation_optional() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        watch = td / "watch"
        watch.mkdir()
        cfg = _cfg(watch, mode="ja_only", with_translation=False)
        rep = readinesslib.build_readiness_report(cfg)
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["translation"]["status"] == "warn"
    assert by_key["translation"]["required"] is False
    assert rep["ready"] == all(i["status"] == "ok" for i in rep["items"] if i["required"])


def test_proofread_configured_ok() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        watch = td / "watch"
        watch.mkdir()
        cfg = _cfg(watch, with_proofread=True)
        rep = readinesslib.build_readiness_report(cfg)
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["proofread"]["status"] == "ok"
    assert "pf" in by_key["proofread"]["detail"]


def test_proxy_masking() -> None:
    os.environ["JAV_PROXY"] = "http://user:pass@192.168.0.1:10808"
    try:
        cfg = _cfg(Path("/nonexistent"))
        rep = readinesslib.build_readiness_report(cfg)
    finally:
        del os.environ["JAV_PROXY"]
    assert rep["proxy"] == "http://***@192.168.0.1:10808"
    by_key = {it["key"]: it for it in rep["items"]}
    assert by_key["proxy"]["status"] == "ok"
    assert "user:pass" not in json.dumps(rep, ensure_ascii=False)


def main() -> None:
    print("请用 pytest 运行本文件")


if __name__ == "__main__":
    main()
