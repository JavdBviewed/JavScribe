"""供应商化后的配置项：默认值、白名单校验、配置视图。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.config.loader import DEFAULTS  # noqa: E402
from jav_scribe.core.progress_api import (  # noqa: E402
    CONFIG_SPEC,
    ConfigError,
    apply_config_updates,
    build_config_view,
    validate_config_updates,
)


def test_defaults_are_provider_only():
    assert DEFAULTS["providers"] == []
    assert DEFAULTS["roles"]["transcription"] == {"provider": "", "model": ""}
    assert DEFAULTS["roles"]["translation"] == {"provider": "", "model": ""}
    assert DEFAULTS["roles"]["proofread"] == {"provider": "", "model": ""}
    assert DEFAULTS["transcribe"]["chunk_target_s"] == 180
    assert DEFAULTS["transcribe"]["audio_format"] == "wav"
    assert DEFAULTS["transcribe"]["language"] == "ja"
    assert DEFAULTS["transcribe"]["concurrency"] == 1
    assert DEFAULTS["subtitle"]["output_mode"] == "zh"
    assert DEFAULTS["subtitle"]["conflict"] == "auto"
    assert DEFAULTS["translate"]["target_lang"] == "简体中文"
    assert DEFAULTS["polish"] == {"batch_lines": 60, "timeout_s": 600}
    # 旧的本地推理/旧功能配置不再存在
    for gone in ("infer", "moss", "emby", "jasna", "api"):
        assert gone not in DEFAULTS, gone
    for gone in ("backend", "openai.base_url", "openai.model", "openai.api_key"):
        assert gone not in DEFAULTS["translate"], gone
    for gone in ("enabled", "base_url", "api_key", "model"):
        assert gone not in DEFAULTS["polish"], gone


def test_config_spec_has_only_provider_era_items():
    for path in ("subtitle.output_mode", "subtitle.conflict", "subtitle.filter_vocalisations",
                 "transcribe.chunk_target_s", "transcribe.audio_format", "transcribe.language", "transcribe.prompt",
                 "translate.target_lang", "translate.style", "translate.glossary",
                 "translate.timeout_s", "translate.cache_enabled",
                 "translate.openai.json_schema", "translate.openai.batch_size",
                 "polish.batch_lines", "polish.timeout_s", "scan.recurse",
                 "storage.retention_days"):
        assert path in CONFIG_SPEC, path
    for gone in ("infer.device", "infer.model", "infer.engine", "infer.concurrency",
                 "moss.model_path", "translate.backend", "translate.openai.base_url",
                 "translate.openai.api_key", "translate.llamacpp.model_path",
                 "vad.threshold", "polish.enabled", "polish.base_url", "polish.api_key",
                 "emby.enabled", "jasna.enabled"):
        assert gone not in CONFIG_SPEC, gone


def test_validate_new_items():
    updates = validate_config_updates({
        "subtitle.output_mode": "bilingual",
        "subtitle.conflict": "rename",
        "transcribe.chunk_target_s": 240,
        "transcribe.audio_format": "flac",
        "transcribe.language": "ja",
        "translate.glossary": "元気-活力\nテスト-测试",
        "translate.openai.batch_size": 20,
        "polish.batch_lines": 80,
        "polish.timeout_s": 300,
    })
    cfg: dict = {"subtitle": {}, "transcribe": {}, "translate": {}, "polish": {}}
    apply_config_updates(cfg, updates)
    assert cfg["subtitle"]["output_mode"] == "bilingual"
    assert cfg["transcribe"]["chunk_target_s"] == 240
    assert cfg["transcribe"]["audio_format"] == "flac"
    assert cfg["translate"]["glossary"].startswith("元気")  # 多行文本保留
    assert cfg["polish"]["batch_lines"] == 80


@pytest.mark.parametrize("bad", [
    {"subtitle.output_mode": "ja"},
    {"subtitle.conflict": "merge"},
    {"transcribe.chunk_target_s": 10},
    {"transcribe.chunk_target_s": 1000},
    {"transcribe.audio_format": "ogg"},
    {"transcribe.audio_format": "WAV"},
    {"translate.openai.batch_size": 0},
    {"polish.batch_lines": 1001},
    {"polish.timeout_s": 2},
    {"infer.engine": "moss"},
    {"translate.backend": "openai"},
    {"emby.enabled": True},
    {"unknown.key": 1},
])
def test_validate_rejects_bad_values(bad):
    with pytest.raises(ConfigError):
        validate_config_updates(bad)


def test_config_view_values_and_hints():
    cfg = {"subtitle": {"output_mode": "ja_only"},
           "translate": {"target_lang": "简体中文", "openai.batch_size": 30}}
    view = {item["path"]: item for item in build_config_view(cfg)}
    assert view["subtitle.output_mode"]["value"] == "ja_only"
    assert view["subtitle.conflict"]["options"] == ["auto", "skip", "overwrite", "rename"]
    assert view["transcribe.audio_format"]["options"] == ["wav", "flac", "mp3", "opus"]
    assert "hint" in view["transcribe.audio_format"]
    assert view["translate.target_lang"]["value"] == "简体中文"
    assert view["translate.openai.batch_size"]["value"] == 30
    assert "hint" in view["transcribe.prompt"]
    for gone in ("infer.device", "moss.model_path", "translate.openai.api_key", "polish.api_key"):
        assert gone not in view, gone
