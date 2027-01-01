# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""Streaming low-energy pause detection and 16 kHz WAV chunk slicing."""

from __future__ import annotations

import hashlib
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .errors import JobCancelledError


@dataclass(frozen=True)
class AudioChunkSpec:
    index: int
    start_s: float
    end_s: float
    wav_path: Path
    pcm_sha256: str
    duration_s: float
    cut_kind: str = "pause"  # pause | valley | hard | end
    start_frame: int | None = None
    end_frame: int | None = None


@dataclass(frozen=True)
class WavEnergyProfile:
    pause_runs: list[tuple[float, float]]
    rms: np.ndarray
    frame_s: float
    duration_s: float


@dataclass(frozen=True)
class PlannedChunkSpan:
    start_s: float
    end_s: float
    cut_kind: str  # pause | valley | hard | end


def compute_wav_rms_envelope(
    wav_path: Path | str,
    *,
    frame_ms: float = 20.0,
) -> tuple[np.ndarray, float, float]:
    """Stream 16-bit PCM in 60s blocks and return `(rms_per_frame, frame_s, duration_s)`."""
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_frames = wf.getnframes()
        if rate <= 0 or total_frames <= 0 or sampwidth != 2:
            return (np.zeros(0, dtype=np.float32), 0.0, 0.0)

        duration_s = float(total_frames) / float(rate)
        frame_samples = max(1, int(round(rate * (float(frame_ms) / 1000.0))))
        frame_s = float(frame_samples) / float(rate)
        block_frames = frame_samples * 3000  # ~60s per block

        rms_parts: list[np.ndarray] = []
        remaining = total_frames
        while remaining > 0:
            to_read = min(remaining, block_frames)
            raw = wf.readframes(to_read)
            if not raw:
                break
            samples = np.frombuffer(raw, dtype=np.int16)
            if n_channels > 1:
                samples = samples.reshape(-1, n_channels)[:, 0]
            n_full = samples.shape[0] // frame_samples
            if n_full > 0:
                framed = (
                    samples[: n_full * frame_samples]
                    .reshape(n_full, frame_samples)
                    .astype(np.float32)
                    / 32768.0
                )
                rms_parts.append(np.sqrt(np.mean(framed * framed, axis=1, dtype=np.float32)))
            remaining -= to_read

    if not rms_parts:
        return (np.zeros(0, dtype=np.float32), frame_s, duration_s)
    return (np.concatenate(rms_parts, axis=0), frame_s, duration_s)


def find_energy_pause_runs_from_rms(
    rms: np.ndarray,
    frame_s: float,
    duration_s: float,
    *,
    min_pause_s: float = 0.6,
) -> list[tuple[float, float]]:
    if rms.size == 0 or frame_s <= 0.0:
        return []
    floor = float(np.percentile(rms, 15))
    threshold = max(1e-4, min(0.02, floor * 2.5))
    quiet = rms <= threshold

    min_frames = max(1, int(round(max(0.0, float(min_pause_s)) / frame_s)))
    runs: list[tuple[float, float]] = []
    run_start: int | None = None
    for idx, is_quiet in enumerate(quiet.tolist()):
        if is_quiet:
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            if idx - run_start >= min_frames:
                runs.append((run_start * frame_s, idx * frame_s))
            run_start = None
    if run_start is not None and len(quiet) - run_start >= min_frames:
        runs.append((run_start * frame_s, min(duration_s, len(quiet) * frame_s)))
    return runs


def analyze_wav_energy(
    wav_path: Path | str,
    *,
    min_pause_s: float = 0.6,
    frame_ms: float = 20.0,
) -> WavEnergyProfile:
    """Compute RMS envelope and low-energy pause runs in a single streaming WAV pass."""
    rms, frame_s, duration_s = compute_wav_rms_envelope(wav_path, frame_ms=frame_ms)
    runs = find_energy_pause_runs_from_rms(rms, frame_s, duration_s, min_pause_s=min_pause_s)
    return WavEnergyProfile(pause_runs=runs, rms=rms, frame_s=frame_s, duration_s=duration_s)


