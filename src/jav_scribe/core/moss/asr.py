"""日语识别流水线：ffmpeg 解码 → 能量分块 → 逐块调用转写供应商 → 全局片段。

转写模型通过「设置 → 模型」里配置的 OpenAI 兼容转写供应商调用
（见 core/providers.py）；本模块只负责本地解码、分块、缓存与时间轴拼接。
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Optional

from .. import providers as provider_lib
from ..ffmpeg_tools import resolve_ffmpeg
from .cache import MossCache
from .chunking import analyze_wav_energy, plan_chunk_cuts_detailed, plan_wav_chunk_specs
from .errors import JobCancelledError


def _cancelled(cancel_check: Optional[Callable[[], bool]]) -> bool:
    return bool(cancel_check is not None and cancel_check())


def _check_cancel(cancel_check: Optional[Callable[[], bool]]) -> None:
    if _cancelled(cancel_check):
        raise JobCancelledError("任务已取消")


def decode_to_wav(source: Path, out_wav: Path, *, cancel_check: Optional[Callable[[], bool]] = None,
                  log: Optional[Callable[[str], None]] = None) -> None:
    """任意音视频 → 16 kHz 单声道 16-bit PCM WAV。"""
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            "未找到 ffmpeg（需要它解码音轨）：请安装 ffmpeg 并加入 PATH，"
            "或通过 JAVSCRIBE_FFMPEG 指定可执行文件"
        )
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        while proc.poll() is None:
            if _cancelled(cancel_check):
                proc.kill()
                raise JobCancelledError("任务已取消")
            time.sleep(0.2)
        if proc.returncode != 0:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg 解码失败（退出码 {proc.returncode}）：{err[:400]}")
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
        if proc.stderr:
            proc.stderr.close()
    if not out_wav.is_file() or out_wav.stat().st_size <= 44:
        raise RuntimeError(f"音轨为空：{source.name}")
    if log:
        log(f"[asr] 音频已解码: {out_wav.name}（{out_wav.stat().st_size / 1024 / 1024:.1f} MB）")


def _wav_chunk_bytes(wav_path: Path, start_frame: int, end_frame: int) -> bytes:
    """从 16k 单声道 WAV 里切一段生成独立 WAV 字节流（给转写接口上传用）。"""
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1 or wf.getframerate() != 16000:
            raise RuntimeError("转写分块需要 16 kHz 单声道 16-bit WAV")
        wf.setpos(max(0, int(start_frame)))
        raw = wf.readframes(max(0, int(end_frame) - int(start_frame)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(raw)
    return buf.getvalue()


# 上传音频格式 → (文件名扩展名, multipart Content-Type)
_AUDIO_FORMATS: dict[str, tuple[str, str]] = {
    "wav": ("wav", "audio/wav"),
    "flac": ("flac", "audio/flac"),
    "mp3": ("mp3", "audio/mpeg"),
    "opus": ("opus", "audio/ogg"),
}


def resolve_audio_format(value: Any) -> str:
    """配置值 → 受支持的上传格式；未知/空值回落到 wav（保持旧行为）。"""
    fmt = str(value or "wav").strip().lower()
    return fmt if fmt in _AUDIO_FORMATS else "wav"


def encode_chunk_bytes(wav_bytes: bytes, audio_format: str) -> bytes:
    """把 16k 单声道 WAV 分块字节转成目标上传格式（wav 原样返回，其它走 ffmpeg）。"""
    fmt = resolve_audio_format(audio_format)
    if fmt == "wav":
        return wav_bytes
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            f"未找到 ffmpeg：上传音频格式 {fmt} 需要 ffmpeg 转码；"
            "请安装 ffmpeg 并加入 PATH、通过 JAVSCRIBE_FFMPEG 指定，"
            "或把 transcribe.audio_format 改回 wav"
        )
    if fmt == "flac":
        codec = ["-c:a", "flac", "-compression_level", "5", "-f", "flac"]
    elif fmt == "mp3":
        codec = ["-c:a", "libmp3lame", "-b:a", "64k", "-f", "mp3"]
    else:  # opus（Ogg 封装）
        codec = ["-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "audio", "-f", "ogg"]
    cmd = [
        ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "16000",
        *codec, "pipe:1",
    ]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as ex:
        raise RuntimeError(f"无法启动 ffmpeg 转码上传音频（{fmt}）：{ex}") from ex
    try:
        out, err = proc.communicate(wav_bytes)
    except Exception:
        proc.kill()
        raise
    if proc.returncode != 0:
        detail = (err or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg 转码上传音频失败（{fmt}，退出码 {proc.returncode}）：{detail[:400]}")
    if not out:
        raise RuntimeError(f"ffmpeg 转码上传音频为空（{fmt}）")
    return out


def _provider_asr_signature(binding: "provider_lib.RoleBinding", *, language: str, prompt: str,
                            chunk_target_s: float, audio_format: str) -> str:
    payload = {
        "v": "provider-asr-1",
        "provider": binding.provider_id,
        "base_url": provider_lib.api_root(binding.base_url),
        "model": binding.model,
        "language": language,
        "prompt": prompt,
        "chunk_target_s": float(chunk_target_s),
        # 上传格式参与签名：换格式后不复用旧格式的分块缓存
        "audio_format": audio_format,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def transcribe_file(
    source: Path,
    cfg: dict[str, Any],
    *,
    cache: Optional[MossCache] = None,
    log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """对一个音频/视频文件跑完整识别，返回 {segments, duration_s}。

    走「设置 → 模型」里配置的转写供应商（OpenAI 兼容 /audio/transcriptions）。
    """
    logf = log or (lambda _s: None)
    binding = provider_lib.resolve_role(cfg, provider_lib.ROLE_TRANSCRIPTION)
    if binding is None:
        raise RuntimeError("未在「设置 → 模型」里配置转写供应商（转写用途的供应商与模型）")
    tc = cfg.get("transcribe") or {}
    chunk_target = float(tc.get("chunk_target_s") or 180)
    chunk_target = max(30.0, min(600.0, chunk_target))
    audio_format = resolve_audio_format(tc.get("audio_format"))
    fmt_ext, fmt_content_type = _AUDIO_FORMATS[audio_format]
    language = str(tc.get("language") or "ja").strip() or "ja"
    prompt = str(tc.get("prompt") or "").strip()
    try:
        timeout = float((cfg.get("transcribe") or {}).get("timeout_s") or 300)
    except (TypeError, ValueError):
        timeout = 300.0
    timeout = max(5.0, min(3600.0, timeout))
    signature = _provider_asr_signature(
        binding, language=language, prompt=prompt, chunk_target_s=chunk_target, audio_format=audio_format,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="javscribe-asr-"))
    wav_path = tmp_dir / "audio16k.wav"
    try:
        if on_progress:
            on_progress(0.0, "音轨解码中")
        decode_to_wav(source, wav_path, cancel_check=cancel_check, log=logf)
        _check_cancel(cancel_check)

        profile = analyze_wav_energy(wav_path)
        duration_s = float(profile.duration_s)
        if duration_s <= 0:
            raise RuntimeError("音轨时长异常（0 秒）")
        spans = plan_chunk_cuts_detailed(
            profile.pause_runs, duration_s, max_s=chunk_target,
            rms=profile.rms, frame_s=profile.frame_s,
        )
        specs = plan_wav_chunk_specs(
            wav_path, [(s.start_s, s.end_s) for s in spans],
            cut_kinds=[s.cut_kind for s in spans],
        )
        if not specs:
            return {"segments": [], "duration_s": duration_s}
        logf(f"[asr] 时长 {duration_s:.1f}s，分 {len(specs)} 块发给 {binding.provider_name or binding.provider_id} / {binding.model}（上传格式 {audio_format}）")

        all_segments: list[dict[str, Any]] = []
        total = len(specs)
        for pos, spec in enumerate(specs, 1):
            _check_cancel(cancel_check)
            if on_progress:
                on_progress(spec.start_s / max(1.0, duration_s), f"转写日语 {spec.start_s:.0f}s / {duration_s:.0f}s")
            cached = cache.asr_get(signature, spec.pcm_sha256) if cache is not None else None
            if cached is not None:
                local_segments = cached
                logf(f"[asr] 分块 {pos}/{total} 命中缓存（{spec.start_s:.0f}s~{spec.end_s:.0f}s）")
            else:
                chunk_wav = _wav_chunk_bytes(wav_path, int(spec.start_frame or 0), int(spec.end_frame or 0))
                chunk = chunk_wav if audio_format == "wav" else encode_chunk_bytes(chunk_wav, audio_format)
                local_segments = provider_lib.transcribe_audio(
                    binding, chunk,
                    filename=f"chunk-{pos:03d}.{fmt_ext}", content_type=fmt_content_type,
                    language=language, prompt=prompt, timeout=timeout,
                )
                if cache is not None:
                    cache.asr_put(signature, spec.pcm_sha256, local_segments)
                logf(f"[asr] 分块 {pos}/{total} 完成（{spec.start_s:.0f}s~{spec.end_s:.0f}s，{len(local_segments)} 段）")
            for seg in local_segments:
                all_segments.append({
                    "start": round(float(seg["start"]) + spec.start_s, 4),
                    "end": round(float(seg["end"]) + spec.start_s, 4),
                    "speaker": str(seg.get("speaker") or ""),
                    "text": str(seg.get("text") or ""),
                })
        all_segments.sort(key=lambda s: (s["start"], s["end"]))
        if on_progress:
            on_progress(1.0, "日语转写完成")
        return {"segments": all_segments, "duration_s": duration_s}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
