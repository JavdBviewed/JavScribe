"""MOSS 识别流水线：分块、缓存复用、时间轴偏移、取消（用假引擎，不需要 GPU）。"""
from __future__ import annotations

import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss import asr as asr_mod  # noqa: E402
from jav_scribe.core.moss.cache import MossCache  # noqa: E402
from jav_scribe.core.moss.errors import JobCancelledError  # noqa: E402


class _FakeOut:
    loop_detected = False
    truncated_at_cap = False

    def __init__(self, text: str) -> None:
        self.text = text


class _FakeEngine:
    instances = 0
    transcribe_calls = 0

    def __init__(self, **kwargs) -> None:
        _FakeEngine.instances += 1

    def transcribe(self, pcm, prompt, *, max_new_tokens, cancel_check=None):
        _FakeEngine.transcribe_calls += 1
        return _FakeOut("[0.00][S01]テストです。[1.50]")

    def close(self) -> None:
        pass


def _write_silence_wav(path: Path, seconds: int = 65) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * (16000 * seconds))


def _cfg(tmp_path: Path) -> dict:
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "libllama.so").write_bytes(b"x")
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    mmproj = tmp_path / "mm.gguf"
    mmproj.write_bytes(b"x")
    return {
        "moss": {
            "runtime_dir": str(rt), "model_path": str(model), "mmproj_path": str(mmproj),
            "prompt": "", "hotwords": "", "chunk_target_s": 30, "n_ctx": 4096,
            "gpu_device": 0, "max_new_tokens": 0,
        }
    }


def test_transcribe_chunks_cache_and_offsets(tmp_path, monkeypatch):
    _FakeEngine.instances = 0
    _FakeEngine.transcribe_calls = 0
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 65)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    monkeypatch.setattr(asr_mod, "MossGgmlEngine", _FakeEngine)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cache = MossCache(tmp_path / "cache.db")
    cfg = _cfg(tmp_path)
    progress: list[tuple[float, str]] = []
    res1 = asr_mod.transcribe_file(
        src, cfg, cache=cache, on_progress=lambda f, d: progress.append((f, d)),
    )
    assert len(res1["segments"]) >= 2
    starts = [s["start"] for s in res1["segments"]]
    assert max(starts) >= 30.0  # 第二块的时间轴已加上偏移
    calls_first = _FakeEngine.transcribe_calls
    assert calls_first >= 2
    # 第二次：全部命中缓存，不再调用模型
    res2 = asr_mod.transcribe_file(src, cfg, cache=cache)
    assert _FakeEngine.transcribe_calls == calls_first
    assert res2["segments"] == res1["segments"]
    assert progress and progress[-1][0] == 1.0
    cache.close()


def test_transcribe_cancel_raises(tmp_path, monkeypatch):
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 2)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    monkeypatch.setattr(asr_mod, "MossGgmlEngine", _FakeEngine)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    with pytest.raises(JobCancelledError):
        asr_mod.transcribe_file(src, _cfg(tmp_path), cancel_check=lambda: True)


def test_missing_paths_message(tmp_path):
    with pytest.raises(RuntimeError) as ei:
        asr_mod.transcribe_file(tmp_path / "a.mp4", {"moss": {}})
    assert "MOSS 未配置完整" in str(ei.value)


def _copy_wav(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