def _find_local_energy_valley(
    rms: np.ndarray,
    frame_s: float,
    lo_s: float,
    hi_s: float,
    *,
    search_tail_s: float = 30.0,
    valley_dur_s: float = 0.4,
    shoulder_s: float = 1.5,
) -> float | None:
    """Find a locally quiet `valley_dur_s` dip near the end of `[lo_s, hi_s]`.

    Returns the midpoint of the latest deep valley when the tail window has real
    energy contrast, or `None` when the window is flat (caller keeps a hard cut).
    """
    if rms.size == 0 or frame_s <= 0.0:
        return None
    win_start_s = max(lo_s, hi_s - max(2.0, float(search_tail_s)))
    i0 = max(0, int(round(win_start_s / frame_s)))
    i1 = min(int(rms.size), int(round(hi_s / frame_s)))
    k = max(1, int(round(max(0.1, float(valley_dur_s)) / frame_s)))
    if i1 - i0 < k + 4:
        return None

    sub = rms[i0:i1].astype(np.float64)
    ref_p75 = float(np.percentile(sub, 75))
    if ref_p75 <= 1e-4:
        return None

    cs = np.empty(sub.size + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(sub, out=cs[1:])
    win_means = (cs[k:] - cs[:-k]) / float(k)

    best_val = float(np.min(win_means))
    # Flat continuous energy window -> no credible valley.
    if best_val > ref_p75 * 0.70:
        return None

    thresh = min(ref_p75 * 0.70, max(best_val * 1.15, best_val + 0.002))
    flank = max(k, int(round(max(0.4, float(shoulder_s)) / frame_s)))

    # Collect contiguous candidate runs whose average stays inside `thresh`, then
    # prefer the latest run that is also noticeably quieter than its flanking sides.
    good = np.flatnonzero(win_means <= thresh)
    if good.size == 0:
        return None

    runs: list[tuple[int, int]] = []
    r_start = int(good[0])
    r_prev = r_start
    for idx in good[1:].tolist():
        if idx == r_prev + 1:
            r_prev = idx
        else:
            runs.append((r_start, r_prev))
            r_start = idx
            r_prev = idx
    runs.append((r_start, r_prev))

    def _run_midpoint_s(rs: int, re: int) -> float:
        center_rel = 0.5 * (rs + re) + 0.5 * k
        return round(min(hi_s, max(lo_s, (i0 + center_rel) * frame_s)), 4)

    for rs, re in reversed(runs):
        mid_idx = i0 + (rs + re) // 2
        v_mean = float(np.mean(rms[mid_idx : min(int(rms.size), mid_idx + k)]))
        l_slice = rms[max(0, mid_idx - flank) : max(1, mid_idx)]
        r_slice = rms[min(int(rms.size) - 1, mid_idx + k) : min(int(rms.size), mid_idx + k + flank)]
        l_mean = float(np.mean(l_slice)) if l_slice.size > 0 else ref_p75
        r_mean = float(np.mean(r_slice)) if r_slice.size > 0 else ref_p75
        # Noticeably quieter than both shoulders (or deep dip inside a longer quiet stretch).
        if (v_mean <= l_mean * 0.85 and v_mean <= r_mean * 0.85) or v_mean <= ref_p75 * 0.50:
            return _run_midpoint_s(rs, re)

    return _run_midpoint_s(runs[-1][0], runs[-1][1])


def plan_chunk_cuts_detailed(
    pause_runs: list[tuple[float, float]],
    duration_s: float,
    *,
    max_s: float = 180.0,
    min_s: float = 30.0,
    rms: np.ndarray | None = None,
    frame_s: float = 0.02,
    valley_search_s: float = 30.0,
    valley_dur_s: float = 0.4,
) -> list[PlannedChunkSpan]:
    """Split `[0, duration_s]` targeting chunks `<= max_s` (tail may extend up to 15% to avoid tiny stubs)."""
    total = max(0.0, float(duration_s))
    if total <= 0.0:
        return []
    eff_max = max(5.0, float(max_s))
    eff_min = max(1.0, min(eff_max * 0.8, float(min_s)))
    if total <= eff_max:
        return [PlannedChunkSpan(0.0, round(total, 4), "end")]

    midpoints = sorted(
        (max(0.0, s) + min(total, e)) * 0.5
        for s, e in pause_runs
        if e > s and 0.0 < (s + e) * 0.5 < total
    )

    planned: list[PlannedChunkSpan] = []
    cursor = 0.0
    while total - cursor > eff_max:
        lo = cursor + eff_min
        hi = cursor + eff_max
        candidates = [m for m in midpoints if lo <= m <= hi]
        if candidates:
            cut = candidates[-1]
            cut_kind = "pause"
        else:
            valley = (
                _find_local_energy_valley(
                    rms,
                    frame_s,
                    lo,
                    hi,
                    search_tail_s=min(valley_search_s, max(2.0, (hi - lo) * 0.5)),
                    valley_dur_s=valley_dur_s,
                )
                if rms is not None
                else None
            )
            if valley is not None:
                cut = valley
                cut_kind = "valley"
            else:
                cut = hi
                cut_kind = "hard"
        if total - cut < eff_min * 0.5 and (total - cursor) <= eff_max * 1.15:
            break
        planned.append(PlannedChunkSpan(round(cursor, 4), round(cut, 4), cut_kind))
        cursor = cut
    if total > cursor:
        planned.append(PlannedChunkSpan(round(cursor, 4), round(total, 4), "end"))
    return planned


def plan_wav_chunk_specs(
    wav_path: Path,
    spans: list[tuple[float, float]],
    *,
    cut_kinds: list[str] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[AudioChunkSpec]:
    """Build frame-ranged `AudioChunkSpec` entries directly on `wav_path` with zero chunk disk writes."""
    specs: list[AudioChunkSpec] = []
    source_path = Path(wav_path)
    with wave.open(str(source_path), "rb") as src:
        rate = src.getframerate()
        channels = src.getnchannels()
        sampwidth = src.getsampwidth()
        total_frames = src.getnframes()
        frame_bytes = max(1, channels * sampwidth)
        read_block = max(1, rate * 30)  # stream in ~30s blocks to cap RAM

        for idx, (start_s, end_s) in enumerate(spans):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("任务已取消")
            start_frame = max(0, min(total_frames, int(round(start_s * rate))))
            end_frame = max(start_frame, min(total_frames, int(round(end_s * rate))))
            remaining = end_frame - start_frame
            if remaining <= 0:
                continue

            src.setpos(start_frame)
            hasher = hashlib.sha256()
            actual_bytes = 0
            while remaining > 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("任务已取消")
                take = min(remaining, read_block)
                buf = src.readframes(take)
                if not buf:
                    break
                hasher.update(buf)
                actual_bytes += len(buf)
                got_frames = len(buf) // frame_bytes
                if got_frames <= 0:
                    break
                remaining -= got_frames

            actual_frames = actual_bytes // frame_bytes
            if actual_frames <= 0:
                continue
            ck = cut_kinds[idx] if (cut_kinds is not None and idx < len(cut_kinds)) else "pause"
            specs.append(
                AudioChunkSpec(
                    index=idx,
                    start_s=start_frame / float(rate),
                    end_s=(start_frame + actual_frames) / float(rate),
                    wav_path=source_path,
                    pcm_sha256=hasher.hexdigest(),
                    duration_s=actual_frames / float(rate),
                    cut_kind=ck,
                    start_frame=start_frame,
                    end_frame=start_frame + actual_frames,
                )
            )
    return specs


def plan_seam_window_spec(
    left: AudioChunkSpec,
    right: AudioChunkSpec,
    fallback_out_wav: Path,
    *,
    left_tail_s: float = 8.0,
    right_head_s: float = 8.0,
    slice_fn: Any = None,
) -> dict[str, Any] | None:
    """Resolve a cross-seam window spec, reading directly by frame range when both chunks share one WAV."""
    if (
        left.wav_path == right.wav_path
        and left.start_frame is not None
        and left.end_frame is not None
        and right.start_frame is not None
        and right.end_frame is not None
        and left.end_frame == right.start_frame
        and left.wav_path.is_file()
    ):
        try:
            with wave.open(str(left.wav_path), "rb") as wf:
                rate = wf.getframerate()
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                total_frames = wf.getnframes()
                if rate <= 0:
                    return None
                l_avail = max(0, min(left.end_frame, total_frames) - max(0, left.start_frame))
                r_avail = max(0, min(right.end_frame, total_frames) - max(0, right.start_frame))
                l_take = min(l_avail, max(0, int(round(left_tail_s * rate))))
                r_take = min(r_avail, max(0, int(round(right_head_s * rate))))
                if l_take <= 0 or r_take <= 0:
                    return None
                win_start_frame = left.end_frame - l_take
                win_end_frame = right.start_frame + r_take
                wf.setpos(win_start_frame)
                pcm = wf.readframes(win_end_frame - win_start_frame)
        except (OSError, wave.Error):
            return None
        if not pcm:
            return None
        frame_bytes = max(1, channels * sampwidth)
        total_read = len(pcm) // frame_bytes
        if total_read <= l_take:
            return None
        actual_l = l_take / float(rate)
        actual_r = (total_read - l_take) / float(rate)
        return {
            "wav_path": left.wav_path,
            "start_frame": win_start_frame,
            "end_frame": win_start_frame + total_read,
            "actual_left_s": actual_l,
            "actual_right_s": actual_r,
            "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
            "ephemeral_wav": False,
        }

    slicer = slice_fn if slice_fn is not None else slice_seam_window_wav
    sliced = slicer(
        left.wav_path,
        right.wav_path,
        fallback_out_wav,
        left_tail_s=left_tail_s,
        right_head_s=right_head_s,
    )
    if sliced is None:
        return None
    actual_l, actual_r, seam_sha = sliced
    return {
        "wav_path": fallback_out_wav,
        "start_frame": None,
        "end_frame": None,
        "actual_left_s": actual_l,
        "actual_right_s": actual_r,
        "pcm_sha256": seam_sha,
        "ephemeral_wav": True,
    }


def slice_seam_window_wav(
    left_wav: Path,
    right_wav: Path,
    out_wav: Path,
    *,
    left_tail_s: float = 8.0,
    right_head_s: float = 8.0,
) -> tuple[float, float, str] | None:
    """Build a short cross-seam WAV from the tail of `left_wav` and head of `right_wav`.

    Returns `(actual_left_s, actual_right_s, pcm_sha256)` or `None` if incompatible/missing.
    """
    if not left_wav.is_file() or not right_wav.is_file():
        return None
    try:
        with wave.open(str(left_wav), "rb") as lw, wave.open(str(right_wav), "rb") as rw:
            rate = lw.getframerate()
            channels = lw.getnchannels()
            sampwidth = lw.getsampwidth()
            if (
                rate <= 0
                or rw.getframerate() != rate
                or rw.getnchannels() != channels
                or rw.getsampwidth() != sampwidth
            ):
                return None
            l_total = lw.getnframes()
            r_total = rw.getnframes()
            l_take = min(l_total, max(0, int(round(left_tail_s * rate))))
            r_take = min(r_total, max(0, int(round(right_head_s * rate))))
            if l_take <= 0 or r_take <= 0:
                return None
            lw.setpos(l_total - l_take)
            l_bytes = lw.readframes(l_take)
            rw.setpos(0)
            r_bytes = rw.readframes(r_take)
    except (OSError, wave.Error):
        return None

    pcm = l_bytes + r_bytes
    if not pcm:
        return None
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as dst:
        dst.setnchannels(channels)
        dst.setsampwidth(sampwidth)
        dst.setframerate(rate)
        dst.writeframes(pcm)

    frame_bytes = max(1, channels * sampwidth)
    actual_l = (len(l_bytes) // frame_bytes) / float(rate)
    actual_r = (len(r_bytes) // frame_bytes) / float(rate)
    pcm_sha = hashlib.sha256(pcm).hexdigest()
    return (actual_l, actual_r, pcm_sha)
