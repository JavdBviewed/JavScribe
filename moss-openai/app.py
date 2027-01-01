"""OpenAI-compatible HTTP wrapper for MOSS-Transcribe-Diarize (Japanese ASR).

Endpoints:
  GET  /health
  GET  /v1/models
  POST /v1/audio/transcriptions  (multipart: file, model, response_format, language, prompt)

The actual inference is vendored from jav-sub (Apache-2.0) and uses llama.cpp
b12977 shared libraries (CUDA only) in-process. One engine instance is kept
warm between requests and accesses are serialized with a lock.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Optional

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from moss.chunking import analyze_wav_energy, plan_chunk_cuts_detailed, plan_wav_chunk_specs
from moss.ggml_engine import MossGgmlEngine
from moss.moss_spec import build_moss_prompt, compute_moss_max_new_tokens, parse_moss_transcript

logger = logging.getLogger("moss-openai")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())

RUNTIME_DIR = Path(os.environ.get("MOSS_RUNTIME_DIR", "/opt/llama.cpp"))
MODEL_PATH = Path(os.environ.get("MOSS_MODEL_PATH", "/models/MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf"))
MMPROJ_PATH = Path(
    os.environ.get("MOSS_MMPROJ_PATH", "/models/mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf")
)
MODEL_NAME = os.environ.get("MOSS_MODEL_NAME", "MOSS-Transcribe").strip() or "MOSS-Transcribe"
MODEL_ALIASES = [a.strip() for a in os.environ.get("MOSS_MODEL_ALIASES", "").split(",") if a.strip()]
CHUNK_TARGET_S = float(os.environ.get("MOSS_CHUNK_TARGET_S", "180"))
N_CTX = int(os.environ.get("MOSS_N_CTX", "8192"))
GPU_DEVICE = int(os.environ.get("MOSS_GPU_DEVICE", "0"))
MAX_NEW_TOKENS = int(os.environ.get("MOSS_MAX_NEW_TOKENS", "0") or "0")
HOTWORDS = os.environ.get("MOSS_HOTWORDS", "")
PROMPT_OVERRIDE = os.environ.get("MOSS_PROMPT", "")
API_KEY = os.environ.get("MOSS_API_KEY", "").strip()
PRELOAD = os.environ.get("MOSS_PRELOAD", "0").strip() == "1"
MAX_AUDIO_MB = int(os.environ.get("MOSS_MAX_AUDIO_MB", "200"))
FAKE = os.environ.get("MOSS_FAKE", "0").strip() == "1"  # smoke-test only: no model/GPU


def _missing_model_files() -> list[str]:
    missing: list[str] = []
    if not RUNTIME_DIR.is_dir():
        missing.append(f"runtime dir: {RUNTIME_DIR}")
    for label, path in (("model", MODEL_PATH), ("mmproj", MMPROJ_PATH)):
        if not path.is_file():
            missing.append(f"{label}: {path}")
    return missing


def decode_to_wav(source: Path, out_wav: Path) -> None:
    """Decode any audio/video to 16 kHz mono 16-bit PCM WAV using ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _, err = proc.communicate()
    except Exception:
        proc.kill()
        raise
    if proc.returncode != 0:
        detail = (err or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg decode failed ({proc.returncode}): {detail[:400]}")
    if not out_wav.is_file() or out_wav.stat().st_size <= 44:
        raise RuntimeError(f"empty audio: {source.name}")


def read_pcm16(wav_path: Path, start_frame: int, end_frame: int) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1 or wf.getframerate() != 16000:
            raise RuntimeError("MOSS requires 16 kHz mono 16-bit WAV")
        wf.setpos(max(0, int(start_frame)))
        raw = wf.readframes(max(0, int(end_frame) - int(start_frame)))
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe_pcm(
    engine: MossGgmlEngine,
    pcm: np.ndarray,
    duration_s: float,
    prompt: str,
    explicit_cap: Optional[int],
    *,
    depth: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Transcribe one PCM chunk; bisect once/twice when repetition/truncation is detected."""
    max_tokens = compute_moss_max_new_tokens(duration_s, explicit_cap=explicit_cap)
    out = engine.transcribe(pcm, prompt, max_new_tokens=max_tokens)
    segments = parse_moss_transcript(out.text, duration_s=duration_s)
    degraded = bool(getattr(out, "loop_detected", False) or getattr(out, "truncated_at_cap", False))
    if not degraded:
        return segments, False
    if depth >= 2 or duration_s < 20.0 or len(pcm) < 16000 * 10:
        return segments, True
    mid = len(pcm) // 2
    left_s = mid / 16000.0
    right_s = max(0.0, duration_s - left_s)
    left_segments, left_bad = transcribe_pcm(engine, pcm[:mid], left_s, prompt, explicit_cap, depth=depth + 1)
    right_segments, right_bad = transcribe_pcm(engine, pcm[mid:], right_s, prompt, explicit_cap, depth=depth + 1)
    for seg in right_segments:
        seg["start"] = round(float(seg["start"]) + left_s, 4)
        seg["end"] = round(float(seg["end"]) + left_s, 4)
    merged = sorted(left_segments + right_segments, key=lambda s: (s["start"], s["end"]))
    return merged, bool(left_bad or right_bad)


class MossRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engine: Optional[MossGgmlEngine] = None
        self._prompt = build_moss_prompt(PROMPT_OVERRIDE, HOTWORDS)

    @property
    def loaded(self) -> bool:
        return self._engine is not None

    def preload(self) -> None:
        with self._lock:
            self._ensure_engine()

    def _ensure_engine(self) -> MossGgmlEngine:
        if self._engine is None:
            missing = _missing_model_files()
            if missing:
                raise RuntimeError("MOSS model files missing: " + "; ".join(missing))
            logger.info("loading MOSS engine: model=%s mmproj=%s runtime=%s", MODEL_PATH, MMPROJ_PATH, RUNTIME_DIR)
            started = time.time()
            self._engine = MossGgmlEngine(
                runtime_dir=RUNTIME_DIR,
                model_path=MODEL_PATH,
                mmproj_path=MMPROJ_PATH,
                n_ctx=N_CTX,
                gpu_device_index=GPU_DEVICE,
            )
            logger.info("MOSS engine loaded in %.1fs", time.time() - started)
        return self._engine

    def transcribe_file(self, source: Path, prompt: Optional[str] = None) -> dict[str, Any]:
        use_prompt = prompt or self._prompt
        if FAKE:
            return {
                "duration_s": 1.0,
                "segments": [{"start": 0.0, "end": 1.0, "speaker": "S01", "text": "こんにちは"}],
            }
        with self._lock:
            engine = self._ensure_engine()
            tmp_dir = Path(tempfile.mkdtemp(prefix="moss-api-"))
            wav_path = tmp_dir / "audio16k.wav"
            try:
                decode_to_wav(source, wav_path)
                profile = analyze_wav_energy(wav_path)
                duration_s = float(profile.duration_s)
                if duration_s <= 0:
                    raise RuntimeError("audio duration is zero")
                spans = plan_chunk_cuts_detailed(
                    profile.pause_runs,
                    duration_s,
                    max_s=CHUNK_TARGET_S,
                    rms=profile.rms,
                    frame_s=profile.frame_s,
                )
                specs = plan_wav_chunk_specs(
                    wav_path,
                    [(s.start_s, s.end_s) for s in spans],
                    cut_kinds=[s.cut_kind for s in spans],
                )
                all_segments: list[dict[str, Any]] = []
                for spec in specs:
                    pcm = read_pcm16(wav_path, int(spec.start_frame or 0), int(spec.end_frame or 0))
                    local_segments, _ = transcribe_pcm(
                        engine, pcm, spec.duration_s, use_prompt, MAX_NEW_TOKENS or None,
                    )
                    for seg in local_segments:
                        all_segments.append({
                            "start": round(float(seg["start"]) + spec.start_s, 4),
                            "end": round(float(seg["end"]) + spec.start_s, 4),
                            "speaker": str(seg.get("speaker") or ""),
                            "text": str(seg.get("text") or ""),
                        })
                all_segments.sort(key=lambda s: (s["start"], s["end"]))
                return {"segments": all_segments, "duration_s": duration_s}
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)


runner = MossRunner()
app = FastAPI(title="MOSS OpenAI Gateway", version="0.1.0")


def _check_auth(request: Request) -> None:
    if not API_KEY:
        return
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        got = auth[7:].strip()
    else:
        got = request.headers.get("api-key", "").strip()
    if got != API_KEY:
        raise HTTPException(status_code=401, detail="Incorrect API key provided")


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    kind = "invalid_request_error" if exc.status_code < 500 else "server_error"
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"message": str(exc.detail), "type": kind, "code": exc.status_code}},
    )


@app.get("/health")
async def health() -> JSONResponse:
    missing = [] if FAKE else _missing_model_files()
    ok = not missing
    payload = {
        "ok": ok,
        "service": "moss-openai",
        "model": MODEL_NAME,
        "engine_loaded": runner.loaded,
        "fake": FAKE,
    }
    if missing:
        payload["error"] = "missing: " + "; ".join(missing)
    return JSONResponse(status_code=200 if ok else 503, content=payload)


@app.get("/v1/models")
async def list_models(request: Request) -> JSONResponse:
    _check_auth(request)
    ids: list[str] = []
    for mid in [MODEL_NAME, *MODEL_ALIASES]:
        if mid and mid not in ids:
            ids.append(mid)
    created = 0
    return JSONResponse({
        "object": "list",
        "data": [
            {"id": mid, "object": "model", "created": created, "owned_by": "moss-openai"}
            for mid in ids
        ],
    })


def _fmt_timestamp(seconds: float, sep: str = ",") -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _render_srt(segments: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for i, seg in enumerate(segments, 1):
        lines.extend([str(i), f"{_fmt_timestamp(seg['start'])} --> {_fmt_timestamp(seg['end'])}", seg["text"], ""])
    return "\n".join(lines)


def _render_vtt(segments: list[dict[str, Any]]) -> str:
    lines: list[str] = ["WEBVTT", ""]
    for seg in segments:
        lines.extend([f"{_fmt_timestamp(seg['start'], '.')} --> {_fmt_timestamp(seg['end'], '.')}", seg["text"], ""])
    return "\n".join(lines)


@app.post("/v1/audio/transcriptions")
async def audio_transcriptions(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(default=""),
    language: str = Form(default=""),
    prompt: str = Form(default=""),
    response_format: str = Form(default="json"),
    temperature: str = Form(default=""),
) -> Response:
    _check_auth(request)
    fmt = (response_format or "json").lower()

    # Request-level prompt is used as extra hotwords; empty falls back to service config.
    hotwords = HOTWORDS
    if prompt.strip():
        hotwords = (hotwords + " " + prompt.strip()).strip() if hotwords else prompt.strip()
    request_prompt = build_moss_prompt(PROMPT_OVERRIDE, hotwords) if hotwords else runner._prompt

    tmp_dir = Path(tempfile.mkdtemp(prefix="moss-upload-"))
    upload_path = tmp_dir / (Path(file.filename or "audio").name or "audio")
    total = 0
    limit = MAX_AUDIO_MB * 1024 * 1024
    try:
        with upload_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise HTTPException(status_code=413, detail=f"audio file exceeds {MAX_AUDIO_MB} MB")
                out.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="empty audio file")

        result = runner.transcribe_file(upload_path, prompt=request_prompt)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("transcription failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        await file.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    segments = result.get("segments") or []
    duration = float(result.get("duration_s") or 0.0)
    text = "".join(str(seg.get("text") or "") for seg in segments)

    if fmt == "text":
        return PlainTextResponse(text)
    if fmt == "srt":
        return PlainTextResponse(_render_srt(segments), media_type="text/plain")
    if fmt == "vtt":
        return PlainTextResponse(_render_vtt(segments), media_type="text/vtt")
    if fmt in ("verbose_json", "diarized_json"):
        out_segments = []
        for i, seg in enumerate(segments):
            out_segments.append({
                "id": i,
                "seek": 0,
                "start": float(seg["start"]),
                "end": float(seg["end"]),
                "text": str(seg["text"]),
                "speaker": str(seg.get("speaker") or ""),
                "tokens": [],
                "temperature": 0.0,
                "avg_logprob": 0.0,
                "compression_ratio": 1.0,
                "no_speech_prob": 0.0,
            })
        return JSONResponse({
            "task": "transcribe",
            "language": (language or "ja"),
            "duration": round(duration, 3),
            "text": text,
            "segments": out_segments,
        })
    return JSONResponse({"text": text})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))
