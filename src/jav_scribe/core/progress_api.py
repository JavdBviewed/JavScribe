"""Progress / remote-job HTTP API (stdlib only).

Endpoints (all JSON unless noted):
  GET  /health                 -> {ok, version, profile, device, jobs}
  GET  /metrics                -> Prometheus text (0.0.4)
  GET  /metrics/json           -> JSON 监控快照（GPU/调度/1h 历史，前端趋势图；0.2.4+）
  GET  /ready                -> 组件就绪自检（模型/VAD/ffmpeg/GPU/磁盘…；0.2.6+，
                                客户端「服务设置」弹窗展示；与 /health 同敏感级）
  GET  /jobs                   -> list of job summaries
       [&batch_id=X&detail=1]  -> batch 过滤可叠加；detail=1 每项含 per-file
                                   files 明细（0.2.10+，桌面端刷新单飞）；
                                   不带参数行为逐字节不变
  GET  /jobs/<id>              -> job detail (per-file status/progress/position)
  GET  /jobs/<id>/result       -> raw bytes of the primary finished SRT
  POST /jobs/<id>/retry       -> re-queue SKIPPED files (force regenerate)
  POST /jobs/<id>/cancel      -> cancel queued (instant) / running (cooperative) job
  PUT  /upload?source=<name>   -> body = audio bytes; stored content-addressed
                                   as inbox/<sha1>.<ext> (same-content dedup,
                                   streaming, in-memory-light), creates a remote
                                   job (X-Source-Name header or ?source=, ?ext=,
                                   optional ?sha1= declared hash, 400 on mismatch)
  GET  /cache/check?sha1=<h>   -> {ok, cached, size?} pre-check: does the server
       [&size=<n>&ext=<e>]      already have this exact content (for the
                                   client's ask-first-upload-later flow)
  POST /upload/submit?sha1=<h> -> bodyless submit of an already-cached file:
       [&ext=<e>]               creates a job from inbox/<sha1>.<ext>;
                                   409 {ok:false, error:"not-cached"} if absent
  GET  /jobs/<id>/result.srt   -> alias of /result
  GET  /config                 -> manageable settings (X-Api-Key required)
  PUT  /config                 -> {"values": {path: value}} whitelist-validated
                                   (X-Api-Key required); persists to the config
                                   file (active profile section) + hot-applies
                                   to in-memory cfg for subsequent jobs.
  GET  /scan?path=<dir>        -> video files under a local directory with
                                   subtitle detection (X-Api-Key required)
  POST /scan/submit            -> {"files": [abs paths]} queue local videos
                                   (X-Api-Key required)

Used for: watching progress from a browser/`curl` on the server box, and the
remote flow (the client extracts audio with ffmpeg and PUTs it here; only
audio crosses the network, ~30-80MB per 2.5h movie).

Config API auth: `X-Api-Key` header must equal `api.key` (env
`JAVSCRIBE_API_KEY` preferred, config file as fallback; see config/loader.py).
When the service has no key set, /config returns 403. Other endpoints stay
unauthenticated (LAN policy).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..constants import APP_NAME, APP_VERSION, VIDEO_EXTS
from . import retention as retentionlib
from . import scan as scanlib
from . import metrics as metricslib
from . import readiness as readinesslib
from . import subprobe
from . import providers as provider_lib
from .request_index import RequestIndex, TOKEN_RE

if TYPE_CHECKING:
    from .engine import Engine

MAX_UPLOAD_MB = 400
# 扫描提交上限：客户端所选文件绝对路径 JSON 整体提交（5000 项 × Windows 长路径
# ~1.3-1.5MB 会撞默认 1MB 上限 → 400 bad body size；16MB ≈ 10 倍余量）
MAX_SCAN_SUBMIT_MB = 16

# 上传流式块大小（避免整包读入内存；2.5h 影片 opus ~30-80MB）
UPLOAD_CHUNK = 1024 * 1024

_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
_EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")


def _clean_ext(raw: Any) -> str:
    return str(raw or "opus").lstrip(".").lower()


def cache_path(inbox_dir: Path, sha1: str, ext: str) -> Path:
    return inbox_dir / f"{sha1}.{ext}"

# ---------------------------------------------------------------------------
# /config whitelist
#
# Every item here is read by the engine *per job* (infer command build,
# finalize, polish, emby refresh), so updates take effect for jobs submitted
# afterwards; running jobs are untouched. Server-internal settings
# (infer.command/cwd/extra_args, watch.*, progress.*, subtitle.output_dir)
# are deliberately NOT exposed.
#
# (path, label, type, options|None, secret)
# ---------------------------------------------------------------------------
CONFIG_ITEMS: list[tuple[str, str, str, Optional[list[str]], bool]] = [
    # —— 字幕（输出命名 / 跳过判定 / 指纹）——
    ("subtitle.lang_tag", "字幕语言标签", "string", None, False),
    ("subtitle.naming", "输出命名方式", "enum", ["rename", "keep"], False),
    ("subtitle.formats", "输出格式（逗号分隔）", "list", None, False),
    ("subtitle.tag_formats", "语言标签适用扩展名（逗号分隔）", "list", None, False),
    ("subtitle.output_dir", "输出目录（服务端路径）", "string", None, False),
    ("subtitle.skip_if_exists", "字幕已存在时跳过", "bool", None, False),
    ("subtitle.overwrite", "覆盖已存在字幕", "bool", None, False),
    ("subtitle.skip_embedded", "内嵌字幕时跳过", "enum", ["off", "target", "any"], False),
    ("subtitle.embedded_langs", "内嵌字幕目标语言（逗号分隔）", "list", None, False),
    ("subtitle.marker", "字幕写入 JavScribe 指纹", "bool", None, False),
    ("subtitle.output_mode", "字幕输出（MOSS 引擎）", "enum", ["zh", "ja_only", "bilingual"], False),
    ("subtitle.conflict", "已有字幕时", "enum", ["auto", "skip", "overwrite", "rename"], False),
    ("subtitle.filter_vocalisations", "过滤纯喘息 / 语气词", "bool", None, False),
    # —— 推理引擎 ——
    ("infer.device", "推理设备", "enum", ["auto", "cpu", "cuda"], False),
    ("infer.model", "字幕模型", "string", None, False),
    ("infer.concurrency", "转译并发数", "int", None, False),
    ("infer.coalesce_max_jobs", "合并批任务数（模型复用）", "int", None, False),
    ("infer.model_keepalive_s", "模型常驻空闲释放（秒）", "int", None, False),
    ("infer.vram_per_instance_gb", "单实例显存预检阈值（GB）", "int", None, False),
    ("infer.log_level", "日志级别", "enum", ["DEBUG", "INFO", "WARNING", "ERROR"], False),
    ("infer.batch", "批量推理", "bool", None, False),
    ("infer.max_batch_size", "批处理大小", "int", None, False),
    # —— 识别引擎（ChickenRice / MOSS）——
    ("infer.engine", "识别引擎", "enum", ["chickenrice", "moss"], False),
    ("moss.runtime_dir", "MOSS 运行库目录", "string", None, False),
    ("moss.model_path", "MOSS 主模型（GGUF）", "string", None, False),
    ("moss.mmproj_path", "MOSS 音频投影（mmproj）", "string", None, False),
    ("moss.prompt", "MOSS 转写提示词", "string", None, False),
    ("moss.hotwords", "MOSS 热词", "string", None, False),
    ("moss.chunk_target_s", "识别分块上限（秒）", "int", None, False),
    ("moss.n_ctx", "MOSS 上下文长度", "int", None, False),
    ("moss.gpu_device", "MOSS GPU 编号", "int", None, False),
    ("moss.max_new_tokens", "单块最大输出 token（0=自动）", "int", None, False),
    ("moss.filter_vocalisations", "过滤纯喘息/语气词", "bool", None, False),
    # —— 转写供应商调用参数 ——
    ("transcribe.chunk_target_s", "长音频分块上限（秒）", "int", None, False),
    ("transcribe.language", "转写语言", "string", None, False),
    ("transcribe.prompt", "转写提示词", "string", None, False),
    # —— 独立翻译（MOSS 链路）——
    ("translate.backend", "翻译后端", "enum", ["llamacpp", "openai"], False),
    ("translate.target_lang", "目标语言", "string", None, False),
    ("translate.style", "翻译风格提示", "string", None, False),
    ("translate.glossary", "自定义术语表（每行 原文-译文）", "string", None, False),
    ("translate.term_male", "中文默认男部位译词", "string", None, False),
    ("translate.term_female", "中文默认女部位译词", "string", None, False),
    ("translate.timeout_s", "翻译请求超时（秒）", "int", None, False),
    ("translate.cache_enabled", "复用已翻译结果", "bool", None, False),
    ("translate.openai.base_url", "API 翻译地址（OpenAI 兼容）", "string", None, False),
    ("translate.openai.model", "API 翻译模型", "string", None, False),
    ("translate.openai.api_key", "API 翻译 Key", "secret", None, True),
    ("translate.openai.json_schema", "使用严格 JSON Schema", "bool", None, False),
    ("translate.openai.batch_size", "API 每批字幕条数", "int", None, False),
    ("translate.llamacpp.server_path", "llama-server 程序路径", "string", None, False),
    ("translate.llamacpp.model_path", "本地翻译模型（Hy-MT3 GGUF）", "string", None, False),
    ("translate.llamacpp.ctx_size", "本地翻译上下文长度", "int", None, False),
    ("translate.llamacpp.parallel", "本地翻译并发槽数", "int", None, False),
    ("translate.llamacpp.batch_size", "本地每批字幕条数", "int", None, False),
    # —— VAD 过滤 ——
    ("vad.threshold", "VAD 语音检测阈值", "float", None, False),
    # —— AI 润色（可选 LLM 复核）——
    ("polish.enabled", "启用 AI 润色", "bool", None, False),
    ("polish.base_url", "润色服务地址", "string", None, False),
    ("polish.model", "润色模型", "string", None, False),
    ("polish.batch_lines", "润色批行数", "int", None, False),
    ("polish.timeout_s", "润色请求超时（秒）", "int", None, False),
    ("polish.api_key", "润色 API Key", "secret", None, True),
    # —— Emby 库刷新 ——
    ("emby.enabled", "启用 Emby 刷新", "bool", None, False),
    ("emby.url", "Emby 地址", "string", None, False),
    ("emby.api_key", "Emby API Key", "secret", None, True),
    # —— 音频修复（JASNA，前置降噪）——
    ("jasna.enabled", "启用音频修复（JASNA）", "bool", None, False),
    ("jasna.output", "修复输出命名模板", "string", None, False),
    # —— 扫描规则（服务端 /scan 生效）——
    ("scan.video_exts", "视频扩展名（逗号分隔）", "list", None, False),
    ("scan.subtitle_patterns", "已有字幕判定后缀（逗号分隔）", "list", None, False),
    ("scan.recurse", "扫描时进入子目录", "bool", None, False),
    # —— 存储 ——
    ("storage.retention_days", "缓存保留天数（音轨/字幕）", "int", None, False),
]

CONFIG_SPEC = {path: (label, ftype, options, secret) for path, label, ftype, options, secret in CONFIG_ITEMS}

# 服务端内部键：可经 PUT /config 热调（power user / 运维排障），但不出现在客户端
# 设置页（build_config_view 动态渲染全量 items，隐藏须服务端做）。
UI_HIDDEN_CONFIG_PATHS: frozenset[str] = frozenset({"infer.vram_per_instance_gb"})

# 每项的帮助文案（客户端「服务设置」? 图标悬浮展示；旧客户端忽略该字段）
CONFIG_HINTS: dict[str, str] = {
    "subtitle.lang_tag": "加在影片名后的语言标签：zh → <片名>.zh.srt。客户端下载/写回按该标签匹配，无特殊需求保持 zh。",
    "subtitle.naming": "rename = 统一改名为 <片名>.<标签>.srt（推荐，客户端按此命名写回）；keep = 保留引擎原始输出文件名。",
    "subtitle.formats": "识别引擎一次产出的字幕格式，逗号分隔。必须包含 srt（客户端链路按 srt 交付），可加 vtt / lrc。",
    "subtitle.tag_formats": "落位时加语言标签的扩展名：这些格式的文件会命名成 <片名>.<标签>.*；其它格式保留引擎原文件名。",
    "subtitle.output_dir": "服务端上字幕落盘目录的绝对路径。留空 = 与源视频同目录（推荐；远端任务的字幕随后会经下载/写回交付，本地路径填了客户端也取不到）。",
    "subtitle.skip_if_exists": "目标字幕文件已存在时，该视频直接跳过、不再重复生成。",
    "subtitle.overwrite": "目标字幕已存在时，用新生成的覆盖。与「已存在时跳过」同时开启时，覆盖优先。",
    "subtitle.skip_embedded": "off = 永不跳过；target = 仅当内嵌轨命中下方目标语言时跳过（推荐）；any = 有任意内嵌字幕轨就跳过。",
    "subtitle.embedded_langs": "「内嵌字幕时跳过」生效时用的目标语言，如 zh、ja，逗号分隔；内嵌轨语言命中即视为已有字幕。",
    "subtitle.marker": "在生成的 srt 末尾追加 JavScribe 指纹（注释 + 0 时长 cue），用于识别本工具产出的文件；幂等，已有指纹不重复写。",
    "subtitle.output_mode": "MOSS 引擎的字幕输出：zh=仅译文（默认）；ja_only=仅日文（文件名为 <片名>.ja.srt）；bilingual=同一时间轴先日文后译文。ChickenRice 链路固定为译文，不读取此项。",
    "subtitle.conflict": "目标字幕已存在时：auto=沿用下方「字幕已存在时跳过」与「覆盖已存在字幕」两个旧开关（默认，保持旧行为）；skip=跳过；overwrite=覆盖；rename=另存新文件（如 <片名>.zh (2).srt，不覆盖旧结果）。",
    "infer.device": "cuda = 用服务端 GPU 推理（需已装驱动）；cpu = 纯 CPU（慢很多）；auto = 引擎自行选择。",
    "infer.model": "识别模型目录/名。通常保持不变；改成别的名字前需确认服务端已有该模型。",
    "infer.concurrency": "服务端同时转译的任务数（= 并行加载的模型实例数）。默认 1（串行）；每实例约占 4~6GB 显存（GPU 模式）或相应 CPU 核数。显存充足（如 24GB 显卡）时调 2~3 可提升整批吞吐，单个任务耗时基本不变；显存不足会导致 OOM 失败，请按服务端显卡调整。保存后立即对后续任务生效，运行中任务不受影响。",
    "infer.coalesce_max_jobs": "队列里还有待处理任务时，把最多 N-1 个后续同源任务并入当前转写进程：一次模型加载覆盖整批，省掉每任务的模型加载耗时（任务多时明显提速）。1 = 现状（每任务一个进程）；越大省加载越多，但单进程覆盖文件更多、单文件等待可能变长。保存后立即对后续任务生效，运行中任务不受影响。",
    "infer.model_keepalive_s": "模型常驻：转写进程启动后保持模型加载，后续任务零加载直接开跑；连续 N 秒没有新批才退出释放显存。默认 600（10 分钟）；0 = 关闭常驻（每个任务重新加载模型）。仅 Linux 服务端生效，保存后立即对后续任务生效，运行中任务不受影响。",
    "infer.log_level": "识别引擎日志详细度。排障用 DEBUG，平时 WARNING 更安静。",
    "infer.batch": "开启后引擎把队列内多个音轨合并成批推理，GPU 利用率与排队吞吐更高。",
    "infer.max_batch_size": "一批最多并行多少条音轨：越大排空越快、显存/内存压力越高；默认 8。",
    "infer.engine": "识别引擎：chickenrice = 现有 ChickenRice（海南鸡）一步日→中链路（默认）；moss = MOSS 日语识别（带说话人）+ 独立翻译，可选只出译文/仅日文/双语。切换只影响之后提交的任务。",
    "moss.runtime_dir": "MOSS 使用的 llama.cpp 运行库目录（含 libllama/ggml 共享库）。需与权重的 GGUF 版本匹配。",
    "moss.model_path": "MOSS 主模型 GGUF 文件路径（如 MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf）。",
    "moss.mmproj_path": "MOSS 音频投影 mmproj GGUF 文件路径（与主模型配对）。",
    "moss.prompt": "转写提示词（要求输出时间戳与说话人编号）。留空用内置默认。",
    "moss.hotwords": "人名/专有名词热词，附加在提示词后，提高识别命中。",
    "moss.chunk_target_s": "长音频按停顿时切块的目标上限（秒，30~600）。默认 180；块越小越省显存、越容易中断续跑，但块边界越多。",
    "moss.n_ctx": "MOSS 解码上下文长度。默认 8192；长分块或长提示词不足时调大。",
    "moss.gpu_device": "使用哪张 GPU（从 0 开始）。多卡服务按卡分配。",
    "moss.max_new_tokens": "每个分块最多生成多少 token；0 = 按分块时长自动估算。",
    "moss.filter_vocalisations": "在翻译和排版前过滤连续纯喘息/语气词；默认关闭。只影响 MOSS 链路。",
    "translate.backend": "翻译后端：llamacpp = 服务端本地的 Hy-MT3 模型（由 llama-server 加载）；openai = 任意 OpenAI 兼容翻译接口。",
    "translate.target_lang": "翻译目标语言（默认简体中文）。中文繁简转换依赖可选的 opencc；英文等其他语言直接交给模型。",
    "translate.style": "翻译风格提示（如语气/口吻要求），最多 600 字；不写删句/合并/改格式的要求。",
    "translate.glossary": "自定义术语表，每行「原文-译文」；同一行的「词1/词2-译文」表示多个原文词对应同一译文。优先级高于默认译词。",
    "translate.term_male": "中文目标下，原文明确提到男性部位且术语表未另指定时使用的默认译词；留空由模型自译。",
    "translate.term_female": "中文目标下，原文明确提到女性部位且术语表未另指定时使用的默认译词；留空由模型自译。",
    "translate.timeout_s": "单次翻译请求的最长等待秒数（5~3600）。",
    "translate.cache_enabled": "按原文+翻译设置复用已翻好的译文，重跑或改词表时省掉未变条目的请求。",
    "translate.openai.base_url": "OpenAI 兼容翻译接口地址（如 https://api.deepseek.com 或 http://127.0.0.1:8000/v1）。",
    "translate.openai.model": "API 翻译使用的模型名。",
    "translate.openai.api_key": "API 翻译的 Key（留空 = 保持现值）。只发送到上面的接口地址。",
    "translate.openai.json_schema": "开启时要求接口按严格 JSON Schema 返回；中转端点不支持时关闭，改用普通 JSON 对象输出。",
    "translate.openai.batch_size": "每次发给 API 的字幕条数（1~200，默认 40）。",
    "translate.llamacpp.server_path": "llama-server 可执行文件路径；留空则从 PATH 中查找。",
    "translate.llamacpp.model_path": "本地翻译模型（Hy-MT3-7B 等 GGUF）文件路径。",
    "translate.llamacpp.ctx_size": "llama-server 的上下文长度（默认 4096）。",
    "translate.llamacpp.parallel": "llama-server 的并发槽数（默认 1）。",
    "translate.llamacpp.batch_size": "本地翻译每次发一批的字幕条数（1~60，默认 12）。",
    "vad.threshold": "语音检测阈值 0.01~0.99：越高越抗背景噪声，但轻声可能被切掉；越低越灵敏，但音乐/噪声更容易被当成语音识别。留空用引擎默认 0.5。",
    "polish.enabled": "生成字幕后再用大语言模型通读一遍，修正错译、漏译与不通顺。需同时配置下方地址/模型/Key 才生效。",
    "polish.base_url": "OpenAI 兼容 Chat 接口地址（Ollama / vLLM / 商用 API 均可），如 http://127.0.0.1:11434/v1。",
    "polish.model": "润色模型名，须与润色服务里登记的模型一致，如 qwen2.5:14b。",
    "polish.batch_lines": "每次发给模型的字幕行数。过大易让模型改错行数；默认 60。",
    "polish.timeout_s": "单次请求润色服务的超时秒数。本地模型跑长字幕建议调大，如 600。",
    "polish.api_key": "润色服务的 Key。留空 = 保持现值；只会发送到你配置的润色服务地址。",
    "emby.enabled": "字幕生成后通知 Emby 刷新媒体库，新字幕轨立即可选（需服务端能访问到 Emby 地址）。",
    "emby.url": "Emby 访问地址，如 http://192.168.1.100:8096。",
    "emby.api_key": "Emby 管理员 API Key。留空 = 保持现值。",
    "jasna.enabled": "识别前先对音轨做 JASNA 降噪修复。仅当服务端已配置 JASNA 命令（服务端内部设置，不能在此改）时可用。",
    "jasna.output": "修复后音频的文件名模板：{stem}=影片名，{ext}=扩展名，如 {stem}_restored{ext}。",
    "scan.video_exts": "「扫描目录」时当作视频的扩展名，逗号分隔，如 mp4, mkv, ts。",
    "scan.subtitle_patterns": "判定「该视频已有字幕文件」的后缀，如 .zh.srt, .srt：同目录存在 <片名>+<后缀> 即视为已有字幕。",
    "scan.recurse": "「扫描目录」时是否递归进入子目录。",
    "storage.retention_days": "服务端自动清理周期：inbox 里的上传音轨与生成字幕副本，超过 N 天未被引用即删除；落在影片旁的成品字幕不受影响。",
}

_LANG_TAG_RE = re.compile(r"^[A-Za-z0-9]{2,16}$")

# ChickenRice 支持的字幕输出格式（modal_infer.SUB_FORMATS = "srt,vtt,lrc"）
_SUB_FMT_ALLOWED = ("srt", "vtt", "lrc")


def _normalize_subtitle_formats(value: Any, *, require_srt: bool) -> list[str]:
    """字幕格式列表：接受 list[str] 或逗号分隔字符串；成员限 srt/vtt/lrc，1~3 项。"""
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, list):
        items = [x for x in value if isinstance(x, str)]
    else:
        raise ConfigError("字幕格式需要字符串数组或逗号分隔字符串")
    out: list[str] = []
    for raw in items:
        ext = str(raw).strip().lower().lstrip(".")
        if not ext:
            continue
        if ext not in _SUB_FMT_ALLOWED:
            raise ConfigError(f"非法字幕格式: {raw!r}（仅支持 {' / '.join(_SUB_FMT_ALLOWED)}）")
        if ext not in out:
            out.append(ext)
    if not out:
        raise ConfigError("字幕格式不能为空")
    if require_srt and "srt" not in out:
        raise ConfigError("字幕格式必须包含 srt（客户端链路按 srt 交付）")
    return out


class ConfigError(ValueError):
    """PUT /config payload rejected (unknown path / bad type / bad value)."""


def validate_config_updates(values: dict[str, Any]) -> list[tuple[str, str, Any]]:
    """Validate a {path: value} dict against CONFIG_ITEMS.

    Returns the accepted updates as [(section, key, value), ...] (ordered as
    given). Secret paths with an empty string mean "keep current" and are
    dropped. Raises ConfigError on the first problem.
    """
    if not isinstance(values, dict):
        raise ConfigError("values 必须是对象 {path: value}")
    out: list[tuple[str, str, Any]] = []
    for path, value in values.items():
        spec = CONFIG_SPEC.get(path)
        if spec is None:
            raise ConfigError(f"不支持的配置项: {path}")
        _label, ftype, options, secret = spec
        if ftype == "bool":
            if not isinstance(value, bool):
                raise ConfigError(f"{path} 需要布尔值")
        elif ftype == "int":
            # 0 有明确含义的项：常驻秒数 0=关闭常驻；moss 单块最大 token 0=按音频时长自动
            nonneg = path in ("infer.model_keepalive_s", "moss.max_new_tokens")
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or (value < 1 and not nonneg):
                raise ConfigError(f"{path} 需要{'非负整数' if nonneg else '正整数'}")
            if path == "infer.model_keepalive_s" and value > 86400:
                raise ConfigError(f"{path} 最大 86400")
            if path == "infer.max_batch_size" and value > 128:
                raise ConfigError(f"{path} 最大 128")
            if path == "infer.concurrency" and value > 4:
                raise ConfigError(f"{path} 最大 4")
            if path == "infer.coalesce_max_jobs" and value > 50:
                raise ConfigError(f"{path} 最大 50")
            if path == "infer.vram_per_instance_gb" and value > 512:
                raise ConfigError(f"{path} 最大 512")
            if path == "polish.batch_lines" and value > 1000:
                raise ConfigError(f"{path} 最大 1000")
            if path == "storage.retention_days" and value > 3650:
                raise ConfigError(f"{path} 最大 3650")
            if path == "polish.timeout_s" and not (5 <= value <= 3600):
                raise ConfigError(f"{path} 需在 5 ~ 3600 之间")
            if path == "moss.chunk_target_s" and not (30 <= value <= 600):
                raise ConfigError(f"{path} 需在 30 ~ 600 之间")
            if path == "transcribe.chunk_target_s" and not (30 <= value <= 600):
                raise ConfigError(f"{path} 需在 30 ~ 600 之间")
            if path == "moss.n_ctx" and not (2048 <= value <= 131072):
                raise ConfigError(f"{path} 需在 2048 ~ 131072 之间")
            if path == "moss.gpu_device" and value > 32:
                raise ConfigError(f"{path} 最大 32")
            if path == "moss.max_new_tokens" and value > 65536:
                raise ConfigError(f"{path} 最大 65536")
            if path == "translate.timeout_s" and not (5 <= value <= 3600):
                raise ConfigError(f"{path} 需在 5 ~ 3600 之间")
            if path == "translate.openai.batch_size" and not (1 <= value <= 200):
                raise ConfigError(f"{path} 需在 1 ~ 200 之间")
            if path == "translate.llamacpp.ctx_size" and not (512 <= value <= 131072):
                raise ConfigError(f"{path} 需在 512 ~ 131072 之间")
            if path == "translate.llamacpp.parallel" and not (1 <= value <= 16):
                raise ConfigError(f"{path} 需在 1 ~ 16 之间")
            if path == "translate.llamacpp.batch_size" and not (1 <= value <= 60):
                raise ConfigError(f"{path} 需在 1 ~ 60 之间")
        elif ftype == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"{path} 需要数字")
            v = float(value)
            if not (0.01 <= v <= 0.99):
                raise ConfigError(f"{path} 需在 0.01 ~ 0.99 之间")
            value = v
        elif ftype == "enum":
            if not isinstance(value, str) or value not in (options or []):
                raise ConfigError(f"{path} 需要取值为 {options} 之一")
        elif ftype == "secret":
            if not isinstance(value, str) or len(value) > 512:
                raise ConfigError(f"{path} 需要字符串（≤512 字符）")
            if value == "":
                continue  # empty = keep current
        elif ftype == "list":
            try:
                if path == "scan.video_exts":
                    value = scanlib.normalize_video_exts(value)
                elif path == "scan.subtitle_patterns":
                    value = scanlib.normalize_subtitle_patterns(value)
                elif path == "subtitle.embedded_langs":
                    try:
                        value = subprobe.normalize_embedded_langs(value)
                    except subprobe.EmbedLangsError as ex2:
                        raise scanlib.ScanError(str(ex2))
                elif path == "subtitle.formats":
                    value = _normalize_subtitle_formats(value, require_srt=True)
                elif path == "subtitle.tag_formats":
                    value = _normalize_subtitle_formats(value, require_srt=False)
                else:  # 通用 list（预留）
                    raise scanlib.ScanError(f"{path} 暂不支持列表更新")
            except scanlib.ScanError as ex:
                raise ConfigError(str(ex))
        else:  # string
            if not isinstance(value, str):
                raise ConfigError(f"{path} 需要字符串")
            value = value.strip()
            # 多行文本（术语表/提示词/风格）与路径给更长的上限
            if path == "translate.glossary":
                max_len = 4000
            elif path in ("moss.prompt", "transcribe.prompt"):
                max_len = 1000
            elif path == "transcribe.language":
                max_len = 16
            elif path == "translate.style":
                max_len = 600
            elif path.endswith("_dir") or path.endswith("_path") or path.endswith("base_url"):
                max_len = 1024
            else:
                max_len = 512
            if len(value) > max_len:
                raise ConfigError(f"{path} 过长（≤{max_len} 字符）")
            if path == "subtitle.lang_tag" and not _LANG_TAG_RE.match(value):
                raise ConfigError("subtitle.lang_tag 需要 2-16 位字母数字（如 zh / ja）")
            if path == "jasna.output":
                if not (1 <= len(value) <= 128):
                    raise ConfigError("jasna.output 需 1~128 字符")
                if "/" in value or "\\" in value:
                    raise ConfigError("jasna.output 是文件名模板，不能含路径分隔符")
                if "{stem}" not in value and "{ext}" not in value:
                    raise ConfigError("jasna.output 需包含 {stem} 或 {ext}")
        section, key = path.split(".", 1)
        out.append((section, key, value))
    return out


def build_config_view(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Current values for the GET /config view; secret items are masked."""
    items: list[dict[str, Any]] = []
    for path, label, ftype, options, secret in CONFIG_ITEMS:
        if path in UI_HIDDEN_CONFIG_PATHS:
            continue
        section, key = path.split(".", 1)
        cur = (cfg.get(section) or {}).get(key)
        if secret:
            value = "***" if (isinstance(cur, str) and cur) else ""
        else:
            value = cur
        item: dict[str, Any] = {"path": path, "label": label, "type": ftype, "value": value}
        if options is not None:
            item["options"] = options
        if secret:
            item["secret"] = True
        hint = CONFIG_HINTS.get(path)
        if hint:
            item["hint"] = hint
        items.append(item)
    return items


