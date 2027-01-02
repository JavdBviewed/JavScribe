# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""SRT parser/serializer and bilingual JSON sidecar builder."""

from __future__ import annotations

import re
from typing import Any

from pathlib import Path
from .ja_style import format_ja_cue
from .zh_style import format_target_cue


class AppError(RuntimeError):
    """字幕文件无法解析或内容不合法。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

_SRT_TS_RE = re.compile(
    r"^\s*(\d{1,3}):(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*-->\s*"
    r"(\d{1,3}):(\d{1,2}):(\d{1,2})[,.](\d{1,3})(?:\s+.*)?$"
)
_SUSPECT_TS_HINT_RE = re.compile(r"\d{1,3}:\d{2}:\d{2}|->")
_INLINE_TAG_RE = re.compile(r"\{\\[^}]*\}|</?(?:i|b|u|s|font|c|ruby|rt|rp)\b[^>]*>", re.IGNORECASE)


def parse_srt_timestamp(hours: str, mins: str, secs: str, millis: str) -> float:
    ms_padded = (millis + "000")[:3]
    return int(hours) * 3600.0 + int(mins) * 60.0 + int(secs) + int(ms_padded) / 1000.0


def parse_srt_text(content: str) -> list[dict[str, Any]]:
    """Parse standard SRT text into translator-ready cue dicts (`id`, `start`, `end`, `speaker`, `text`, continuation flags)."""
    cleaned = str(content or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks = re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", cleaned.strip()) if cleaned.strip() else []
    parsed: list[dict[str, Any]] = []

    for block_idx, block in enumerate(raw_blocks, start=1):
        lines = [ln.rstrip() for ln in block.split("\n")]
        ts_idx = -1
        ts_match: re.Match[str] | None = None
        for i, ln in enumerate(lines[:3]):
            m = _SRT_TS_RE.match(ln)
            if m is not None:
                ts_idx = i
                ts_match = m
                break
        if ts_match is None or ts_idx < 0:
            non_empty = [ln.strip() for ln in lines if ln.strip()]
            if non_empty and (
                non_empty[0].isdigit() or any(_SUSPECT_TS_HINT_RE.search(ln) for ln in non_empty[:3])
            ):
                raise AppError(
                    "INVALID_SRT",
                    f"第 {block_idx} 个字幕块时间轴格式损坏（请检查是否缺少 `-->` 或毫秒格式有误）：{non_empty[0][:60]}",
                )
            continue

        start_s = parse_srt_timestamp(*ts_match.groups()[0:4])
        end_s = parse_srt_timestamp(*ts_match.groups()[4:8])
        if end_s + 0.001 < start_s:
            raise AppError(
                "INVALID_SRT",
                f"字幕时间轴异常（结束时间早于开始时间）：{lines[ts_idx].strip()}",
            )
        if end_s < start_s + 0.05:
            end_s = start_s + 0.05

        body_lines: list[str] = []
        for raw_ln in lines[ts_idx + 1 :]:
            if _SRT_TS_RE.match(raw_ln) is not None:
                raise AppError(
                    "INVALID_SRT",
                    f"检测到缺少空行分隔或格式损坏的字幕块：{raw_ln.strip()}",
                )
            stripped = _INLINE_TAG_RE.sub("", raw_ln).strip()
            if stripped:
                body_lines.append(stripped)
        text = "\n".join(body_lines).strip()
        if not text:
            continue

        parsed.append(
            {
                "start": round(start_s, 4),
                "end": round(end_s, 4),
                "speaker": "",
                "text": text,
                "continues_from_previous": False,
                "continues_into_next": False,
            }
        )

    if not parsed:
        raise AppError(
            "INVALID_SRT",
            "未能从字幕文件中解析出有效时间轴与文本，请确认文件为标准 SRT 格式。",
        )

    parsed.sort(key=lambda item: (item["start"], item["end"]))
    for idx, cue in enumerate(parsed):
        cue["id"] = idx
    return parsed


def load_srt_file(path: Path) -> list[dict[str, Any]]:
    """Read and parse a local `.srt` file (BOM-aware UTF-8/UTF-16 with CP932 fallback)."""
    raw_bytes = Path(path).read_bytes()
    if not raw_bytes.strip():
        raise AppError("INVALID_SRT", f"字幕文件为空：{Path(path).name}")

    encodings: list[str]
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    elif raw_bytes.startswith(b"\xef\xbb\xbf"):
        encodings = ["utf-8-sig"]
    elif b"\x00" in raw_bytes and len(raw_bytes) % 2 == 0:
        even_zeros = raw_bytes[0::2].count(0)
        odd_zeros = raw_bytes[1::2].count(0)
        utf16_order = ["utf-16-be", "utf-16-le"] if even_zeros > odd_zeros else ["utf-16-le", "utf-16-be"]
        encodings = [*utf16_order, "utf-8", "cp932"]
    else:
        encodings = ["utf-8", "cp932"]

    text: str | None = None
    for enc in encodings:
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise AppError(
            "INVALID_SRT",
            f"无法解码字幕文件 {Path(path).name}，请将其另存为 UTF-8 编码后重试。",
        )
    return parse_srt_text(text)


def format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(float(seconds) * 1000.0)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def build_srt_and_bilingual_records(
    cues: list[dict[str, Any]],
    translations: list[str] | None,
    *,
    mode: str = "zh",
    target_lang: str = "简体中文",
    show_speaker: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Render SRT text and structured cue records for `zh` / `bilingual` / `ja_only`."""
    blocks: list[str] = []
    records: list[dict[str, Any]] = []
    srt_idx = 0

    for idx, cue in enumerate(cues):
        ja_raw = str(cue.get("text") or "").strip()
        tr_raw = (
            str(translations[idx] or "").strip()
            if translations is not None and idx < len(translations)
            else ""
        )
        ja_styled = format_ja_cue(ja_raw)
        tr_styled = format_target_cue(tr_raw, target_lang=target_lang) if mode != "ja_only" else ""

        if mode == "ja_only":
            display_text = ja_styled
        elif mode == "bilingual":
            if ja_styled and tr_styled:
                display_text = f"{ja_styled}\n{tr_styled}"
            else:
                display_text = tr_styled or ja_styled
        else:
            display_text = tr_styled

        speaker = str(cue.get("speaker") or "").strip()
        if show_speaker and speaker and display_text:
            display_text = f"[{speaker}] {display_text}"

        records.append(
            {
                "id": idx,
                "start": cue["start"],
                "end": cue["end"],
                "speaker": cue.get("speaker", ""),
                "ja": ja_raw,
                "translation": tr_raw,
                "exported": bool(display_text.strip()),
            }
        )
        if not display_text.strip():
            continue

        srt_idx += 1
        ts_start = format_srt_timestamp(float(cue["start"]))
        ts_end = format_srt_timestamp(max(float(cue["start"]) + 0.05, float(cue["end"])))
        blocks.append(f"{srt_idx}\n{ts_start} --> {ts_end}\n{display_text}")

    srt_content = ("\n\n".join(blocks) + "\n") if blocks else ""
    return (srt_content, records)


def _write_text_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    """先写同目录临时文件再替换，避免中途失败留下半截字幕。"""
    import os
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_srt_file(path: Path, srt_content: str) -> None:
    _write_text_atomic(path, srt_content, encoding="utf-8")


def write_bilingual_sidecar(
    path: Path,
    records: list[dict[str, Any]],
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    import json
    import os

    payload = {
        "schema": "bilingual_subtitles_v2",
        "metadata": metadata or {},
        "cues": records,
    }
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
