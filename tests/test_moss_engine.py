"""Engine 的 MOSS 分支：任务流转、命名、冲突另存、SRT 输入（不用 GPU）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core import engine as engine_mod  # noqa: E402
from jav_scribe.core.moss import pipeline as moss_pipeline  # noqa: E402
from jav_scribe.core.task import TaskStatus  # noqa: E402

SRT_OUT = "1\n00:00:00,000 --> 00:00:01,000\n你好\n"


def _cfg(tmp_path: Path) -> dict:
    return {
        "infer": {"engine": "moss", "model": "models", "device": "cuda", "log_level": "DEBUG"},
        "subtitle": {
            "formats": ["srt"], "lang_tag": "zh", "naming": "rename", "output_dir": None,
            "skip_if_exists": True, "overwrite": False, "tag_formats": ["srt"],
            "output_mode": "zh", "conflict": "skip", "marker": False,
        },
        "moss": {
            "runtime_dir": str(tmp_path / "rt"), "model_path": str(tmp_path / "m.gguf"),
            "mmproj_path": str(tmp_path / "mm.gguf"), "prompt": "", "hotwords": "",
        },
        "translate": {"backend": "openai", "target_lang": "简体中文",
                      "openai.base_url": "http://x/v1", "openai.model": "t"},
        "polish": {"enabled": False},
        "emby": {"enabled": False},
        "jasna": {"enabled": False},
        "storage": {"retention_days": 7},
    }


def _install_fake(monkeypatch, *, lang_tag: str = "zh", fail: Exception | None = None):
    def fake_run(source, cfg, **kwargs):
        if fail is not None:
            raise fail
        kw_phase = kwargs.get("on_phase")
        kw_progress = kwargs.get("on_progress")
        if kw_phase:
            kw_phase("rendering")
        if kw_progress:
            kw_progress(0.99, "生成字幕中")
        out = source.with_name(f"{source.stem}.moss-{cfg.get('subtitle', {}).get('output_mode', 'zh')}.srt")
        out.write_text(SRT_OUT if lang_tag != "ja" else "1\n00:00:00,000 --> 00:00:01,000\nこんにちは\n",
                       encoding="utf-8")
        return {"out_path": out, "lang_tag": lang_tag, "mode": "zh", "duration_s": 1.0, "archive_dir": None}

    monkeypatch.setattr(moss_pipeline, "run_moss_task", fake_run)


def _engine(cfg: dict, data_dir: Path):
    return engine_mod.Engine(cfg, log=lambda _s: None, data_dir=data_dir)


def test_engine_kind_and_expand(tmp_path, monkeypatch):
    src_video = tmp_path / "a.mp4"
    src_video.write_bytes(b"x")
    src_srt = tmp_path / "a.srt"
    src_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nこんにちは\n", encoding="utf-8")
    cfg = _cfg(tmp_path)
    _install_fake(monkeypatch)
    eng = _engine(cfg, tmp_path / "data")
    assert eng.engine_kind == "moss"
    assert eng.expand([src_video, src_srt]) == [src_video, src_srt]

    cfg2 = dict(cfg)
    cfg2["infer"] = {**cfg["infer"], "engine": "chickenrice"}
    eng2 = _engine(cfg2, tmp_path / "data2")
    assert eng2.expand([src_video, src_srt]) == [src_video]


def test_moss_task_reaches_done_and_names_file(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x")
    _install_fake(monkeypatch)
    eng = _engine(_cfg(tmp_path), tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    task = job.files[0]
    assert task.status == TaskStatus.DONE, task.message
    final = tmp_path / "sample.zh.srt"
    assert final.is_file()
    assert task.output_files and task.output_files[0] == final
    assert task.progress == 1.0


def test_conflict_rename_keeps_old_file(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x")
    old = tmp_path / "sample.zh.srt"
    old.write_text("old", encoding="utf-8")
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["conflict"] = "rename"
    _install_fake(monkeypatch)
    eng = _engine(cfg, tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    assert job.files[0].status == TaskStatus.DONE, job.files[0].message
    assert old.read_text(encoding="utf-8") == "old"
    assert (tmp_path / "sample.zh (2).srt").is_file()


def test_conflict_skip_leaves_existing(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x")
    old = tmp_path / "sample.zh.srt"
    old.write_text("old", encoding="utf-8")
    _install_fake(monkeypatch)
    eng = _engine(_cfg(tmp_path), tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    task = job.files[0]
    assert task.status == TaskStatus.SKIPPED
    assert old.read_text(encoding="utf-8") == "old"


def test_moss_failure_marks_error(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x")
    _install_fake(monkeypatch, fail=RuntimeError("MOSS 未配置完整：moss.model_path"))
    eng = _engine(_cfg(tmp_path), tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    task = job.files[0]
    assert task.status == TaskStatus.ERROR
    assert "MOSS 未配置完整" in task.message


def test_ja_only_lang_tag_from_engine(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x")
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["output_mode"] = "ja_only"
    _install_fake(monkeypatch, lang_tag="ja")
    eng = _engine(cfg, tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    assert job.files[0].status == TaskStatus.DONE, job.files[0].message
    assert (tmp_path / "sample.ja.srt").is_file()


def test_imported_srt_source_never_overwritten(tmp_path, monkeypatch):
    src = tmp_path / "sample.zh.srt"
    original = "1\n00:00:00,000 --> 00:00:01,000\n导入源\n"
    src.write_text(original, encoding="utf-8")
    cfg = _cfg(tmp_path)
    cfg["subtitle"]["conflict"] = "overwrite"
    _install_fake(monkeypatch)
    eng = _engine(cfg, tmp_path / "data")
    job = eng.submit([src], run_in_thread=False)
    assert job.files[0].status == TaskStatus.DONE, job.files[0].message
    assert src.read_text(encoding="utf-8") == original
    assert (tmp_path / "sample.zh (2).srt").is_file()
