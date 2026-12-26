"""MOSS/翻译配置项：默认值、白名单校验、配置视图。"""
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


def test_defaults_contain_moss_sections():
    assert DEFAULTS["infer"]["engine"] == "chickenrice"
    assert DEFAULTS["subtitle"]["output_mode"] == "zh"
    assert DEFAULTS["subtitle"]["conflict"] == "auto"
    assert DEFAULTS["translate"]["backend"] == "llamacpp"
    assert DEFAULTS["moss"]["chunk_target_s"] == 180
    for path in ("infer.engine", "moss.model_path", "translate.glossary", "translate.backend",
                 "translate.llamacpp.model_path", "translate.openai.base_url",
                 "subtitle.output_mode", "subtitle.conflict"):
        assert path in CONFIG_SPEC


def test_validate_new_items():
    updates = validate_config_updates({
        "infer.engine": "moss",
        "subtitle.output_mode": "bilingual",
        "subtitle.conflict": "rename",
        "moss.chunk_target_s": 240,
        "moss.max_new_tokens": 0,
        "translate.backend": "openai",
        "translate.glossary": "元気-活力\nテスト-测试",
        "translate.openai.api_key": "secret",
    })
    cfg: dict = {"infer": {}, "subtitle": {}, "moss": {}, "translate": {}}
    apply_config_updates(cfg, updates)
    assert cfg["infer"]["engine"] == "moss"
    assert cfg["subtitle"]["output_mode"] == "bilingual"
    assert cfg["moss"]["chunk_target_s"] == 240
    assert cfg["translate"]["glossary"].startswith("元気")  # 多行文本保留
    assert cfg["translate"]["openai.api_key"] == "secret"


@pytest.mark.parametrize("bad", [
    {"infer.engine": "whisper"},
    {"subtitle.output_mode": "ja"},
    {"subtitle.conflict": "merge"},
    {"moss.chunk_target_s": 10},
    {"moss.chunk_target_s": 1000},
    {"translate.backend": "local"},
    {"translate.openai.batch_size": 0},
    {"translate.llamacpp.parallel": 99},
    {"unknown.key": 1},
])
def test_validate_rejects_bad_values(bad):
    with pytest.raises(ConfigError):
        validate_config_updates(bad)


def test_config_view_masks_key_and_exposes_engine():
    cfg = {
        "infer": {"engine": "moss"},
        "translate": {"openai.api_key": "abc", "backend": "openai"},
    }
    view = {item["path"]: item for item in build_config_view(cfg)}
    assert view["infer.engine"]["value"] == "moss"
    assert view["translate.openai.api_key"]["value"] == "***"
    assert view["translate.backend"]["options"] == ["llamacpp", "openai"]
    assert "hint" in view["infer.engine"]
