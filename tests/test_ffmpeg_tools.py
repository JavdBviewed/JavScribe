"""ffmpeg / ffprobe 解析顺序 + 冻结核心日志路径（随包资源 / 环境变量优先）。

Run:  python3 tests/test_ffmpeg_tools.py
Covers:
  - JAVSCRIBE_FFMPEG → JAVSCRIBE_FFMPEG_DIR → PATH 的解析顺序（ffmpeg 与 ffprobe 同源）
  - JAVSCRIBE_FFMPEG 只写命令名时按 PATH 解析
  - 缺失时 asr 报错文案带上可操作指引
  - 冻结核心日志路径 JAVSCRIBE_SERVE_LOG 覆盖默认 ~/.jav_scribe/serve.log
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jav_scribe.core import ffmpeg_tools  # noqa: E402
from jav_scribe.core import subprobe  # noqa: E402
from jav_scribe.core.moss import asr as asr_mod  # noqa: E402


def _bin_name(tool: str) -> str:
    return f"{tool}.exe" if os.name == "nt" else tool


def _mkbin(directory: Path, tool: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    f = directory / _bin_name(tool)
    f.write_text("#!/bin/sh\n", encoding="utf-8")
    f.chmod(0o755)
    return f


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    """清空 JAVSCRIBE_FFMPEG* 并把 PATH 指向空目录，避免宿主环境影响解析结果。"""
    monkeypatch.delenv(ffmpeg_tools.FFMPEG_ENV, raising=False)
    monkeypatch.delenv(ffmpeg_tools.FFMPEG_DIR_ENV, raising=False)
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    return tmp_path


def test_resolve_priority_env_bin_then_dir_then_path(isolated_env, monkeypatch):
    tmp = isolated_env
    env_bin_dir = tmp / "env-bin"
    env_dir = tmp / "env-dir"
    path_dir = tmp / "path-dir"
    ff_env_bin = _mkbin(env_bin_dir, "ffmpeg")
    ff_env_dir = _mkbin(env_dir, "ffmpeg")
    ff_path = _mkbin(path_dir, "ffmpeg")
    fp_env_bin = _mkbin(env_bin_dir, "ffprobe")
    fp_env_dir = _mkbin(env_dir, "ffprobe")
    fp_path = _mkbin(path_dir, "ffprobe")
    monkeypatch.setenv("PATH", str(path_dir))

    # 全部存在：JAVSCRIBE_FFMPEG 优先（ffprobe 取同目录）
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_ENV, str(ff_env_bin))
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_DIR_ENV, str(env_dir))
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff_env_bin)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp_env_bin)

    # JAVSCRIBE_FFMPEG 同目录没有 ffprobe → 退到 JAVSCRIBE_FFMPEG_DIR
    fp_env_bin.unlink()
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff_env_bin)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp_env_dir)

    # 只有 JAVSCRIBE_FFMPEG_DIR → 目录里的 ffmpeg/ffprobe
    monkeypatch.delenv(ffmpeg_tools.FFMPEG_ENV)
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff_env_dir)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp_env_dir)

    # 都没有 → PATH
    monkeypatch.delenv(ffmpeg_tools.FFMPEG_DIR_ENV)
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff_path)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp_path)


def test_resolve_bare_command_name_in_env(isolated_env, monkeypatch):
    tmp = isolated_env
    path_dir = tmp / "path-dir"
    ff_path = _mkbin(path_dir, "ffmpeg")
    fp_path = _mkbin(path_dir, "ffprobe")
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_ENV, "ffmpeg")
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff_path)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp_path)


def test_resolve_falls_back_to_executable_dir(isolated_env, monkeypatch):
    """随包 resources/ 场景：核心 exe 旁的 ffmpeg/ffprobe（无环境变量、无 PATH）也能找到。"""
    tmp = isolated_env
    exe_dir = tmp / "bundle"
    ff = _mkbin(exe_dir, "ffmpeg")
    fp = _mkbin(exe_dir, "ffprobe")
    core = exe_dir / ("core.exe" if os.name == "nt" else "core")
    core.write_text("", encoding="utf-8")
    monkeypatch.setattr(ffmpeg_tools.sys, "executable", str(core))
    assert ffmpeg_tools.resolve_ffmpeg() == str(ff)
    assert ffmpeg_tools.resolve_ffprobe() == str(fp)


def test_resolve_missing_returns_none(isolated_env, monkeypatch):
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_ENV, str(isolated_env / "no-such-ffmpeg"))
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_DIR_ENV, str(isolated_env / "no-such-dir"))
    assert ffmpeg_tools.resolve_ffmpeg() is None
    assert ffmpeg_tools.resolve_ffprobe() is None


def test_subprobe_resolves_ffprobe_from_env_dir(isolated_env, monkeypatch):
    tmp = isolated_env
    env_dir = tmp / "tools"
    fake = _mkbin(env_dir, "ffprobe")
    monkeypatch.setenv(ffmpeg_tools.FFMPEG_DIR_ENV, str(env_dir))
    subprobe.reset_ffprobe_cache()
    try:
        assert subprobe._resolve_ffprobe() == str(fake)
    finally:
        subprobe.reset_ffprobe_cache()


def test_asr_missing_ffmpeg_error_mentions_env(isolated_env, monkeypatch, tmp_path):
    monkeypatch.setattr(asr_mod, "resolve_ffmpeg", lambda: None)
    with pytest.raises(RuntimeError) as ei:
        asr_mod.decode_to_wav(tmp_path / "a.mp4", tmp_path / "out.wav")
    assert "ffmpeg" in str(ei.value) and "JAVSCRIBE_FFMPEG" in str(ei.value)
    with pytest.raises(RuntimeError) as ei2:
        asr_mod.encode_chunk_bytes(b"RIFFxxxx", "flac")
    assert "transcribe.audio_format" in str(ei2.value)


def test_serve_launcher_log_path_env(tmp_path, monkeypatch):
    import serve_launcher

    custom = tmp_path / "core.log"
    monkeypatch.setenv(serve_launcher.SERVE_LOG_ENV, str(custom))
    assert serve_launcher.resolve_serve_log_path() == custom
    monkeypatch.delenv(serve_launcher.SERVE_LOG_ENV)
    assert serve_launcher.resolve_serve_log_path() == Path.home() / ".jav_scribe" / "serve.log"
