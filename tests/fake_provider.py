"""测试用的假供应商配置与假转写链路（不联网、不装模型）。

Engine 的队列/暂停/取消/统计测试只需要「每个文件跑完写出一份 srt」的链路；
这里把引擎内部懒导入的 ``moss.pipeline.run_moss_task`` 猴补丁成可控的假实现，
同时提供按供应商语义构造的配置骨架（providers/roles/transcribe/translate）。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from jav_scribe.core.moss import pipeline as moss_pipeline
from jav_scribe.core.moss.errors import JobCancelledError

SRT_OK = "1\n00:00:01,000 --> 00:00:02,000\n你好\n"


def provider_cfg(**overrides: Any) -> dict:
    """按「设置 → 模型」的供应商语义构造最小配置。"""
    cfg: dict[str, Any] = {
        "providers": [
            {"id": "p1", "name": "测试供应商", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"},
        ],
        "roles": {
            "transcription": {"provider": "p1", "model": "asr-model"},
            "translation": {"provider": "p1", "model": "mt-model"},
            "proofread": {"provider": "", "model": ""},
        },
        "transcribe": {
            "chunk_target_s": 180,
            "language": "ja",
            "prompt": "",
            "concurrency": 1,
        },
        "subtitle": {
            "formats": ["srt"],
            "lang_tag": "zh",
            "naming": "rename",
            "output_dir": None,
            "skip_if_exists": True,
            "overwrite": False,
            "tag_formats": ["srt", "vtt"],
            "skip_embedded": "target",
            "embedded_langs": ["zh"],
            "marker": True,
            "output_mode": "zh",
            "conflict": "auto",
            "filter_vocalisations": False,
        },
        "translate": {
            "target_lang": "简体中文",
            "style": "",
            "glossary": "",
            "term_male": "",
            "term_female": "",
            "timeout_s": 300,
            "cache_enabled": True,
            "openai.json_schema": True,
            "openai.batch_size": 40,
        },
        "polish": {"batch_lines": 60, "timeout_s": 600},
        "scan": {
            "video_exts": ["mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "ts", "m2ts", "mpg", "mpeg"],
            "subtitle_patterns": [".zh.srt", ".srt"],
            "recurse": True,
        },
        "storage": {"retention_days": 7},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **value}
        else:
            cfg[key] = value
    return cfg


def _sleep_cancellable(seconds: float, cancel_check: Callable[[], bool] | None) -> None:
    deadline = time.time() + max(0.0, seconds)
    while time.time() < deadline:
        if cancel_check is not None and cancel_check():
            raise JobCancelledError("任务已取消")
        time.sleep(0.02)


def install_fake_provider(
    monkeypatch,
    *,
    delay: float = 0.0,
    delays: dict[str, float] | None = None,
    fail_names: set[str] | None = None,
    lang_tag: str | None = None,
    srt_text: str = SRT_OK,
    calls: list[Any] | None = None,
    handler: Callable[..., dict] | None = None,
):
    """把引擎用的 run_moss_task 换成假实现；返回假的 run_moss_task。"""
    calls = calls if calls is not None else []

    def fake_run(source, cfg, **kwargs):
        src = Path(source)
        calls.append(src)
        cancel_check = kwargs.get("cancel_check")
        wait = (delays or {}).get(src.name, delay)
        _sleep_cancellable(wait, cancel_check)
        if fail_names and src.name in fail_names:
            raise RuntimeError(f"假供应商失败：{src.name}")
        if handler is not None:
            return handler(source, cfg, **kwargs)
        mode = str((cfg.get("subtitle") or {}).get("output_mode") or "zh")
        on_phase = kwargs.get("on_phase")
        on_progress = kwargs.get("on_progress")
        if on_phase:
            on_phase("rendering")
        if on_progress:
            on_progress(0.99, "生成字幕中")
        out = src.with_name(f"{src.stem}.moss-{mode}.srt")
        out.write_text(srt_text, encoding="utf-8")
        lt = lang_tag or ("ja" if mode == "ja_only" else str((cfg.get("subtitle") or {}).get("lang_tag") or "zh"))
        return {"out_path": out, "lang_tag": lt, "mode": mode, "duration_s": 1.0, "archive_dir": None}

    monkeypatch.setattr(moss_pipeline, "run_moss_task", fake_run)
    return fake_run
