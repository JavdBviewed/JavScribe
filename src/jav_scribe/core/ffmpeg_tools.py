"""ffmpeg / ffprobe 可执行文件解析（随包资源优先，其次系统 PATH）。

桌面端主进程拉起本地核心时会把随包 ffmpeg 的位置写进环境变量，核心在没有系统
ffmpeg 的干净机器上也能找到：

  1. JAVSCRIBE_FFMPEG      ffmpeg 可执行文件路径（ffprobe 取同目录）
  2. JAVSCRIBE_FFMPEG_DIR  ffmpeg 与 ffprobe 所在目录
  3. PATH

ffmpeg 与 ffprobe 都走本模块，避免各处各自 `shutil.which` 导致行为不一致。
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional

FFMPEG_ENV = "JAVSCRIBE_FFMPEG"
FFMPEG_DIR_ENV = "JAVSCRIBE_FFMPEG_DIR"


def _bin_name(tool: str) -> str:
    return f"{tool}.exe" if os.name == "nt" else tool


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _env_ffmpeg_path() -> Optional[str]:
    """JAVSCRIBE_FFMPEG 解析：既支持完整路径，也支持只写命令名（交给 PATH）。"""
    raw = os.environ.get(FFMPEG_ENV, "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if _is_file(p):
        return str(p)
    return shutil.which(raw)


def _env_dir_tool(tool: str) -> Optional[str]:
    raw = os.environ.get(FFMPEG_DIR_ENV, "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser() / _bin_name(tool)
    return str(p) if _is_file(p) else None


def _exe_dir_tool(tool: str) -> Optional[str]:
    """与当前可执行文件同目录（PyInstaller 冻结态 = 核心 exe 旁，即随包 resources/）。"""
    exe = getattr(sys, "executable", "") or ""
    if not exe:
        return None
    p = Path(exe).resolve().parent / _bin_name(tool)
    return str(p) if _is_file(p) else None


def resolve_ffmpeg() -> Optional[str]:
    """ffmpeg 路径：JAVSCRIBE_FFMPEG → JAVSCRIBE_FFMPEG_DIR → exe 同目录 → PATH。"""
    env_bin = _env_ffmpeg_path()
    if env_bin:
        return env_bin
    env_dir = _env_dir_tool("ffmpeg")
    if env_dir:
        return env_dir
    exe_dir = _exe_dir_tool("ffmpeg")
    if exe_dir:
        return exe_dir
    return shutil.which(_bin_name("ffmpeg"))


def resolve_ffprobe() -> Optional[str]:
    """ffprobe 路径：JAVSCRIBE_FFMPEG 同目录 → JAVSCRIBE_FFMPEG_DIR → exe 同目录 → PATH。"""
    env_bin = _env_ffmpeg_path()
    if env_bin:
        cand = Path(env_bin).with_name(_bin_name("ffprobe"))
        if _is_file(cand):
            return str(cand)
    env_dir = _env_dir_tool("ffprobe")
    if env_dir:
        return env_dir
    exe_dir = _exe_dir_tool("ffprobe")
    if exe_dir:
        return exe_dir
    return shutil.which(_bin_name("ffprobe"))
