"""组件就绪自检（GET /ready）。

供客户端「设置」页一眼确认本地核心各组件是否就绪：
供应商用途（转写 / 翻译必填、校对可选）/ ffmpeg / 磁盘 / 监听目录 / 外网代理。

约定：
  - 全部为本地检查（配置项 / 命令探测），不做网络探测（供应商连通性在
    /providers/test 里按需验证，这里保持 /ready 毫秒级返回）。
  - 与 /health 同敏感级：无鉴权、仅内网（暴露路径，与 /jobs 同级）。

status 语义：
  ok   = 就绪
  warn = 可用但需注意（如磁盘偏紧、可选用途未配置）
  fail = 不就绪，任务必然跑不起来
  off  = 不适用（可选组件未启用）

required 项全部 ok 才算 ready=true。
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any, Optional

from ..constants import APP_VERSION, CONFIG_DIR_NAME
from . import providers as provider_lib
from .ffmpeg_tools import resolve_ffmpeg

# 磁盘告警线：字幕任务需要临时 WAV（2.5h 影片约 300MB）与缓存，低于 5GB 提醒
_DISK_WARN_GB = 5.0

# 代理凭据掩码：scheme://user:pass@host → scheme://***@host
_CRED_RE = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<cred>[^/@]+@)")


def _mask_proxy(url: str) -> str:
    return _CRED_RE.sub(lambda m: m.group("scheme") + "***@", url)


def _item(key: str, label: str, status: str, detail: str = "", *, required: bool = False) -> dict:
    return {"key": key, "label": label, "status": status, "detail": detail, "required": required}


def _data_root() -> Path:
    """配置/缓存数据目录（与 config/loader.py 的默认目录一致）。"""
    env = os.environ.get("JAVSCRIBE_DATA_DIR") or ""
    return Path(env).expanduser() if env else Path.home() / CONFIG_DIR_NAME


def _check_ffmpeg(cfg: dict[str, Any]) -> dict:
    exe = resolve_ffmpeg()
    if exe:
        return _item("ffmpeg", "ffmpeg", "ok", exe, required=True)
    return _item("ffmpeg", "ffmpeg", "fail",
                 "未找到 ffmpeg（已检查 JAVSCRIBE_FFMPEG、随包资源与 PATH）", required=True)


def _check_disk(cfg: dict[str, Any]) -> dict:
    root = _data_root()
    try:
        du = shutil.disk_usage(root)
    except OSError:
        return _item("disk", "磁盘空间（数据目录）", "warn", "无法读取磁盘占用")
    free_gb = du.free / 1024 ** 3
    total_gb = du.total / 1024 ** 3
    if free_gb < _DISK_WARN_GB:
        return _item("disk", "磁盘空间（数据目录）", "warn",
                     f"剩余 {free_gb:.1f} GB / 共 {total_gb:.0f} GB（建议 ≥ {_DISK_WARN_GB:.0f} GB）",
                     required=True)
    return _item("disk", "磁盘空间（数据目录）", "ok", f"剩余 {free_gb:.0f} GB / 共 {total_gb:.0f} GB", required=True)


def _check_watch(cfg: dict[str, Any]) -> dict:
    dirs = (cfg.get("watch") or {}).get("dirs") or []
    if not dirs:
        return _item("watch", "监听目录", "off", "未配置")
    missing = [str(d) for d in dirs if not Path(d).is_dir()]
    if missing:
        return _item("watch", "监听目录", "warn", "不存在：" + "、".join(missing))
    return _item("watch", "监听目录", "ok", "、".join(str(d) for d in dirs))


def _check_proxy() -> tuple[dict, Optional[str]]:
    """外网代理：JAV_PROXY 优先，其次标准 HTTPS/HTTP_PROXY。"""
    for var in ("JAV_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(var) or "").strip()
        if val:
            item = _item("proxy", "外网代理", "ok", _mask_proxy(val) + "（局域网/内网自动豁免）")
            return item, val
    return _item("proxy", "外网代理", "off", "直连（未配置代理）"), None


def _check_provider_roles(cfg: dict[str, Any]) -> list[dict]:
    """检查「设置 → 模型」里为各用途配置的供应商（不做网络探测）。"""
    items: list[dict] = []
    mode = str((cfg.get("subtitle") or {}).get("output_mode") or "zh").strip().lower()
    for role, label, required in (
        (provider_lib.ROLE_TRANSCRIPTION, "日语转写模型", True),
        (provider_lib.ROLE_TRANSLATION, "中文翻译模型", True),
    ):
        binding = provider_lib.resolve_role(cfg, role)
        # ja_only 只需要识别，不需要翻译
        need = required and not (role == provider_lib.ROLE_TRANSLATION and mode == "ja_only")
        if binding is None:
            items.append(_item(role, label, "fail" if need else "warn",
                               "未在「设置 → 模型」里为该用途指定供应商与模型", required=need))
        else:
            items.append(_item(role, label, "ok",
                               f"{binding.model} @ {binding.provider_name or binding.provider_id}（不探测连接）",
                               required=need))
    proof = provider_lib.resolve_role(cfg, provider_lib.ROLE_PROOFREAD)
    if proof is None:
        items.append(_item("proofread", "中文校对模型（可选）", "off", "未启用"))
    else:
        items.append(_item("proofread", "中文校对模型（可选）", "ok",
                           f"{proof.model} @ {proof.provider_name or proof.provider_id}（不探测连接）"))
    return items


def build_readiness_report(cfg: dict[str, Any]) -> dict[str, Any]:
    """汇总各组件状态。cfg = 活动 profile 段（与 /health 同口径）。"""
    proxy_item, proxy = _check_proxy()
    items = [
        *_check_provider_roles(cfg),
        _check_ffmpeg(cfg),
        _check_disk(cfg),
        _check_watch(cfg),
        proxy_item,
    ]
    ready = all(it["status"] == "ok" for it in items if it["required"])
    return {
        "ok": True,
        "ready": ready,
        "version": APP_VERSION,
        "device": "provider",
        "proxy": _mask_proxy(proxy) if proxy else None,
        "items": items,
    }
