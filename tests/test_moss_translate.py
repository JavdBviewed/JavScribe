"""翻译阶段（供应商版）：术语表、批量规划、回复解析、校验与局部复译（不调用真实模型）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss import translate as tr  # noqa: E402
from jav_scribe.core.moss.translate import (  # noqa: E402
    GlossaryEntry,
    TranslateError,
    TranslateSettings,
    build_api_messages,
    check_cue_issues,
    normalize_translated_line,
    parse_api_reply,
    parse_glossary,
    plan_translation_batches,
    resolve_glossary,
    translate_cues,
)


def _cues() -> list[dict]:
    return [
        {"id": 0, "start": 0.0, "end": 1.0, "text": "こんにちは。", "speaker": "S01"},
        {"id": 1, "start": 1.2, "end": 2.0, "text": "元気ですか？", "speaker": "S01"},
        {"id": 2, "start": 20.0, "end": 21.0, "text": "はい。", "speaker": "S02"},
    ]


def _settings(**kw) -> TranslateSettings:
    base = dict(target_lang="简体中文", base_url="http://x/v1", model="m", api_batch_size=10)
    base.update(kw)
    return TranslateSettings(**base)


def test_glossary_parse_and_auto_terms():
    entries = parse_glossary("元気-活力\nテスト/試し＝测试\n# 注释\n坏行")
    assert [(e.source, e.target) for e in entries] == [("元気", "活力"), ("テスト", "测试"), ("試し", "测试")]
    settings = TranslateSettings(target_lang="简体中文", glossary="", term_male="肉棒")
    resolved = resolve_glossary(settings)
    sources = {e.source for e in resolved}
    assert "ちんぽ" in sources and all(e.target == "肉棒" for e in resolved)
    # 显式条目优先：同一个原文不重复追加自动词
    explicit = resolve_glossary(TranslateSettings(target_lang="简体中文", glossary="ちんぽ-自定义", term_male="肉棒"))
    assert [e for e in explicit if e.source == "ちんぽ"][0].target == "自定义"
    assert not any(e.source == "ちんぽ" and e.is_auto for e in explicit)


def test_normalize():
    assert normalize_translated_line('  “谢谢”  ') == "谢谢"
    assert normalize_translated_line("  「谢谢」  ") == "「谢谢」"
    assert normalize_translated_line("— 甲\n— 乙") == "— 甲\n— 乙"
    assert normalize_translated_line("   ") is None


def test_plan_batches_respects_size_and_gap():
    cues = _cues()
    batches = plan_translation_batches(cues, [0, 1, 2], max_items=2, max_chars=100, max_gap_s=5.0)
    assert batches == [[0, 1], [2]]
    batches = plan_translation_batches(cues, [0, 1, 2], max_items=12, max_chars=1000, max_gap_s=None)
    assert batches == [[0, 1, 2]]


def test_api_messages_and_reply_parsing():
    msgs = build_api_messages(_cues(), [0, 1], target_lang="简体中文",
                              glossary=[GlossaryEntry("元気", "活力")], style="轻松")
    assert msgs[0]["role"] == "system" and "轻松" in msgs[0]["content"]
    assert "活力" in msgs[0]["content"] and "requested_ids" in msgs[1]["content"]
    raw = '```json\n{"translations":[{"id":0,"text":"你好"}]}\n```'
    assert parse_api_reply(raw, [0]) == {0: "你好"}
    with pytest.raises(TranslateError):
        parse_api_reply('{"translations":[{"id":9,"text":"x"}]}', [0])
    # 漏掉条目不算格式错误，由调用方按条复译
    assert parse_api_reply('{"translations":[]}', [0]) == {}
    with pytest.raises(TranslateError):
        parse_api_reply("not json", [0])


def test_issue_checks():
    g = resolve_glossary(TranslateSettings(target_lang="简体中文", glossary="元気-活力"))
    assert check_cue_issues("元気ですか", "活力怎么样", "简体中文", g) == []
    assert "echo" in check_cue_issues("元気ですか", "元気ですか", "简体中文", g)
    assert "kana" in check_cue_issues("元気ですか", "元気ですか？", "简体中文", g)
    assert "glossary" in check_cue_issues("元気ですか", "你好吗", "简体中文", g)
    assert "empty" in check_cue_issues("元気ですか", "", "简体中文", g)


def test_translate_cues_api_with_repair(monkeypatch):
    settings = _settings()
    calls: list[tuple[list[int], list[dict]]] = []

    def fake_chat(messages, *, ids, settings, cancel_check=None):
        calls.append((list(ids), messages))
        if len(ids) > 1:
            # 第 0 条故意留空 → 触发单条复译
            return json.dumps({"translations": [{"id": i, "text": "" if i == 0 else f"译{i}"} for i in ids]},
                              ensure_ascii=False)
        return json.dumps({"translations": [{"id": ids[0], "text": "重译成功"}]}, ensure_ascii=False)

    monkeypatch.setattr(tr, "_openai_chat", fake_chat)
    out = translate_cues(_cues(), settings, cache=None)
    assert out == ["重译成功", "译1", "译2"]
    assert len(calls) == 2 and calls[1][0] == [0]


def test_translate_cues_requires_provider_binding():
    settings = TranslateSettings(target_lang="简体中文", base_url="", model="")
    with pytest.raises(TranslateError) as ei:
        translate_cues(_cues(), settings, cache=None)
    assert "设置 → 模型" in str(ei.value)


def test_from_cfg_requires_translation_role():
    cfg = {
        "providers": [],
        "roles": {},
        "translate": {"target_lang": "简体中文", "openai.base_url": "http://old/v1", "openai.model": "old"},
    }
    with pytest.raises(TranslateError) as ei:
        TranslateSettings.from_cfg(cfg)
    assert "未在「设置 → 模型」里配置翻译供应商" in str(ei.value)
