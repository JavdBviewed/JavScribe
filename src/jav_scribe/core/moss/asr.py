"""MOSS 日语识别流水线：ffmpeg 解码 → 能量分块 → 分块推理（可缓存）→ 全局片段。

模型文件、llama.cpp 运行库都由服务端管理员放置，见 docs/models.md。
推理在进程内用 ctypes 驱动 llama.cpp（与 jav-sub 同一内核），因此不支持 CPU 回退。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from .. import providers as provider_lib
from .cache import MossCache
from .chunking import AudioChunkSpec, analyze_wav_energy, plan_chunk_cuts_detailed, plan_wav_chunk_specs
from .errors import JobCancelledError
from .ggml_engine import MossCancelledError, MossGgmlEngine
from .moss_spec import build_moss_prompt, compute_moss_max_new_tokens, parse_moss_transcript

ENGINE_VERSION = "moss-ggml-1"


def _cancelled(cancel_check: Optional[Callable[[], bool]]) -> bool:
    return bool(cancel_check is not None and cancel_check())


def _check_cancel(cancel_check: Optional[Callable[[], bool]]) -> None:
    if _cancelled(cancel_check):
        raise JobCancelledError("任务已取消")


def decode_to_wav(source: Path, out_wav: Path, *, cancel_check: Optional[Callable[[], bool]] = None,
                  log: Optional[Callable[[str], None]] = None) -> None:
    """任意音视频 → 16 kHz 单声道 16-bit PCM WAV。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg（MOSS 链路需要它解码音轨，请安装并加入 PATH）")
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
        log(f"[moss] 音频已解码: {out_wav.name}（{out_wav.stat().st_size / 1024 / 1024:.1f} MB）")


