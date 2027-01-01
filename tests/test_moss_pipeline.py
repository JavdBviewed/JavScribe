"""单任务流程：已有 SRT 输入、三模式输出、归档、供应商识别路径串接（不联网）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss import pipeline as pipeline_mod  # noqa: E402
from jav_scribe.core.moss.pipeline import configured_lang_tag, configured_mode, run_moss_task  # noqa: E402

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:02,000
こんにちは。

2
00:00:02,500 --> 00:00:05,000
元気ですか？
"""


def _cfg(mode: str = "zh") -> dict:
    return {
        "providers": [
            {"id": "p1", "name": "测试供应商", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"},
        ],
        "roles": {
            "transcription": {"provider": "p1", "model": "asr"},
            "translation": {"provider": "p1", "model": "mt"},
            "proofread": {"provider": "", "model": ""},
        },
        "subtitle": {"lang_tag": "zh", "output_mode": mode, "conflict": "skip",
                     "filter_vocalisations": False},
        "transcribe": {"chunk_target_s": 180, "language": "ja", "prompt": ""},
        "translate": {"target_lang": "简体中文", "timeout_s": 60, "cache_enabled": True,
                      "openai.json_schema": True, "openai.batch_size": 40},
        "polish": {"batch_lines": 60, "timeout_s": 600},
    }


class _FakeTranslate:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, cues, settings, **kwargs):
        self.calls.append([c["text"] for c in cues])
        return [f"译{i}" for i in range(len(cues))]


def test_mode_and_lang_helpers():
    assert configured_mode(_cfg("bilingual")) == "bilingual"
    assert configured_mode({"subtitle": {"output_mode": "bad"}}) == "zh"
    assert configured_lang_tag(_cfg("ja_only")) == "ja"
    assert configured_lang_tag(_cfg("zh")) == "zh"


def test_srt_input_zh_writes_outputs_and_archive(tmp_path, monkeypatch):
    src = tmp_path / "sample.ja.srt"
    src.write_text(SAMPLE_SRT, encoding="utf-8")
    fake = _FakeTranslate()
    monkeypatch.setattr(pipeline_mod, "translate_cues", fake)
    res = run_moss_task(src, _cfg("zh"), data_dir=tmp_path / "data", job_id="job1", task_index=0)
    assert res["mode"] == "zh" and res["lang_tag"] == "zh"
    assert res["out_path"].is_file()
    text = res["out_path"].read_text(encoding="utf-8")
    assert "译0" in text and "こんにちは" not in text
    assert len(fake.calls) == 1 and len(fake.calls[0]) == 2
    adir = Path(res["archive_dir"])
    assert (adir / "source.cues.json").is_file()
    assert (adir / "translations.json").is_file()
    assert (adir / "subtitles.zh.srt").is_file()
    assert (adir / "subtitles.bilingual.srt").is_file()
    assert (adir / "subtitles.ja_only.srt").is_file()
    meta = json.loads((adir / "meta.json").read_text(encoding="utf-8"))
    assert meta["mode"] == "zh"


def test_ja_only_skips_translation(tmp_path, monkeypatch):
    src = tmp_path / "sample.srt"
    src.write_text(SAMPLE_SRT, encoding="utf-8")
    fake = _FakeTranslate()
    monkeypatch.setattr(pipeline_mod, "translate_cues", fake)
    res = run_moss_task(src, _cfg("ja_only"), data_dir=tmp_path / "data", job_id="job2", task_index=1)
    assert res["lang_tag"] == "ja"
    assert fake.calls == []
    text = res["out_path"].read_text(encoding="utf-8")
    assert "こんにちは" in text
    adir = Path(res["archive_dir"])
    assert (adir / "subtitles.ja_only.srt").is_file()
    assert not (adir / "translations.json").exists()


def test_bilingual_contains_both_languages(tmp_path, monkeypatch):
    src = tmp_path / "sample.srt"
    src.write_text(SAMPLE_SRT, encoding="utf-8")
    monkeypatch.setattr(pipeline_mod, "translate_cues", _FakeTranslate())
    res = run_moss_task(src, _cfg("bilingual"), data_dir=None, job_id="j", task_index=0)
    text = res["out_path"].read_text(encoding="utf-8")
    assert "こんにちは" in text and "译0" in text
    assert res["archive_dir"] is None


def test_asr_path_feeds_planner(tmp_path, monkeypatch):
    src = tmp_path / "fake.mp4"
    src.write_bytes(b"")
    segs = [
        {"start": 0.0, "end": 2.0, "speaker": "S01", "text": "こんにちは。元気ですか？"},
        {"start": 2.2, "end": 4.0, "speaker": "S02", "text": "はい。"},
    ]
    monkeypatch.setattr(
        pipeline_mod, "transcribe_file",
        lambda *a, **k: {"segments": segs, "duration_s": 4.0},
    )
    monkeypatch.setattr(pipeline_mod, "translate_cues", _FakeTranslate())
    res = run_moss_task(src, _cfg("zh"), data_dir=tmp_path / "d", job_id="job3", task_index=0)
    assert res["duration_s"] == pytest.approx(4.0)
    # 第一段拆成两句，第二段一句 → 3 条字幕
    assert len(json.loads((Path(res["archive_dir"]) / "translations.json").read_text(encoding="utf-8"))["translations"]) == 3


def test_empty_asr_result_raises(tmp_path, monkeypatch):
    src = tmp_path / "fake.mp4"
    src.write_bytes(b"")
    monkeypatch.setattr(pipeline_mod, "transcribe_file", lambda *a, **k: {"segments": [], "duration_s": 1.0})
    with pytest.raises(RuntimeError):
        run_moss_task(src, _cfg("zh"), data_dir=None)
