"""单任务流程：原文轨（供应商识别或已有 SRT）→ 整理 → 翻译 → 渲染 → 归档。

对外的任务入口是 :func:`run_moss_task`，由 Engine 调用；归档读取/导出与
「仅重译」入口（:func:`retranslate_archive_task`）供 Engine 与进度接口复用，
不重跑识别。任务状态、进度、取消与收尾仍由 Engine 负责。这里不写最终交付
文件名，只产出引擎输出文件，交给 `finalize` 统一改成 <片名>.<语言>.srt。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .asr import transcribe_file
from .cache import MossCache
from .errors import JobCancelledError
from .planner import plan_source_cues
from .srt import build_srt_and_bilingual_records, load_srt_file, write_srt_file
from .translate import TranslateSettings, configured_target_lang, translate_cues

MODES = ("zh", "bilingual", "ja_only")


def configured_mode(cfg: dict[str, Any]) -> str:
    raw = str((cfg.get("subtitle") or {}).get("output_mode") or "zh").strip().lower()
    return raw if raw in MODES else "zh"


def configured_lang_tag(cfg: dict[str, Any]) -> str:
    """MOSS 输出的语言标签：仅日文固定 ja，其余沿用 subtitle.lang_tag。"""
    mode = configured_mode(cfg)
    if mode == "ja_only":
        return "ja"
    lang = str((cfg.get("subtitle") or {}).get("lang_tag") or "zh").strip()
    return lang or "zh"


def _check_cancel(cancel_check: Optional[Callable[[], bool]]) -> None:
    if cancel_check is not None and cancel_check():
        raise JobCancelledError("任务已取消")


def _load_cues(source: Path) -> list[dict[str, Any]]:
    cues = load_srt_file(source)
    for idx, cue in enumerate(cues):
        cue["id"] = idx
        cue.setdefault("speaker", "")
        cue.setdefault("continues_from_previous", False)
        cue.setdefault("continues_into_next", False)
    return cues


def archive_dir_for(data_dir: Optional[Path], job_id: str, task_index: int) -> Optional[Path]:
    """任务归档目录：``<data_dir>/outputs/<job_id>/<task_index 三位>``。"""
    if data_dir is None or not job_id:
        return None
    return Path(data_dir) / "outputs" / str(job_id) / f"{int(task_index):03d}"


def archive_modes(archive_dir: Path) -> list[str]:
    """归档里实际存在的 SRT 模式（按固定顺序 zh / bilingual / ja_only）。"""
    out = Path(archive_dir)
    if not out.is_dir():
        return []
    return [m for m in MODES if (out / f"subtitles.{m}.srt").is_file()]


def read_archive_meta(archive_dir: Path) -> dict[str, Any]:
    """读取归档 meta.json；缺失或损坏返回空对象（不抛）。"""
    try:
        raw = json.loads((Path(archive_dir) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_archive_cues(archive_dir: Path) -> list[dict[str, Any]]:
    """读取归档原文 cues（source_cues_v1）；缺失/格式不符时抛 RuntimeError。"""
    path = Path(archive_dir) / "source.cues.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"归档原文读取失败：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != "source_cues_v1":
        raise RuntimeError("归档原文格式不支持")
    cues = payload.get("cues")
    if not isinstance(cues, list):
        raise RuntimeError("归档原文格式不支持")
    return [c for c in cues if isinstance(c, dict)]


def read_archive_srt(archive_dir: Path, mode: str) -> Optional[bytes]:
    """读取归档里指定模式的 SRT 字节；模式不存在或无文件返回 None。"""
    if mode not in MODES:
        return None
    path = Path(archive_dir) / f"subtitles.{mode}.srt"
    if not path.is_file():
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def _write_archive_files(
    out: Path,
    *,
    source_name: str,
    mode: str,
    target_lang: str,
    cues: list[dict[str, Any]],
    translations: Optional[list[str]],
    srt_by_mode: dict[str, str],
    records: Optional[list[dict[str, Any]]],
    created: Optional[float] = None,
    updated: Optional[float] = None,
) -> None:
    """把原文、译文与三种模式的 SRT 写入归档目录（新建/重译共用）。"""
    out.mkdir(parents=True, exist_ok=True)
    (out / "source.cues.json").write_text(
        json.dumps({"schema": "source_cues_v1", "cues": cues}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if translations is not None:
        (out / "translations.json").write_text(
            json.dumps({"schema": "translations_v1", "translations": translations}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if records is not None:
        (out / "records.json").write_text(
            json.dumps({"schema": "bilingual_subtitles_v2", "cues": records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    for m, content in srt_by_mode.items():
        if content:
            write_srt_file(out / f"subtitles.{m}.srt", content)
    meta: dict[str, Any] = {
        "source": source_name,
        "mode": mode,
        "target_lang": target_lang,
        "created": created if created is not None else time.time(),
        "modes": sorted(srt_by_mode),
    }
    if updated is not None:
        meta["updated"] = updated
    (out / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _write_archive(
    data_dir: Optional[Path],
    job_id: str,
    task_index: int,
    *,
    source: Path,
    mode: str,
    target_lang: str,
    cues: list[dict[str, Any]],
    translations: Optional[list[str]],
    srt_by_mode: dict[str, str],
    records: Optional[list[dict[str, Any]]],
) -> Optional[Path]:
    """保存原文、译文与三种模式的 SRT，便于换模式导出/以后重译（不重跑识别）。"""
    out = archive_dir_for(data_dir, job_id, task_index)
    if out is None:
        return None
    _write_archive_files(
        out,
        source_name=source.name,
        mode=mode,
        target_lang=target_lang,
        cues=cues,
        translations=translations,
        srt_by_mode=srt_by_mode,
        records=records,
    )
    return out


def retranslate_archive_task(
    archive_dir: Path,
    cfg: dict[str, Any],
    *,
    cache: Any = None,
    log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_phase: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """按当前设置仅重译归档任务：复用归档原文，重新翻译并重写归档与结果 SRT。

    返回 ``{mode, lang_tag, target_lang, srt, modes, cue_count}``；不重跑识别。
    """
    logf = log or (lambda _s: None)
    phase = on_phase or (lambda _p: None)
    progress = on_progress or (lambda _f, _d: None)
    out = Path(archive_dir)
    meta = read_archive_meta(out)
    cues = load_archive_cues(out)
    if not cues:
        raise RuntimeError("归档中没有原文，无法重译")
    mode = configured_mode(cfg)
    target_lang = configured_target_lang(cfg)
    sub_cfg = cfg.get("subtitle") or {}
    show_speaker = bool(sub_cfg.get("show_speaker", False))
    _check_cancel(cancel_check)
    phase("translating")
    settings = TranslateSettings.from_cfg(cfg)
    translations = translate_cues(
        cues, settings, cache=cache, log=logf, cancel_check=cancel_check,
        on_progress=lambda frac, detail: progress(0.05 + frac * 0.85, detail),
    )
    if len(translations) != len(cues):
        raise RuntimeError("译文条数与原文不一致，已中止写文件")
    phase("rendering")
    _check_cancel(cancel_check)
    srt_by_mode: dict[str, str] = {}
    records: Optional[list[dict[str, Any]]] = None
    for m in ("zh", "bilingual"):
        text_m, records_m = build_srt_and_bilingual_records(
            cues, translations, mode=m, target_lang=target_lang, show_speaker=show_speaker,
        )
        if text_m:
            srt_by_mode[m] = text_m
        if m == mode:
            records = records_m
    ja_text, ja_records = build_srt_and_bilingual_records(
        cues, None, mode="ja_only", target_lang=target_lang, show_speaker=show_speaker,
    )
    if ja_text:
        srt_by_mode["ja_only"] = ja_text
    if mode == "ja_only":
        records = ja_records
    srt_text = srt_by_mode.get(mode) or ""
    if not srt_text.strip():
        raise RuntimeError("没有可输出的字幕内容")
    _write_archive_files(
        out,
        source_name=str(meta.get("source") or ""),
        mode=mode,
        target_lang=target_lang,
        cues=cues,
        translations=translations,
        srt_by_mode=srt_by_mode,
        records=records,
        created=meta.get("created") if isinstance(meta.get("created"), (int, float)) else None,
        updated=time.time(),
    )
    logf(f"[moss] 归档重译完成：{len(cues)} 条原文，模式 {mode}")
    return {
        "mode": mode,
        "lang_tag": configured_lang_tag(cfg),
        "target_lang": target_lang,
        "srt": srt_text,
        "modes": sorted(srt_by_mode),
        "cue_count": len(cues),
    }


def run_moss_task(
    source: Path,
    cfg: dict[str, Any],
    *,
    data_dir: Optional[Path] = None,
    job_id: str = "",
    task_index: int = 0,
    cache: Optional[MossCache] = None,
    log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_phase: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """跑完一个任务；返回 {out_path, lang_tag, mode, duration_s, archive_dir}。"""
    logf = log or (lambda _s: None)
    phase = on_phase or (lambda _p: None)
    progress = on_progress or (lambda _f, _d: None)
    mode = configured_mode(cfg)
    target_lang = configured_target_lang(cfg)
    sub_cfg = cfg.get("subtitle") or {}
    _check_cancel(cancel_check)

    if source.suffix.lower() == ".srt":
        phase("translating")
        progress(0.35, "读取日文字幕（跳过转写）")
        cues = _load_cues(source)
        duration_s = max((float(c.get("end", 0.0)) for c in cues), default=0.0)
        logf(f"[moss] 导入已有字幕 {source.name}（{len(cues)} 条），跳过识别")
    else:
        phase("transcribing")
        try:
            result = transcribe_file(
                source, cfg, cache=cache, log=logf, cancel_check=cancel_check,
                on_progress=lambda frac, detail: progress(frac * 0.65, detail),
            )
        except RuntimeError as exc:
            if "取消" in str(exc):
                raise
            raise RuntimeError(f"日语转写失败：{exc}") from exc
        duration_s = float(result.get("duration_s") or 0.0)
        segments = result.get("segments") or []
        filter_v = sub_cfg.get("filter_vocalisations", False)
        cues = plan_source_cues(
            segments,
            max_source_chars=32,
            filter_vocalisations=bool(filter_v),
        )
        if not cues:
            raise RuntimeError("未识别到可用的字幕内容（可能是纯音乐/静音）")
        logf(f"[moss] 识别完成：{len(cues)} 条字幕")

    _check_cancel(cancel_check)
    translations: Optional[list[str]] = None
    if mode in ("zh", "bilingual"):
        phase("translating")
        settings = TranslateSettings.from_cfg(cfg)
        try:
            translations = translate_cues(
                cues, settings, cache=cache, log=logf, cancel_check=cancel_check,
                on_progress=lambda frac, detail: progress(0.65 + frac * 0.30, detail),
            )
        except RuntimeError as exc:
            if "取消" in str(exc):
                raise
            raise RuntimeError(f"中文翻译失败：{exc}") from exc
        if len(translations) != len(cues):
            raise RuntimeError("译文条数与原文不一致，已中止写文件")

    phase("rendering")
    _check_cancel(cancel_check)
    show_speaker = bool(sub_cfg.get("show_speaker", False))
    srt_text, records = build_srt_and_bilingual_records(
        cues, translations, mode=mode, target_lang=target_lang, show_speaker=show_speaker,
    )
    if not srt_text.strip():
        raise RuntimeError("没有可输出的字幕内容")

    srt_by_mode: dict[str, str] = {}
    if translations is not None:
        for m in ("zh", "bilingual"):
            text_m, _ = build_srt_and_bilingual_records(
                cues, translations, mode=m, target_lang=target_lang, show_speaker=show_speaker,
            )
            if text_m:
                srt_by_mode[m] = text_m
    ja_text, _ = build_srt_and_bilingual_records(
        cues, None, mode="ja_only", target_lang=target_lang, show_speaker=show_speaker,
    )
    if ja_text:
        srt_by_mode["ja_only"] = ja_text

    archive_dir = _write_archive(
        data_dir, job_id, task_index, source=source, mode=mode, target_lang=target_lang,
        cues=cues, translations=translations, srt_by_mode=srt_by_mode, records=records,
    )

    # 引擎输出临时文件：finalize 会清洗时间轴并改成 <片名>.<语言>.srt
    out_path = source.with_name(f"{source.stem}.moss-{mode}.srt")
    write_srt_file(out_path, srt_text)
    progress(1.0, "字幕已生成")
    lang_tag = "ja" if mode == "ja_only" else (configured_lang_tag(cfg))
    return {
        "out_path": out_path,
        "lang_tag": lang_tag,
        "mode": mode,
        "duration_s": duration_s,
        "archive_dir": archive_dir,
        "archive_modes": sorted(srt_by_mode),
    }
