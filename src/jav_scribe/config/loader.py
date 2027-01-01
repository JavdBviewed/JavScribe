"""Config loading: defaults < config file < CLI overrides, with named profiles.

Config file lookup order:
  1. --config PATH
  2. $JAVSCRIBE_CONFIG
  3. ~/.jav_scribe/config.json

Profiles: the file may contain {"profiles": {"local": {...}, "server": {...}}}.
The active profile is chosen by --profile / $JAVSCRIBE_PROFILE (default: "default",
or the file's "profile" key). A profile without its own key inherits "default".
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from ..constants import (
    CONFIG_DIR_NAME,
    CONFIG_FILE,
    DEFAULT_LANG_TAG,
    DEFAULT_PROGRESS_HOST,
    DEFAULT_PROGRESS_PORT,
)

DEFAULTS: dict[str, Any] = {
    # 模型供应商（OpenAI 兼容接口）。单体化后应用不再内置模型推理，
    # 所有用途都通过这里配置的供应商调用。
    "providers": [],
    "roles": {
        "transcription": {"provider": "", "model": ""},
        "translation": {"provider": "", "model": ""},
        "proofread": {"provider": "", "model": ""},
    },
    # 转写供应商调用参数（长音频按停顿分块后逐块上传）
    "transcribe": {
        "chunk_target_s": 180,
        "language": "ja",
        "prompt": "",
    },
    "infer": {
        # 识别引擎：chickenrice = 现有一步链路（默认）；moss = MOSS 识别 + 独立翻译
        "engine": "chickenrice",
        # Command that produces subtitles (ChickenRice infer.exe on Windows,
        # `python -m ...` / uv run on Linux). May include args; file paths are
        # appended by the engine.
        "command": "",
        "cwd": None,
        "model": "models",
        # 转译并发（同时运行的模型实例数）：1=串行（最省显存，默认）；
        # 按服务端显卡显存可经 /config 热调至 4
        "concurrency": 1,
        "device": "auto",
        "preset": "gpu",
        "log_level": "DEBUG",
        "batch": False,
        "max_batch_size": 8,
        "extra_args": [],
    },
    "subtitle": {
        "formats": ["srt"],
        "lang_tag": DEFAULT_LANG_TAG,
        # rename: <source-stem>.<lang>.<ext> next to the source (or output_dir)
        # keep: leave whatever the engine wrote as-is
        "naming": "rename",
        "output_dir": None,
        "skip_if_exists": True,
        "overwrite": False,
        "tag_formats": ["srt", "vtt"],
        # 内嵌字幕跳过策略：off=不跳 / target=仅目标语言内嵌轨命中才跳（默认）
        # / any=任意内嵌字幕轨都跳；embedded_langs 为 target 模式的目标语言
        "skip_embedded": "target",
        "embedded_langs": [DEFAULT_LANG_TAG],
        # 生成 srt 尾部写入 JavScribe 指纹 cue（0 时长 + HTML 注释）
        "marker": True,
        # MOSS 引擎的字幕输出：zh=仅译文 / ja_only=仅日文 / bilingual=日文+译文
        "output_mode": "zh",
        # 目标已存在：auto=沿用 skip_if_exists/overwrite（旧行为）/ skip / overwrite / rename（另存）
        "conflict": "auto",
        # 排版前过滤连续纯喘息/语气词（只影响字幕内容，不改时间轴）
        "filter_vocalisations": False,
    },
    # MOSS 识别（weights 与 llama.cpp 运行库由服务端管理员自行放置）
    "moss": {
        "runtime_dir": "",
        "model_path": "",
        "mmproj_path": "",
        "prompt": "",
        "hotwords": "",
        "chunk_target_s": 180,
        "n_ctx": 8192,
        "gpu_device": 0,
        "max_new_tokens": 0,
        "filter_vocalisations": False,
    },
    # MOSS 链路的独立翻译阶段（本地 Hy-MT3 或 OpenAI 兼容 API）
    "translate": {
        "backend": "llamacpp",
        "target_lang": "简体中文",
        "style": "",
        "glossary": "",
        "term_male": "",
        "term_female": "",
        "timeout_s": 300,
        "cache_enabled": True,
        "openai.base_url": "",
        "openai.model": "",
        "openai.api_key": "",
        "openai.json_schema": True,
        "openai.batch_size": 40,
        "llamacpp.server_path": "",
        "llamacpp.model_path": "",
        "llamacpp.ctx_size": 4096,
        "llamacpp.parallel": 1,
        "llamacpp.batch_size": 12,
    },
    "polish": {
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
        "batch_lines": 60,
        "timeout_s": 600,
    },
    "emby": {
        "enabled": False,
        "url": "",
        "api_key": "",
    },
    "watch": {
        "dirs": [],
        "interval_s": 10,
        "process_existing": True,
    },
    # 文件夹扫描（GET /scan）规则，可经 /config 热调（见 core/scan.py）。
    "scan": {
        "video_exts": ["mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "ts", "m2ts", "mpg", "mpeg"],
        # 同目录存在 <主名>+<后缀> 的文件即视为「已有字幕」（扫描 UI 提示用；
        # 引擎是否真正跳过仍由 subtitle.skip_if_exists 权威决定）。
        "subtitle_patterns": [".zh.srt", ".srt"],
        "recurse": True,
    },
    "jasna": {
        "enabled": False,
        "command": "",
        "preset": "Default",
        "extra_args": [],
    },
    "progress": {
        "host": DEFAULT_PROGRESS_HOST,
        "port": DEFAULT_PROGRESS_PORT,
    },
    # inbox 缓存（音轨/字幕）保留天数：交付后超过该天数自动清理，/config 热调。
    "storage": {
        "retention_days": 7,
    },
    # 进度/配置管理 API 的鉴权 key。推荐 env JAVSCRIBE_API_KEY（见下方 fallback），
    # 也支持直接写在配置文件（profiles.<active>.api.key）。
    "api": {"key": ""},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def config_file_path(explicit: str | None) -> Path | None:
    """Resolve the config file path actually in use (None when no file)."""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("JAVSCRIBE_CONFIG")
    if env:
        candidates.append(Path(env).expanduser())
    candidates.append(Path.home() / CONFIG_DIR_NAME / CONFIG_FILE)
    for c in candidates:
        if c.is_file():
            return c
    return None


def ensure_config_file(explicit: str | None, profile: str | None) -> Path:
    """返回实际可写的配置文件路径；文件不存在时创建一个最小配置骨架。"""
    p = config_file_path(explicit)
    if p is not None:
        return p
    path = Path(explicit).expanduser() if explicit else Path.home() / CONFIG_DIR_NAME / CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        name = profile or "default"
        path.write_text(
            json.dumps({"profile": name, "profiles": {name: {}}}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return path


def load_config(
    path: str | None = None,
    profile: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Return (merged_profile_config, profile_name)."""
    file_data: dict[str, Any] = {}
    p = config_file_path(path)
    if p:
        try:
            file_data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            raise SystemExit(f"配置文件解析失败 {p}: {e}") from e

    profiles = file_data.get("profiles") or {}
    profile_name = (
        profile
        or os.environ.get("JAVSCRIBE_PROFILE")
        or file_data.get("profile")
        or ("default" if profiles else None)
    )

    if profile_name and profile_name in profiles:
        base_profile = dict(profiles.get("default") or {})
        merged_profile = _deep_merge(base_profile, profiles[profile_name])
    else:
        merged_profile = {}
        if profile_name and profile_name != "default" and profile_name not in profiles:
            print(f"[config] 警告：profile '{profile_name}' 不存在，按 default 处理")
        profile_name = profile_name or "default"

    cfg = _deep_merge(DEFAULTS, {k: v for k, v in file_data.items() if k not in ("profiles", "profile")})
    cfg = _deep_merge(cfg, merged_profile)

    for k, v in (overrides or {}).items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = _deep_merge(cfg[k], v)
        else:
            cfg[k] = v

    # Env fallbacks for secrets
    if not cfg.get("polish", {}).get("api_key") and os.environ.get("JAVSCRIBE_LLM_API_KEY"):
        cfg["polish"]["api_key"] = os.environ["JAVSCRIBE_LLM_API_KEY"]
    if not cfg.get("emby", {}).get("api_key") and os.environ.get("JAVSCRIBE_EMBY_API_KEY"):
        cfg["emby"]["api_key"] = os.environ["JAVSCRIBE_EMBY_API_KEY"]
    if not cfg.get("api", {}).get("key") and os.environ.get("JAVSCRIBE_API_KEY"):
        cfg["api"]["key"] = os.environ["JAVSCRIBE_API_KEY"]

    return cfg, profile_name