def apply_config_updates(cfg: dict[str, Any], updates: list[tuple[str, str, Any]]) -> None:
    """Hot-apply updates to the in-memory cfg dict (read per job by engine)."""
    for section, key, value in updates:
        cfg.setdefault(section, {})[key] = value


def persist_config_updates(
    config_path: Path, profile: str, updates: list[tuple[str, str, Any]]
) -> None:
    """Write updates into the config file under the active profile section."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("配置文件结构异常（顶层不是对象）")
    profiles = raw.get("profiles")
    if isinstance(profiles, dict) and profile in profiles and isinstance(profiles[profile], dict):
        target = profiles[profile]
    else:
        target = raw
    for section, key, value in updates:
        sec = target.get(section)
        if not isinstance(sec, dict):
            sec = {}
            target[section] = sec
        sec[key] = value
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(config_path)


def mask_provider(p: dict[str, Any]) -> dict[str, Any]:
    key = str(p.get("api_key") or "")
    return {
        "id": str(p.get("id") or ""),
        "name": str(p.get("name") or ""),
        "base_url": str(p.get("base_url") or ""),
        "api_key": "***" if key else "",
        "has_key": bool(key),
    }


def providers_view(cfg: dict[str, Any]) -> dict[str, Any]:
    """供应商列表（Key 掩码）+ 三个用途的绑定，供设置页使用。"""
    raw_roles = cfg.get("roles") or {}
    roles: dict[str, dict[str, str]] = {}
    for role in provider_lib.ROLES:
        r = raw_roles.get(role) or {}
        roles[role] = {
            "provider": str(r.get("provider") or ""),
            "model": str(r.get("model") or ""),
        }
    return {
        "providers": [mask_provider(p) for p in provider_lib.providers(cfg)],
        "roles": roles,
    }


def persist_sections(config_path: Path, profile: str, sections: dict[str, Any]) -> None:
    """整段写回配置（providers 列表 / roles 对象等不能按标量路径更新的项）。"""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("配置文件结构异常（顶层不是对象）")
    profiles = raw.get("profiles")
    if isinstance(profiles, dict) and profile in profiles and isinstance(profiles[profile], dict):
        target = profiles[profile]
    else:
        target = raw
    for key, value in sections.items():
        target[key] = value
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(config_path)


class _Handler(BaseHTTPRequestHandler):
    engine: "Engine"  # set by ProgressHTTP
    profile: str = ""
    inbox_dir: Path
    config_path: Optional[Path] = None
    request_index: RequestIndex

    def _request_token(self) -> str | None:
        token = self.headers.get("X-Request-Id")
        if token is not None and not TOKEN_RE.fullmatch(token):
            self._send(400, {"ok": False, "error": "X-Request-Id 格式非法"})
            raise ValueError("invalid request token")
        return token

    def _admit(self, token: str | None, fingerprint: str, create) -> None:
        try:
            code, response = self.request_index.submit(
                token, fingerprint, create, lambda jid: self.engine.job_by_id(jid) is not None)
        except (OSError, KeyError, TypeError):
            self._send(503, {"ok": False, "error": "请求登记失败；请核对服务任务后再重试"})
            return
        self._send(code, response)

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        self.engine.log(f"[http] {self.address_string()} {fmt % args}")

    # -- helpers ---------------------------------------------------------
    def _send(self, code: int, payload, ctype: str = "application/json",
              extra: Optional[dict[str, str]] = None) -> None:
        if isinstance(payload, (dict, list)):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = bytes(payload)
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _result_disposition(self, job: "Job") -> str:
        """Content-Disposition with the source-video name (not the task id).

        Upload jobs keep the original video name in job.label (X-Source-Name);
        local jobs use the real file path.  sha1-named inbox uploads without a
        source name fall back to the job id.
        """
        lang = str((self.engine.cfg.get("subtitle") or {}).get("lang_tag") or "zh")
        name: Optional[str] = None
        label = (job.label or "").strip()
        if label and not label.startswith("文件夹扫描"):
            cand = Path(label).name
            if Path(cand).suffix:
                name = cand
        if name is None:
            for t in job.files:
                if t.path.suffix.lstrip(".").lower() in VIDEO_EXTS:
                    name = t.path.name
                    break
        if name is None and job.files:
            name = job.files[0].path.name
        stem = Path(name or "result").stem
        if re.fullmatch(r"[0-9a-f]{40}", stem):
            stem = job.id
        base = f"{stem}.{lang}.srt" if lang not in ("", "none") else f"{stem}.srt"
        ascii_stem = base if base.isascii() else f"{job.id}.srt"
        quoted = urllib.parse.quote(base)
        return f'attachment; filename="{ascii_stem}"; filename*=UTF-8\'\'{quoted}'


    def _check_api_key(self) -> bool:
        """X-Api-Key gate for /config. False means an error was already sent."""
        expected = str((self.engine.cfg.get("api") or {}).get("key") or "")
        if not expected:
            self._send(403, {"ok": False, "error": "服务未设置 API Key（JAVSCRIBE_API_KEY）"})
            return False
        got = self.headers.get("X-Api-Key") or ""
        if not hmac.compare_digest(got, expected):
            self._send(401, {"ok": False, "error": "API Key 不正确"})
            return False
        return True

    def _read_json_body(self, max_bytes: int = 1024 * 1024) -> Optional[dict]:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            # 桌面客户端 httpJson 用 Node req.write 发体、不设 Content-Length →
            # Node 自动 chunked；http.server 不自动解码 → 必须在此接住，
            # 否则一切带体 POST（/scan/submit、PUT /config）全被 400
            raw = self._read_chunked_body(max_bytes)
            if raw is None:
                return None
        else:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > max_bytes:
                self._send(400, {"ok": False, "error": f"bad body size (max {max_bytes // 1024}KB)"})
                return None
            raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "body 不是合法 JSON"})
            return None
        if not isinstance(body, dict):
            self._send(400, {"ok": False, "error": "body 必须是 JSON 对象"})
            return None
        return body

    def _read_chunked_body(self, max_bytes: int) -> Optional[bytes]:
        """解码 Transfer-Encoding: chunked 请求体（http.server 不自动解码）。"""
        parts: list[bytes] = []
        total = 0
        for _ in range(10_000_000):  # 防御死循环
            size_line = self.rfile.readline(64).strip()
            if not size_line:
                break  # 连接提前断开
            try:
                size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
            except ValueError:
                self._send(400, {"ok": False, "error": f"bad body size (max {max_bytes // 1024}KB)"})
                return None
            if size == 0:
                break
            total += size
            if total > max_bytes:
                self._send(400, {"ok": False, "error": f"bad body size (max {max_bytes // 1024}KB)"})
                return None
            data = self.rfile.read(size)
            if len(data) != size:
                break
            self.rfile.read(2)  # 块尾 \r\n
            parts.append(data)
        return b"".join(parts)

    # -- GET -------------------------------------------------------------
    def do_GET(self) -> None:
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 2 and parts[0] == "requests":
            if not self._check_api_key():
                return
            if not TOKEN_RE.fullmatch(parts[1]):
                self._send(400, {"ok": False, "error": "请求标识非法"})
                return
            row = self.request_index.lookup(parts[1], lambda jid: self.engine.job_by_id(jid) is not None)
            self._send(200, row) if row else self._send(404, {"ok": False, "error": "request-not-found"})
            return
        if not parts or parts[0] == "health":
            e = self.engine
            self._send(
                200,
                {
                    "ok": True,
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "profile": self.profile,
                    "device": e.cfg.get("infer", {}).get("device", "auto"),
                    "stats": e.stats(),  # 累计终态统计（老客户端忽略新字段）
                    "paused": e.paused,  # 队列暂停（老客户端忽略新字段）
                    "batch_paused": e.batch_paused_ids,  # batch 暂停标记（老客户端忽略新字段）
                    "jobs": [j.to_dict() for j in e.jobs],
                },
            )
            return
        if len(parts) == 1 and parts[0] == "ready":
            # 组件就绪自检（客户端「服务设置」弹窗按需拉取；本地检查毫秒级，
            # 与 /health 同敏感级：无鉴权、仅内网）
            self._send(200, readinesslib.build_readiness_report(self.engine.cfg), "application/json")
            return
        if parts[:2] == ["metrics", "json"] or (
            len(parts) == 1 and parts[0] == "metrics"
            and (urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                 .get("fmt") or [""])[0] == "json"
        ):
            # JSON 监控快照：GPU 利用率/显存 + 调度（在途/排队/累计）+ 1h 采样历史
            # （前端服务卡片迷你趋势图；老 serve 无此路由 → 404，工作台降级隐藏）
            self._send(200, self.live.snapshot(self.metrics), "application/json")
            return
        if len(parts) == 1 and parts[0] == "metrics":
            # 与 /jobs 同敏感级：无鉴权、仅内网（暴露文件名与 /jobs 一致）
            body = self.metrics.render(self.engine)
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
            return
        if len(parts) == 1 and parts[0] == "config":
            if not self._check_api_key():
                return
            self._send(200, {"ok": True, "profile": self.profile, "items": build_config_view(self.engine.cfg)})
            return
        if len(parts) == 1 and parts[0] == "providers":
            self._send(200, {"ok": True, **providers_view(self.engine.cfg)})
            return
        if len(parts) == 1 and parts[0] == "scan":
            if not self._check_api_key():
                return
            self.metrics.inc_scan_requests()
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            raw = (q.get("path") or [""])[0]
            try:
                root, mapped = scanlib.resolve_scan_root(raw)
                result = scanlib.scan_dir(root, self.engine.cfg)
            except scanlib.ScanError as ex:
                self._send(400, {"ok": False, "error": str(ex)})
                return
            self._send(200, {"ok": True, "mapped": mapped, **result})
            return
        if len(parts) == 2 and parts[0] == "cache" and parts[1] == "check":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            sha1 = str((q.get("sha1") or [""])[0]).lower()
            if not _SHA1_RE.match(sha1):
                self._send(400, {"ok": False, "error": "sha1 参数缺失或非法（需 40 位十六进制）"})
                return
            ext = _clean_ext((q.get("ext") or [None])[0])
            if not _EXT_RE.match(ext):
                self._send(400, {"ok": False, "error": "ext 参数非法"})
                return
            size_raw = (q.get("size") or [None])[0]
            p = cache_path(self.inbox_dir, sha1, ext)
            resp: dict[str, Any] = {"ok": True, "cached": False}
            if p.is_file():
                actual = p.stat().st_size
                if size_raw is not None:
                    try:
                        if int(size_raw) != actual:
                            self._send(200, {"ok": True, "cached": False, "size": actual})
                            return
                    except ValueError:
                        pass
                resp["cached"] = True
                resp["size"] = actual
            self._send(200, resp)
            return
        if parts[0] == "jobs":
            if len(parts) == 1:
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                batch_id = (q.get("batch_id") or [None])[0]
                # ?detail=1：摘要+per-file 明细一次拉齐（桌面端单飞，免逐 job 打 /jobs/<id> 的
                # 请求洪水）；可叠 batch_id 过滤；不带参数时逐字节不变（老客户端兼容）
                detail = (q.get("detail") or [None])[0] == "1"
                jobs = self.engine.jobs
                if batch_id is not None:
                    jobs = [j for j in jobs if j.batch_id == batch_id]
                self._send(200, [j.to_dict(detail=detail) for j in jobs])
                return
            job = self.engine.job_by_id(parts[1])
            if job is None:
                self._send(404, {"ok": False, "error": "job not found"})
                return
            if len(parts) >= 3 and parts[2] in ("result", "result.srt"):
                data = self.engine.result_srt_bytes(job)
                if data is None:
                    self._send(404, {"ok": False, "error": "no result srt yet"})
                else:
                    self._send(200, data, "text/plain",
                               extra={"Content-Disposition": self._result_disposition(job)})
                return
            self._send(200, job.to_dict(detail=True))
            return
        self._send(404, {"ok": False, "error": "not found"})

    # -- POST /jobs/<id>/retry + /scan/submit ---------------------------------
    def do_POST(self) -> None:
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 1 and parts[0] == "providers":
            body = self._read_json_body()
            if body is None:
                return
            cfg = self.engine.cfg
            plist = [dict(p) for p in provider_lib.providers(cfg)]
            pid = str(body.get("id") or "").strip()
            name = str(body.get("name") or "").strip()
            base_url = str(body.get("base_url") or "").strip().rstrip("/")
            api_key = body.get("api_key")
            if not name:
                self._send(400, {"ok": False, "error": "请填写供应商名称"})
                return
            if len(name) > 60:
                self._send(400, {"ok": False, "error": "供应商名称过长（≤60 字符）"})
                return
            if not re.match(r"^https?://[^\s]+$", base_url):
                self._send(400, {"ok": False, "error": "接口地址需要以 http:// 或 https:// 开头"})
                return
            if len(base_url) > 1024:
                self._send(400, {"ok": False, "error": "接口地址过长（≤1024 字符）"})
                return
            if isinstance(api_key, str) and len(api_key) > 512:
                self._send(400, {"ok": False, "error": "API Key 过长（≤512 字符）"})
                return
            existing = None
            if pid:
                existing = next((p for p in plist if str(p.get("id") or "") == pid), None)
                if existing is None:
                    self._send(404, {"ok": False, "error": "供应商不存在"})
                    return
            if existing is not None:
                existing["name"] = name
                existing["base_url"] = base_url
                if isinstance(api_key, str) and api_key.strip():
                    existing["api_key"] = api_key.strip()
                item = existing
            else:
                item = {
                    "id": "p_" + uuid.uuid4().hex[:10],
                    "name": name,
                    "base_url": base_url,
                    "api_key": str(api_key or "").strip(),
                }
                plist.append(item)
            try:
                if self.config_path is None or not self.config_path.is_file():
                    self._send(500, {"ok": False, "error": "未找到配置文件，无法保存供应商"})
                    return
                persist_sections(self.config_path, self.profile, {"providers": plist})
            except (OSError, ConfigError, json.JSONDecodeError) as ex:
                self._send(500, {"ok": False, "error": f"写入配置文件失败: {ex}"})
                return
            cfg["providers"] = plist
            self._send(200, {"ok": True, "provider": mask_provider(item), **providers_view(cfg)})
            return
        if len(parts) == 2 and parts[0] == "providers" and parts[1] == "test":
            body = self._read_json_body()
            if body is None:
                return
            cfg = self.engine.cfg
            pid = str(body.get("id") or "").strip()
            existing = provider_lib.find_provider(cfg, pid) if pid else None
            if pid and existing is None:
                self._send(404, {"ok": False, "error": "供应商不存在"})
                return
            candidate = dict(existing or {})
            if str(body.get("base_url") or "").strip():
                candidate["base_url"] = str(body.get("base_url") or "").strip()
            key_in = body.get("api_key")
            if isinstance(key_in, str) and key_in.strip():
                candidate["api_key"] = key_in.strip()
            if str(body.get("name") or "").strip():
                candidate["name"] = str(body.get("name") or "").strip()
            if not str(candidate.get("base_url") or "").strip():
                self._send(400, {"ok": False, "error": "请填写接口地址"})
                return
            try:
                result = provider_lib.test_provider(candidate, timeout=15)
            except provider_lib.ProviderError as ex:
                self._send(200, {"ok": False, "error": str(ex)})
                return
            self._send(200, {"ok": True, **result})
            return
        if len(parts) == 2 and parts[0] == "providers" and parts[1] == "delete":
            body = self._read_json_body()
            if body is None:
                return
            pid = str(body.get("id") or "").strip()
            if not pid:
                self._send(400, {"ok": False, "error": "缺少供应商 id"})
                return
            cfg = self.engine.cfg
            plist = [dict(p) for p in provider_lib.providers(cfg) if str(p.get("id") or "") != pid]
            raw_roles = cfg.get("roles") or {}
            roles: dict[str, dict[str, str]] = {}
            for role in provider_lib.ROLES:
                r = raw_roles.get(role) or {}
                rp = str(r.get("provider") or "")
                rm = str(r.get("model") or "")
                if rp == pid:
                    rp, rm = "", ""
                roles[role] = {"provider": rp, "model": rm}
            try:
                if self.config_path is None or not self.config_path.is_file():
                    self._send(500, {"ok": False, "error": "未找到配置文件，无法删除供应商"})
                    return
                persist_sections(self.config_path, self.profile, {"providers": plist, "roles": roles})
            except (OSError, ConfigError, json.JSONDecodeError) as ex:
                self._send(500, {"ok": False, "error": f"写入配置文件失败: {ex}"})
                return
            cfg["providers"] = plist
            cfg["roles"] = roles
            self._send(200, {"ok": True, **providers_view(cfg)})
            return
        if len(parts) == 2 and parts[0] == "scan" and parts[1] == "submit":
            if not self._check_api_key():
                return
            try:
                token = self._request_token()
            except ValueError:
                return
            body = self._read_json_body(max_bytes=MAX_SCAN_SUBMIT_MB * 1024 * 1024)
            if body is None:
                return
            try:
                files = scanlib.validate_submit_files(body.get("files"), self.engine.cfg)
            except scanlib.ScanError as ex:
                self._send(400, {"ok": False, "error": str(ex)})
                return
            # 可选 batch 字段：客户端扫描生成主任务（老客户端不带 → None 不套壳）
            batch_id = body.get("batch_id") or None
            batch_label = body.get("batch_label") or None
            fingerprint = hashlib.sha256(json.dumps(
                {"files": [str(p) for p in files], "batch_id": batch_id, "batch_label": batch_label},
                sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            def create() -> dict[str, Any]:
                job = self.engine.submit(
                    files, source_kind="local", label=f"文件夹扫描 · {len(files)} 项",
                    batch_id=batch_id, batch_label=batch_label,
                )
                return {"ok": True, "job_id": job.id, "files": len(files)}
            self._admit(token, fingerprint, create)
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "retry":
            if self.engine.job_by_id(parts[1]) is None:
                self._send(404, {"ok": False, "error": "job not found（任务不存在或已过期）"})
                return
            job = self.engine.retry_job(parts[1])
            if job is None:
                self._send(409, {"ok": False, "error": "no retryable file（无跳过或失败的文件可重试，或任务已过期）"})
            else:
                self._send(201, {"ok": True, "job_id": job.id})
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
            if self.engine.job_by_id(parts[1]) is None:
                self._send(404, {"ok": False, "error": "job not found（任务不存在或已过期）"})
                return
            status = self.engine.cancel_job(parts[1])
            if status == "finished":
                self._send(409, {"ok": False, "error": "任务已结束，无需取消"})
            else:
                self._send(200, {"ok": True, "job_id": parts[1], "status": status})
            return
        if len(parts) == 2 and parts[0] == "jobs" and parts[1] in ("pause", "resume"):
            changed = self.engine.pause_queue() if parts[1] == "pause" else self.engine.resume_queue()
            self._send(200, {"ok": True, "paused": self.engine.paused, "changed": changed})
            return
        if len(parts) == 2 and parts[0] == "jobs" and parts[1] == "cleanup":
            # 清本引擎终态任务（客户端「清理已完成」fan-out；与 /jobs 操作同敏感级）
            removed = self.engine.cleanup_finished()
            self._send(200, {"ok": True, "removed": removed})
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] in ("pause", "resume"):
            if self.engine.job_by_id(parts[1]) is None:
                self._send(404, {"ok": False, "error": "job not found（任务不存在或已过期）"})
                return
            status = self.engine.pause_job(parts[1]) if parts[2] == "pause" else self.engine.resume_job(parts[1])
            if status is None:
                self._send(404, {"ok": False, "error": "job not found（任务不存在或已过期）"})
            elif status == "finished":
                self._send(409, {"ok": False, "error": "任务已结束，无需操作"})
            elif status == "running":
                self._send(409, {"ok": False, "error": "任务运行中（仅排队任务可挂起，运行中请用取消）"})
            elif status == "not_paused":
                self._send(409, {"ok": False, "error": "任务未在挂起状态"})
            else:
                self._send(200, {"ok": True, "job_id": parts[1], "status": status})
            return
        if len(parts) == 4 and parts[0] == "jobs" and parts[1] == "batch" and parts[3] in ("pause", "resume", "cancel"):
            # 批次（主任务）级操作：与 /jobs 操作同敏感级（无鉴权、仅内网）。
            # 该 serve 未持有该 batch 任务也照记标记（后续派发/重启仍生效）→ 恒 200。
            bid = parts[2]
            if parts[3] == "cancel":
                self._send(200, {"ok": True, "batch_id": bid, **self.engine.batch_cancel(bid)})
            else:
                changed = self.engine.batch_pause(bid) if parts[3] == "pause" else self.engine.batch_resume(bid)
                self._send(200, {"ok": True, "batch_id": bid, "changed": changed,
                                 "paused": bid in self.engine.batch_paused_ids})
            return

        if len(parts) == 2 and parts[0] == "upload" and parts[1] == "submit":
            # 先问后传命中路径：无 body，直接以已缓存音轨建任务
            try:
                token = self._request_token()
            except ValueError:
                return
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            sha1 = str((q.get("sha1") or [""])[0]).lower()
            if not _SHA1_RE.match(sha1):
                self._send(400, {"ok": False, "error": "sha1 参数缺失或非法（需 40 位十六进制）"})
                return
            ext = _clean_ext((q.get("ext") or [None])[0])
            if not _EXT_RE.match(ext):
                self._send(400, {"ok": False, "error": "ext 参数非法"})
                return
            p = cache_path(self.inbox_dir, sha1, ext)
            if not p.is_file():
                self._send(409, {"ok": False, "error": "not-cached"})
                return
            source_name = urllib.parse.unquote(self.headers.get("X-Source-Name") or "") or (q.get("source") or ["remote"])[0]
            batch_id = (q.get("batch_id") or [None])[0]
            batch_label = (q.get("batch_label") or [None])[0]
            fingerprint = hashlib.sha256(json.dumps(
                {"sha1": sha1, "ext": ext, "name": source_name, "batch_id": batch_id,
                 "batch_label": batch_label}, sort_keys=True).encode()).hexdigest()
            def create() -> dict[str, Any]:
                job = self.engine.submit_remote_files([p], source_name=source_name,
                                                      batch_id=batch_id, batch_label=batch_label)
                return {"ok": True, "job_id": job.id, "file": p.name, "sha1": sha1, "cached": True}
            self._admit(token, fingerprint, create)
            return
        self._send(404, {"ok": False, "error": "not found"})

    # -- PUT /upload ------------------------------------------------------
    def do_PUT(self) -> None:
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 1 and parts[0] == "roles":
            body = self._read_json_body()
            if body is None:
                return
            incoming = body.get("roles")
            if not isinstance(incoming, dict):
                self._send(400, {"ok": False, "error": "roles 必须是对象"})
                return
            cfg = self.engine.cfg
            existing = cfg.get("roles") or {}
            merged: dict[str, dict[str, str]] = {}
            for role in provider_lib.ROLES:
                src = incoming.get(role, existing.get(role) or {})
                if not isinstance(src, dict):
                    self._send(400, {"ok": False, "error": f"{role} 格式不正确"})
                    return
                rp = str(src.get("provider") or "").strip()
                rm = str(src.get("model") or "").strip()
                if len(rm) > 200:
                    self._send(400, {"ok": False, "error": "模型名过长（≤200 字符）"})
                    return
                if rp and provider_lib.find_provider(cfg, rp) is None:
                    self._send(400, {"ok": False, "error": f"供应商不存在: {rp}"})
                    return
                merged[role] = {"provider": rp, "model": rm}
            try:
                if self.config_path is None or not self.config_path.is_file():
                    self._send(500, {"ok": False, "error": "未找到配置文件，无法保存用途"})
                    return
                persist_sections(self.config_path, self.profile, {"roles": merged})
            except (OSError, ConfigError, json.JSONDecodeError) as ex:
                self._send(500, {"ok": False, "error": f"写入配置文件失败: {ex}"})
                return
            cfg["roles"] = merged
            self._send(200, {"ok": True, "roles": merged})
            return
        if len(parts) == 1 and parts[0] == "config":
            if not self._check_api_key():
                return
            body = self._read_json_body()
            if body is None:
                return
            values = body.get("values")
            if values is None:
                self._send(400, {"ok": False, "error": "缺少 values 字段"})
                return
            try:
                updates = validate_config_updates(values)
            except ConfigError as ex:
                self._send(400, {"ok": False, "error": str(ex)})
                return
            if updates:
                if self.config_path is None or not self.config_path.is_file():
                    self._send(500, {"ok": False, "error": "未找到配置文件，无法持久化"})
                    return
                try:
                    persist_config_updates(self.config_path, self.profile, updates)
                except (OSError, ConfigError, json.JSONDecodeError) as ex:
                    self._send(500, {"ok": False, "error": f"写入配置文件失败: {ex}"})
                    return
                apply_config_updates(self.engine.cfg, updates)
            if updates:
                self.metrics.inc_config_changes(len(updates))
            self._send(
                200,
                {"ok": True, "updated": [f"{s}.{k}" for s, k, _ in updates]},
            )
            return
        if not self.path.startswith("/upload"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            token = self._request_token()
        except ValueError:
            return
        q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_UPLOAD_MB * 1024 * 1024:
            self._send(400, {"ok": False, "error": f"bad body size (max {MAX_UPLOAD_MB}MB)"})
            return
        ext = _clean_ext((q.get("ext") or [None])[0])
        if not _EXT_RE.match(ext):
            self._send(400, {"ok": False, "error": "ext 参数非法"})
            return
        declared_sha1 = str((q.get("sha1") or [""])[0]).lower() or None
        if declared_sha1 is not None and not _SHA1_RE.match(declared_sha1):
            self._send(400, {"ok": False, "error": "sha1 参数非法（需 40 位十六进制）"})
            return
        source_name = (
            urllib.parse.unquote(self.headers.get("X-Source-Name") or "")
            or (q.get("source") or ["remote"])[0]
        )
        batch_id = (q.get("batch_id") or [None])[0]
        batch_label = (q.get("batch_label") or [None])[0]
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        # 流式落盘边算 sha1（不整包驻留内存）；内容寻址存储，同内容去重复用。
        # 点前缀临时文件：崩溃残留也会被 retention 清理（ext 命中 CACHE_EXTS）。
        tmp = self.inbox_dir / (
            f".upload.{os.getpid()}.{threading.get_ident()}.{int(time.time() * 1e6)}.{ext}"
        )
        digest = hashlib.sha1()
        try:
            remaining = length
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(UPLOAD_CHUNK, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
        except OSError as ex:
            tmp.unlink(missing_ok=True)
            self._send(500, {"ok": False, "error": f"写入失败: {ex}"})
            return
        hexd = digest.hexdigest()
        if declared_sha1 is not None and hexd != declared_sha1:
            tmp.unlink(missing_ok=True)
            self._send(400, {"ok": False, "error": "sha1 不匹配（声明值与实际内容不符）"})
            return
        final = cache_path(self.inbox_dir, hexd, ext)
        if final.is_file():
            # 同内容已在缓存（重复提交/并发同名上传）：复用现有文件
            tmp.unlink(missing_ok=True)
        else:
            try:
                os.replace(tmp, final)
            except OSError as ex:
                tmp.unlink(missing_ok=True)
                self._send(500, {"ok": False, "error": f"落盘失败: {ex}"})
                return
        self.metrics.add_upload_bytes(final.stat().st_size)
        fingerprint = hashlib.sha256(json.dumps(
            {"sha1": hexd, "ext": ext, "name": source_name, "batch_id": batch_id,
             "batch_label": batch_label}, sort_keys=True).encode()).hexdigest()
        def create() -> dict[str, Any]:
            job = self.engine.submit_remote_files([final], source_name=source_name,
                                                  batch_id=batch_id, batch_label=batch_label)
            return {"ok": True, "job_id": job.id, "file": final.name, "sha1": hexd}
        self._admit(token, fingerprint, create)


class ProgressHTTP:
    def __init__(
        self,
        engine: "Engine",
        host: str = "0.0.0.0",
        port: int = 8300,
        profile: str = "",
        inbox_dir: Optional[Path] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self.engine = engine
        self.profile = profile
        self.inbox_dir = inbox_dir or (Path.home() / ".jav_scribe" / "inbox")
        self.config_path = config_path
        self.metrics = metricslib.MetricsRegistry()
        self.live = metricslib.LiveSampler(engine)
        h = type("ProgressHandler", (_Handler,), {})
        h.engine = engine
        h.profile = profile
        h.inbox_dir = self.inbox_dir
        h.config_path = config_path
        h.metrics = self.metrics
        h.live = self.live
        # 路径跟随任务历史数据目录；自定义 inbox 时独立保存在 inbox 父目录。
        jobs_path = getattr(engine, "_jobs_path", None)
        index_dir = Path(jobs_path).parent if jobs_path else self.inbox_dir.parent
        h.request_index = RequestIndex(index_dir / "requests.json")
        self.server = ThreadingHTTPServer((host, port), h)
        self.thread: threading.Thread | None = None
        self.host, self.port = host, port

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.engine.log(f"[progress] HTTP 服务已启动 http://{self.host}:{self.port} (health/jobs/upload/config)")
        # inbox 缓存清理（音轨/字幕，storage.retention_days 热调；见 core/retention.py）
        self.retention_thread = threading.Thread(
            target=retentionlib.retention_loop,
            args=(self.engine, self.inbox_dir),
            daemon=True,
        )
        self.retention_thread.start()
        self.live.start()

    def stop(self) -> None:
        self.live.stop()
        self.server.shutdown()
        self.server.server_close()
