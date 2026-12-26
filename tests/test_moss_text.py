"""MOSS 文本层：转写解析、字幕整理、SRT 输入与三模式渲染。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss.moss_spec import build_moss_prompt, parse_moss_transcript  # noqa: E402
from jav_scribe.core.moss.planner import plan_source_cues  # noqa: E402
from jav_scribe.core.moss.srt import (  # noqa: E402
    AppError,
    build_srt_and_bilingual_records,
    load_srt_file,
    parse_srt_text,
)


def test_parse_moss_transcript_and_hotwords():
    raw = "[0.00][S01]こんにちは。元気ですか？[2.50][2.60][S02]はい、元気です。[4.00]"
    segs = parse_moss_transcript(raw, duration_s=10)
    assert len(segs) == 2
    assert segs[0]["speaker"] == "S01" and "こんにちは" in segs[0]["text"]
    assert segs[1]["speaker"] == "S02"
    prompt = build_moss_prompt("", "田中")
    assert "田中" in prompt and "[S01]" in prompt


def test_plan_source_cues_splits_sentences_without_overlap():
    cues = plan_source_cues([
        {"start": 0.0, "end": 2.0, "speaker": "S01", "text": "こんにちは。元気ですか？"},
        {"start": 2.2, "end": 4.0, "speaker": "S02", "text": "はい。"},
    ])
    assert [c["text"] for c in cues][0] == "こんにちは。"
    assert [c["text"] for c in cues][1].startswith("元気ですか")
    for a, b in zip(cues, cues[1:]):
        assert a["end"] <= b["start"] + 1e-6


def test_plan_merges_simultaneous_speakers():
    cues = plan_source_cues([
        {"start": 0.0, "end": 2.0, "speaker": "S01", "text": "いくよ。"},
        {"start": 0.05, "end": 2.0, "speaker": "S02", "text": "うん。"},
    ])
    assert len(cues) == 1 and cues[0]["text"].startswith("— ") and "\n— " in cues[0]["text"]


def test_srt_modes_and_bilingual_records():
    cues = [{"id": 0, "start": 0.0, "end": 1.234, "speaker": "S01", "text": "こんにちは。",
             "continues_from_previous": False, "continues_into_next": False}]
    zh, rec = build_srt_and_bilingual_records(cues, ["你好"], mode="zh", target_lang="简体中文")
    assert "你好" in zh and "こんにちは" not in zh and rec[0]["ja"].startswith("こんにちは")
    bi, _ = build_srt_and_bilingual_records(cues, ["你好"], mode="bilingual", target_lang="简体中文")
    assert "こんにちは" in bi and "你好" in bi
    ja, _ = build_srt_and_bilingual_records(cues, None, mode="ja_only", target_lang="简体中文")
    assert "こんにちは" in ja and "你好" not in ja


def test_srt_input_parse_and_invalid(tmp_path):
    p = tmp_path / "a.ja.srt"
    p.write_text("1\n00:00:00,000 --> 00:00:01,000\nこんにちは\n", encoding="utf-8")
    cues = load_srt_file(p)
    assert len(cues) == 1 and cues[0]["id"] == 0
    with pytest.raises(AppError):
        parse_srt_text("坏掉的内容")
