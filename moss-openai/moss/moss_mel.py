# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""Pure-NumPy Whisper 80-bin log-mel frontend matching MOSS-Transcribe-Diarize.

Standalone module with zero framework dependencies beyond NumPy so it can be
reused both inside ``jav-sub`` and as an independent MOSS GGUF inference tool.
"""

from __future__ import annotations

import functools

import numpy as np

WHISPER_SAMPLE_RATE = 16000
WHISPER_N_FFT = 400
WHISPER_HOP_LENGTH = 160
WHISPER_N_MELS = 80
WHISPER_CHUNK_SECONDS = 30
WHISPER_N_SAMPLES = WHISPER_SAMPLE_RATE * WHISPER_CHUNK_SECONDS  # 480_000
WHISPER_NB_MAX_FRAMES = WHISPER_N_SAMPLES // WHISPER_HOP_LENGTH  # 3_000
WHISPER_ENCODER_STRIDE = 2
MOSS_AUDIO_MERGE_SIZE = 4
MOSS_AUDIO_STRIDE_SAMPLES = (
    WHISPER_HOP_LENGTH * WHISPER_ENCODER_STRIDE * MOSS_AUDIO_MERGE_SIZE
)  # 1_280 samples per merged token (12.5 Hz)


def _hertz_to_mel_slaney(freq: np.ndarray | float) -> np.ndarray:
    arr = np.asarray(freq, dtype=np.float64)
    min_log_hz = 1000.0
    min_log_mel = 15.0
    logstep = np.log(6.4) / 27.0
    linear = 3.0 * arr / 200.0
    log_part = min_log_mel + np.log(np.maximum(arr, 1e-12) / min_log_hz) / logstep
    return np.where(arr >= min_log_hz, log_part, linear)


def _mel_to_hertz_slaney(mels: np.ndarray | float) -> np.ndarray:
    arr = np.asarray(mels, dtype=np.float64)
    min_log_hz = 1000.0
    min_log_mel = 15.0
    logstep = np.log(6.4) / 27.0
    linear = 200.0 * arr / 3.0
    log_part = min_log_hz * np.exp(logstep * (arr - min_log_mel))
    return np.where(arr >= min_log_mel, log_part, linear)


@functools.lru_cache(maxsize=1)
def whisper_mel_filters() -> np.ndarray:
    """Return Slaney-normalized ``(80, 201)`` float32 Whisper mel filterbank."""
    n_freqs = WHISPER_N_FFT // 2 + 1
    fft_freqs = np.linspace(0.0, WHISPER_SAMPLE_RATE / 2.0, n_freqs, dtype=np.float64)
    mel_min = float(_hertz_to_mel_slaney(0.0))
    mel_max = float(_hertz_to_mel_slaney(WHISPER_SAMPLE_RATE / 2.0))
    mel_pts = np.linspace(mel_min, mel_max, WHISPER_N_MELS + 2, dtype=np.float64)
    filter_freqs = _mel_to_hertz_slaney(mel_pts)
    filter_diff = np.diff(filter_freqs)

    slopes = filter_freqs[np.newaxis, :] - fft_freqs[:, np.newaxis]
    down_slopes = -slopes[:, :-2] / filter_diff[:-1][np.newaxis, :]
    up_slopes = slopes[:, 2:] / filter_diff[1:][np.newaxis, :]
    fb = np.maximum(0.0, np.minimum(down_slopes, up_slopes))

    enorm = 2.0 / (filter_freqs[2 : WHISPER_N_MELS + 2] - filter_freqs[:WHISPER_N_MELS])
    fb *= enorm[np.newaxis, :]
    return np.ascontiguousarray(fb.T, dtype=np.float32)


@functools.lru_cache(maxsize=1)
def _periodic_hann_window() -> np.ndarray:
    return np.hanning(WHISPER_N_FFT + 1)[:-1].astype(np.float64)


def compute_audio_token_length(num_samples: int) -> int:
    """Number of post-4x-merge MOSS audio tokens for ``num_samples`` at 16 kHz."""
    return (int(num_samples) - 1) // MOSS_AUDIO_STRIDE_SAMPLES + 1


def log_mel_spectrogram_30s(chunk_padded: np.ndarray) -> np.ndarray:
    """Compute ``(80, 3000)`` float32 Whisper log-mel spectrogram for a 30 s chunk."""
    wav = np.asarray(chunk_padded, dtype=np.float64)
    if wav.ndim != 1 or wav.shape[0] != WHISPER_N_SAMPLES:
        raise ValueError(
            f"Expected 1-D chunk of length {WHISPER_N_SAMPLES}, got {wav.shape}"
        )

    pad = WHISPER_N_FFT // 2
    padded = np.pad(wav, (pad, pad), mode="reflect")
    stride = padded.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        padded,
        shape=(WHISPER_NB_MAX_FRAMES, WHISPER_N_FFT),
        strides=(WHISPER_HOP_LENGTH * stride, stride),
    )
    windowed = frames * _periodic_hann_window()[np.newaxis, :]
    stft = np.fft.rfft(windowed, n=WHISPER_N_FFT, axis=1)
    power = (stft.real * stft.real + stft.imag * stft.imag).astype(np.float32)

    mel_spec = whisper_mel_filters() @ power.T
    log_spec = np.log10(np.maximum(mel_spec, np.float32(1e-10)))
    max_val = float(log_spec.max())
    log_spec = np.maximum(log_spec, np.float32(max_val - 8.0))
    log_spec = (log_spec + np.float32(4.0)) / np.float32(4.0)
    return np.ascontiguousarray(log_spec, dtype=np.float32)


def extract_moss_mel_chunks(audio: np.ndarray) -> tuple[np.ndarray, list[int]]:
    """Split mono 16 kHz audio into 30 s chunks -> ``(mels[N, 80, 3000], token_lengths)``."""
    wav = np.asarray(audio, dtype=np.float32)
    if wav.ndim > 1:
        wav = np.squeeze(wav)
    if wav.ndim == 0:
        wav = wav.reshape(1)
    if wav.ndim != 1 or wav.shape[0] == 0:
        raise ValueError(f"Expected non-empty mono audio, got shape {wav.shape}")

    mels: list[np.ndarray] = []
    token_lengths: list[int] = []
    for start in range(0, wav.shape[0], WHISPER_N_SAMPLES):
        chunk = wav[start : start + WHISPER_N_SAMPLES]
        token_lengths.append(compute_audio_token_length(chunk.shape[0]))
        if chunk.shape[0] < WHISPER_N_SAMPLES:
            padded = np.zeros(WHISPER_N_SAMPLES, dtype=np.float32)
            padded[: chunk.shape[0]] = chunk
        else:
            padded = chunk
        mels.append(log_mel_spectrogram_30s(padded))
    return np.ascontiguousarray(np.stack(mels, axis=0), dtype=np.float32), token_lengths