def _read_pcm16(wav_path: Path, start_frame: int, end_frame: int) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1 or wf.getframerate() != 16000:
            raise RuntimeError("MOSS 需要 16 kHz 单声道 16-bit WAV")
        wf.setpos(max(0, int(start_frame)))
        raw = wf.readframes(max(0, int(end_frame) - int(start_frame)))
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _file_stamp(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
        return {"path": str(path.resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    except OSError:
        return {"path": str(path), "size": 0, "mtime_ns": 0}


def compute_asr_signature(cfg: dict[str, Any], *, prompt: str, hotwords: str, chunk_target_s: float,
                          max_new_tokens: int) -> str:
    """缓存签名：模型/投影文件、运行库、提示词、热词与分块参数都算进去。"""
    moss = cfg.get("moss") or {}
    payload = {
        "v": ENGINE_VERSION,
        "model": _file_stamp(Path(str(moss.get("model_path") or ""))),
        "mmproj": _file_stamp(Path(str(moss.get("mmproj_path") or ""))),
        "runtime_dir": str(moss.get("runtime_dir") or ""),
        "prompt": prompt,
        "hotwords": hotwords,
        "chunk_target_s": float(chunk_target_s),
        "max_new_tokens": int(max_new_tokens),
        "n_ctx": int(moss.get("n_ctx") or 8192),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _resolve_paths(cfg: dict[str, Any]) -> tuple[Path, Path, Path]:
    moss = cfg.get("moss") or {}
    runtime_dir = Path(str(moss.get("runtime_dir") or "")).expanduser()
    model_path = Path(str(moss.get("model_path") or "")).expanduser()
    mmproj_path = Path(str(moss.get("mmproj_path") or "")).expanduser()
    missing = []
    if not str(moss.get("runtime_dir") or "").strip() or not runtime_dir.is_dir():
        missing.append("moss.runtime_dir（llama.cpp 运行库目录）")
    if not str(moss.get("model_path") or "").strip() or not model_path.is_file():
        missing.append("moss.model_path（MOSS GGUF 主模型）")
    if not str(moss.get("mmproj_path") or "").strip() or not mmproj_path.is_file():
        missing.append("moss.mmproj_path（MOSS 音频投影）")
    if missing:
        raise RuntimeError("MOSS 未配置完整：" + "；".join(missing))
    return runtime_dir, model_path, mmproj_path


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


def _provider_asr_signature(binding: "provider_lib.RoleBinding", *, language: str, prompt: str,
                            chunk_target_s: float) -> str:
    payload = {
        "v": "provider-asr-1",
        "provider": binding.provider_id,
        "base_url": provider_lib.api_root(binding.base_url),
        "model": binding.model,
        "language": language,
        "prompt": prompt,
        "chunk_target_s": float(chunk_target_s),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _transcribe_provider(
    source: Path,
    cfg: dict[str, Any],
    binding: "provider_lib.RoleBinding",
    *,
    cache: Optional[MossCache] = None,
    log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """走 OpenAI 兼容的转写接口：本地解码 → 按停顿分块 → 逐块上传 → 拼回时间轴。"""
    logf = log or (lambda _s: None)
    tc = cfg.get("transcribe") or {}
    chunk_target = float(tc.get("chunk_target_s") or 180)
    chunk_target = max(30.0, min(600.0, chunk_target))
    language = str(tc.get("language") or "ja").strip() or "ja"
    prompt = str(tc.get("prompt") or "").strip()
    timeout = float((cfg.get("translate") or {}).get("timeout_s") or 300)
    signature = _provider_asr_signature(binding, language=language, prompt=prompt, chunk_target_s=chunk_target)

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
        logf(f"[asr] 时长 {duration_s:.1f}s，分 {len(specs)} 块发给 {binding.provider_name or binding.provider_id} / {binding.model}")

        all_segments: list[dict[str, Any]] = []
        total = len(specs)
        for pos, spec in enumerate(specs, 1):
            _check_cancel(cancel_check)
            if on_progress:
                on_progress(spec.start_s / max(1.0, duration_s), f"转写中 {spec.start_s:.0f}s / {duration_s:.0f}s")
            cached = cache.asr_get(signature, spec.pcm_sha256) if cache is not None else None
            if cached is not None:
                local_segments = cached
                logf(f"[asr] 分块 {pos}/{total} 命中缓存（{spec.start_s:.0f}s~{spec.end_s:.0f}s）")
            else:
                chunk = _wav_chunk_bytes(wav_path, int(spec.start_frame or 0), int(spec.end_frame or 0))
                local_segments = provider_lib.transcribe_audio(
                    binding, chunk,
                    filename=f"chunk-{pos:03d}.wav", language=language, prompt=prompt, timeout=timeout,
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
            on_progress(1.0, "转写完成")
        return {"segments": all_segments, "duration_s": duration_s}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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

    配置了「转写」供应商时走 OpenAI 兼容接口；否则沿用旧的本地 MOSS 内核。
    """
    logf = log or (lambda _s: None)
    binding = provider_lib.resolve_role(cfg, provider_lib.ROLE_TRANSCRIPTION)
    if binding is not None:
        return _transcribe_provider(
            source, cfg, binding, cache=cache, log=logf,
            cancel_check=cancel_check, on_progress=on_progress,
        )
    moss = cfg.get("moss") or {}
    runtime_dir, model_path, mmproj_path = _resolve_paths(cfg)
    prompt_override = str(moss.get("prompt") or "")
    hotwords = str(moss.get("hotwords") or "")
    prompt = build_moss_prompt(prompt_override, hotwords)
    chunk_target = float(moss.get("chunk_target_s") or 180)
    chunk_target = max(30.0, min(600.0, chunk_target))
    explicit_cap = int(moss.get("max_new_tokens") or 0) or None
    gpu_device = int(moss.get("gpu_device") or 0)
    n_ctx = int(moss.get("n_ctx") or 8192)
    signature = compute_asr_signature(
        cfg, prompt=prompt, hotwords=hotwords, chunk_target_s=chunk_target,
        max_new_tokens=int(explicit_cap or 0),
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="javscribe-moss-"))
    wav_path = tmp_dir / "audio16k.wav"
    engine: Optional[MossGgmlEngine] = None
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
        logf(f"[moss] 时长 {duration_s:.1f}s，分 {len(specs)} 块识别（目标上限 {chunk_target:.0f}s）")

        all_segments: list[dict[str, Any]] = []
        total = len(specs)
        for pos, spec in enumerate(specs, 1):
            _check_cancel(cancel_check)
            if on_progress:
                on_progress(spec.start_s / max(1.0, duration_s), f"识别中 {spec.start_s:.0f}s / {duration_s:.0f}s")

            cached = cache.asr_get(signature, spec.pcm_sha256) if cache is not None else None
            if cached is not None:
                local_segments = cached
                logf(f"[moss] 分块 {pos}/{total} 命中缓存（{spec.start_s:.0f}s~{spec.end_s:.0f}s）")
            else:
                if engine is None:
                    if on_progress:
                        on_progress(spec.start_s / max(1.0, duration_s), "模型加载中")
                    engine = MossGgmlEngine(
                        runtime_dir=runtime_dir, model_path=model_path, mmproj_path=mmproj_path,
                        n_ctx=n_ctx, gpu_device_index=gpu_device,
                    )
                pcm = _read_pcm16(wav_path, int(spec.start_frame or 0), int(spec.end_frame or 0))
                local_segments, degraded = _transcribe_pcm(
                    engine, pcm, spec.duration_s, prompt, explicit_cap, cancel_check, depth=0,
                )
                if not degraded and cache is not None and local_segments is not None:
                    cache.asr_put(signature, spec.pcm_sha256, local_segments)
                logf(f"[moss] 分块 {pos}/{total} 完成（{spec.start_s:.0f}s~{spec.end_s:.0f}s，{len(local_segments)} 段）")
            for seg in local_segments:
                all_segments.append({
                    "start": round(float(seg["start"]) + spec.start_s, 4),
                    "end": round(float(seg["end"]) + spec.start_s, 4),
                    "speaker": str(seg.get("speaker") or ""),
                    "text": str(seg.get("text") or ""),
                })
        all_segments.sort(key=lambda s: (s["start"], s["end"]))
        if on_progress:
            on_progress(1.0, "识别完成")
        return {"segments": all_segments, "duration_s": duration_s}
    except MossCancelledError as exc:
        raise JobCancelledError(str(exc)) from exc
    finally:
        if engine is not None:
            try:
                engine.close()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _transcribe_pcm(
    engine: MossGgmlEngine,
    pcm: np.ndarray,
    duration_s: float,
    prompt: str,
    explicit_cap: Optional[int],
    cancel_check: Optional[Callable[[], bool]],
    *,
    depth: int,
) -> tuple[list[dict[str, Any]], bool]:
    """识别一块 PCM；遇到循环/截断时二分重试（最多两层），返回 (片段, 是否降级)。"""
    max_tokens = compute_moss_max_new_tokens(duration_s, explicit_cap=explicit_cap)
    out = engine.transcribe(
        pcm, prompt, max_new_tokens=max_tokens,
        cancel_check=(lambda: _cancelled(cancel_check)),
    )
    segments = parse_moss_transcript(out.text, duration_s=duration_s)
    degraded = bool(getattr(out, "loop_detected", False) or getattr(out, "truncated_at_cap", False))
    if not degraded:
        return segments, False
    if depth >= 2 or duration_s < 20.0 or len(pcm) < 16000 * 10:
        return segments, True
    # 二分：按采样点切成两段，各自带时长重新识别，时间偏移拼接
    mid = len(pcm) // 2
    left_s = mid / 16000.0
    right_s = max(0.0, duration_s - left_s)
    left_segments, left_bad = _transcribe_pcm(
        engine, pcm[:mid], left_s, prompt, explicit_cap, cancel_check, depth=depth + 1,
    )
    right_segments, right_bad = _transcribe_pcm(
        engine, pcm[mid:], right_s, prompt, explicit_cap, cancel_check, depth=depth + 1,
    )
    for seg in right_segments:
        seg["start"] = round(float(seg["start"]) + left_s, 4)
        seg["end"] = round(float(seg["end"]) + left_s, 4)
    merged = sorted(left_segments + right_segments, key=lambda s: (s["start"], s["end"]))
    return merged, bool(left_bad or right_bad)
