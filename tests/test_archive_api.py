"""归档导出与仅重译接口测试（假翻译，不联网）。"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core import engine as engine_mod  # noqa: E402
from jav_scribe.core.moss import pipeline as moss_pipeline  # noqa: E402
from jav_scribe.core.progress_api import ProgressHTTP  # noqa: E402
from jav_scribe.core.task import TaskStatus  # noqa: E402
from fake_provider import provider_cfg  # noqa: E402

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:02,000
こんにちは。

2
00:00:02,500 --> 00:00:05,000
元気ですか？
"""


def _cfg() -> dict:
    return provider_cfg(subtitle={
        "output_mode": "zh", "conflict": "overwrite", "marker": False,
    })


class _Translator:
    def __init__(self) -> None:
        self.round = 0
        self.fail = False

    def __call__(self, cues, settings, **kwargs):
        if self.fail:
            raise RuntimeError("翻译接口不可用")
        self.round += 1
        return [f"第{self.round}轮译{i}" for i in range(len(cues))]


def _request(method: str, url: str):
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    if method == "POST":
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as ex:
        return ex.code, dict(ex.headers), ex.read()


def _json(method: str, url: str):
    status, _headers, body = _request(method, url)
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, {"raw": body.decode("utf-8", "replace")}


def _wait_retranslate(base: str, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        status, data = _json("GET", f"{base}/jobs/{job_id}")
        if status == 200 and isinstance(data, dict):
            last = data
            f = (data.get("files") or [{}])[0]
            if f.get("status") == "done" and f.get("retranslate_state") != "running":
                return data
        time.sleep(0.02)
    raise AssertionError(f"仅重译未在 {timeout}s 内完成: {last}")


def _setup(tmp_path: Path, monkeypatch):
    src = tmp_path / "sample.ja.srt"
    src.write_text(SAMPLE_SRT, encoding="utf-8")
    translator = _Translator()
    monkeypatch.setattr(moss_pipeline, "translate_cues", translator)
    cfg = _cfg()
    eng = engine_mod.Engine(cfg, log=lambda _s: None, data_dir=tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    assert job.files[0].status == TaskStatus.DONE, job.files[0].message
    http = ProgressHTTP(eng, host="127.0.0.1", port=0, inbox_dir=tmp_path / "inbox")
    http.start()
    base = f"http://127.0.0.1:{http.server.server_address[1]}"
    return eng, job, http, base, src, translator


def test_archive_list_and_export_modes(tmp_path, monkeypatch):
    _eng, job, http, base, _src, _tr = _setup(tmp_path, monkeypatch)
    try:
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive?index=0")
        assert status == 200
        assert data["available"] is True
        assert data["modes"] == ["zh", "bilingual", "ja_only"]
        assert data["cue_count"] == 2
        assert data["meta"]["target_lang"] == "简体中文"

        status, headers, body = _request("GET", f"{base}/jobs/{job.id}/archive/zh?index=0")
        assert status == 200
        zh_text = body.decode("utf-8")
        assert "第1轮译0" in zh_text and "こんにちは" not in zh_text
        assert "sample.zh.srt" in headers.get("Content-Disposition", "")

        status, headers, body = _request("GET", f"{base}/jobs/{job.id}/archive/bilingual?index=0")
        assert status == 200
        bi_text = body.decode("utf-8")
        assert "こんにちは" in bi_text and "第1轮译0" in bi_text
        assert "sample.bilingual.srt" in headers.get("Content-Disposition", "")

        status, headers, body = _request("GET", f"{base}/jobs/{job.id}/archive/ja_only?index=0")
        assert status == 200
        ja_text = body.decode("utf-8")
        assert "こんにちは" in ja_text and "第1轮译0" not in ja_text
        assert "sample.ja.srt" in headers.get("Content-Disposition", "")

        # 非法/缺失请求
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive?index=9")
        assert status == 400
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive?index=x")
        assert status == 400
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive/nope?index=0")
        assert status == 404
        status, data = _json("GET", f"{base}/jobs/no-such-job/archive")
        assert status == 404
    finally:
        http.stop()


def test_retranslate_updates_archive_and_output(tmp_path, monkeypatch):
    eng, job, http, base, src, translator = _setup(tmp_path, monkeypatch)
    try:
        # 切换当前设置为双语输出 + 新风格：重译应沿用归档原文并更新所有归档模式
        eng.cfg["subtitle"]["output_mode"] = "bilingual"
        eng.cfg["translate"]["style"] = "更口语"
        status, data = _json("POST", f"{base}/jobs/{job.id}/archive/retranslate?index=0")
        assert status == 202 and data["ok"] is True and data["state"] == "running"

        jd = _wait_retranslate(base, job.id)
        f = jd["files"][0]
        assert f["status"] == "done" and f["message"] == "重译完成"
        assert f["retranslate_state"] == ""
        assert translator.round == 2

        archive = tmp_path / "data" / "outputs" / job.id / "000"
        translations = json.loads((archive / "translations.json").read_text(encoding="utf-8"))
        assert translations["translations"][0] == "第2轮译0"
        assert "第2轮译0" in (archive / "subtitles.zh.srt").read_text(encoding="utf-8")
        bi = (archive / "subtitles.bilingual.srt").read_text(encoding="utf-8")
        assert "こんにちは" in bi and "第2轮译0" in bi
        meta = json.loads((archive / "meta.json").read_text(encoding="utf-8"))
        assert meta["mode"] == "bilingual" and meta["target_lang"] == "简体中文"
        assert "updated" in meta and meta["source"] == "sample.ja.srt"

        # 主结果文件按当前输出模式原地更新（覆盖旧中文结果）
        final = src.with_name("sample.zh.srt").read_text(encoding="utf-8")
        assert "こんにちは" in final and "第2轮译0" in final
        assert f["output_files"] == [str(src.with_name("sample.zh.srt"))]

        # 重复发起（刚完成）可再次重译
        status, _data = _json("POST", f"{base}/jobs/{job.id}/archive/retranslate?index=0")
        assert status == 202
        jd = _wait_retranslate(base, job.id)
        assert jd["files"][0]["message"] == "重译完成"
        assert translator.round == 3
    finally:
        http.stop()


def test_retranslate_failure_keeps_previous_result(tmp_path, monkeypatch):
    _eng, job, http, base, src, translator = _setup(tmp_path, monkeypatch)
    try:
        archive = tmp_path / "data" / "outputs" / job.id / "000"
        before = (archive / "translations.json").read_text(encoding="utf-8")
        final_before = src.with_name("sample.zh.srt").read_text(encoding="utf-8")
        translator.fail = True
        status, _data = _json("POST", f"{base}/jobs/{job.id}/archive/retranslate?index=0")
        assert status == 202
        jd = _wait_retranslate(base, job.id)
        f = jd["files"][0]
        assert f["status"] == "done"
        assert f["retranslate_state"] == "error"
        assert f["message"].startswith("重译失败")
        assert "翻译接口不可用" in f["retranslate_error"]
        assert (archive / "translations.json").read_text(encoding="utf-8") == before
        assert src.with_name("sample.zh.srt").read_text(encoding="utf-8") == final_before
    finally:
        http.stop()


def test_archive_missing_disables_retranslate(tmp_path, monkeypatch):
    src = tmp_path / "noarchive.ja.srt"
    src.write_text(SAMPLE_SRT, encoding="utf-8")
    monkeypatch.setattr(moss_pipeline, "translate_cues", _Translator())
    eng = engine_mod.Engine(_cfg(), log=lambda _s: None, data_dir=None)
    job = eng.submit([src], run_in_thread=False)
    assert job.files[0].status == TaskStatus.DONE
    http = ProgressHTTP(eng, host="127.0.0.1", port=0, inbox_dir=tmp_path / "inbox")
    http.start()
    base = f"http://127.0.0.1:{http.server.server_address[1]}"
    try:
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive?index=0")
        assert status == 200 and data["available"] is False and data["modes"] == []
        status, data = _json("GET", f"{base}/jobs/{job.id}/archive/zh?index=0")
        assert status == 404
        status, data = _json("POST", f"{base}/jobs/{job.id}/archive/retranslate?index=0")
        assert status == 409 and "没有可重译的归档" in data["error"]
    finally:
        http.stop()
