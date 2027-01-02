"""转写流水线（供应商版）：分块、缓存复用、时间轴偏移、取消（假转写接口，不需要模型）。"""
from __future__ import annotations

import sys
import shutil
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss import asr as asr_mod  # noqa: E402
from jav_scribe.core.moss.cache import MossCache  # noqa: E402
from jav_scribe.core.moss.errors import JobCancelledError  # noqa: E402


def _provider_cfg(tmp_path: Path) -> dict:
    return {
        "providers": [
            {"id": "p1", "name": "测试供应商", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"},
        ],
        "roles": {"transcription": {"provider": "p1", "model": "asr-model"}},
        "transcribe": {"chunk_target_s": 30, "language": "ja", "prompt": ""},
        "translate": {"timeout_s": 60},
    }


class _FakeTranscriber:
    calls = 0

    def __init__(self) -> None:
        self.seen_offsets: list[float] = []

    def __call__(self, binding, wav_bytes, *, filename="", content_type="", language="", prompt="", timeout=0):
        type(self).calls += 1
        assert wav_bytes[:4] == b"RIFF"
        assert binding.model == "asr-model"
        return [{"start": 0.0, "end": 1.5, "speaker": "S01", "text": f"テスト{type(self).calls}"}]


def _write_silence_wav(path: Path, seconds: int = 65) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * (16000 * seconds))


def _copy_wav(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())


def test_transcribe_chunks_cache_and_offsets(tmp_path, monkeypatch):
    _FakeTranscriber.calls = 0
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 65)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    fake = _FakeTranscriber()
    monkeypatch.setattr(asr_mod.provider_lib, "transcribe_audio", fake)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cache = MossCache(tmp_path / "cache.db")
    cfg = _provider_cfg(tmp_path)
    progress: list[tuple[float, str]] = []
    res1 = asr_mod.transcribe_file(
        src, cfg, cache=cache, on_progress=lambda f, d: progress.append((f, d)),
    )
    assert len(res1["segments"]) >= 2
    starts = [s["start"] for s in res1["segments"]]
    assert max(starts) >= 30.0  # 第二块的时间轴已加上偏移
    calls_first = _FakeTranscriber.calls
    assert calls_first >= 2
    # 第二次：全部命中缓存，不再调用转写接口
    res2 = asr_mod.transcribe_file(src, cfg, cache=cache)
    assert _FakeTranscriber.calls == calls_first
    assert res2["segments"] == res1["segments"]
    assert progress and progress[-1][0] == 1.0
    cache.close()


def test_transcribe_cancel_raises(tmp_path, monkeypatch):
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 2)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    with pytest.raises(JobCancelledError):
        asr_mod.transcribe_file(src, _provider_cfg(tmp_path), cancel_check=lambda: True)


def test_missing_transcription_role_message(tmp_path):
    with pytest.raises(RuntimeError) as ei:
        asr_mod.transcribe_file(tmp_path / "a.mp4", {"providers": [], "roles": {}})
    assert "未在「设置 → 模型」里配置转写供应商" in str(ei.value)
    assert "fail" not in str(ei.value)


_HAS_FFMPEG = bool(shutil.which("ffmpeg"))


@pytest.mark.skipif(not _HAS_FFMPEG, reason="需要 ffmpeg 转码")
@pytest.mark.parametrize("fmt,magic,ext,ctype", [
    ("flac", b"fLaC", "flac", "audio/flac"),
    ("mp3", b"ID3", "mp3", "audio/mpeg"),
    ("opus", b"OggS", "opus", "audio/ogg"),
])
def test_transcribe_non_wav_uploads_encoded_chunk(tmp_path, monkeypatch, fmt, magic, ext, ctype):
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 2)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    seen: list[tuple[bytes, str, str]] = []

    def fake(binding, audio_bytes, *, filename="", content_type="", language="", prompt="", timeout=0):
        seen.append((audio_bytes, filename, content_type))
        return [{"start": 0.0, "end": 1.0, "speaker": "", "text": "テスト"}]

    monkeypatch.setattr(asr_mod.provider_lib, "transcribe_audio", fake)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cfg = _provider_cfg(tmp_path)
    cfg["transcribe"]["audio_format"] = fmt
    res = asr_mod.transcribe_file(src, cfg)
    assert res["segments"]
    assert seen, "未调用转写接口"
    data, filename, content_type = seen[0]
    assert content_type == ctype
    assert filename.endswith("." + ext)
    if fmt == "mp3":
        assert data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    else:
        assert data[:4] == magic
    assert data[:4] != b"RIFF"


@pytest.mark.skipif(not _HAS_FFMPEG, reason="需要 ffmpeg 转码")
def test_audio_format_changes_cache_signature(tmp_path, monkeypatch):
    wav = tmp_path / "decoded.wav"
    _write_silence_wav(wav, 65)
    monkeypatch.setattr(asr_mod, "decode_to_wav", lambda source, out, **kw: _copy_wav(wav, out))
    calls: list[tuple[str, str]] = []

    def fake(binding, audio_bytes, *, filename="", content_type="", language="", prompt="", timeout=0):
        calls.append((filename, content_type))
        return [{"start": 0.0, "end": 1.5, "speaker": "S01", "text": "テスト"}]

    monkeypatch.setattr(asr_mod.provider_lib, "transcribe_audio", fake)
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    cache = MossCache(tmp_path / "cache.db")
    cfg = _provider_cfg(tmp_path)  # 默认 wav
    asr_mod.transcribe_file(src, cfg, cache=cache)
    calls_wav = len(calls)
    assert calls_wav >= 2
    assert all(fn.endswith(".wav") and ct == "audio/wav" for fn, ct in calls)
    cfg["transcribe"]["audio_format"] = "flac"
    asr_mod.transcribe_file(src, cfg, cache=cache)
    # 换格式后签名不同，不能复用 wav 分块缓存
    assert len(calls) > calls_wav
    assert all(fn.endswith(".flac") and ct == "audio/flac" for fn, ct in calls[calls_wav:])
    cache.close()


def test_missing_ffmpeg_keeps_wav_and_explains(tmp_path, monkeypatch):
    monkeypatch.setattr(asr_mod, "resolve_ffmpeg", lambda: None)
    assert asr_mod.encode_chunk_bytes(b"RIFFxxxx", "wav") == b"RIFFxxxx"
    with pytest.raises(RuntimeError) as ei:
        asr_mod.encode_chunk_bytes(b"RIFFxxxx", "flac")
    msg = str(ei.value)
    assert "ffmpeg" in msg
    assert "transcribe.audio_format" in msg
    assert "JAVSCRIBE_FFMPEG" in msg
    # 未知格式回落 wav（保持旧行为）
    assert asr_mod.resolve_audio_format("ogg") == "wav"
    assert asr_mod.resolve_audio_format(None) == "wav"
