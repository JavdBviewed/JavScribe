# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""MOSS-Transcribe-Diarize GGUF specification, text cleanup, and transcript parser."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
import re
import unicodedata
from typing import Any

DEFAULT_ASR_MODEL_REPO = "jaykwok/MOSS-Transcribe-Diarize-JA-NSFW-GGUF"
DEFAULT_ASR_MODEL_FILE = "MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf"
DEFAULT_ASR_MMPROJ_FILE = "mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf"
DEFAULT_ASR_MODEL_REVISION = "ae1ef7bc9cbbc0239111f081b8a7389046daa27e"
DEFAULT_ASR_MODEL_SHA256 = "541d07fd47a3cbeab4ffd6c031d6ac0b09bff8031bd868983b7f4e3bd6378bdc"
DEFAULT_ASR_MODEL_BYTES = 1_198_182_720
DEFAULT_ASR_MMPROJ_SHA256 = "671e91c24e2504016d5261661aa05aab90d2645682e78e3756af134c5affbdfc"
DEFAULT_ASR_MMPROJ_BYTES = 628_667_392

DEFAULT_MOSS_PROMPT = (
    "请将音频转写为文本，每一段需以起始时间戳和说话人编号"
    "（[S01]、[S02]、[S03]…）开头，正文为对应的语音内容，"
    "并在段末标注结束时间戳，以清晰标明该段语音范围。"
)

DEFAULT_MOSS_DECODE_TOKENS_PER_SECOND = 22.0
DEFAULT_MOSS_MIN_TOKENS = 256
DEFAULT_MOSS_MAX_TOKENS_CAP = 16384

_TIMESTAMP_PATTERN = r"\d+(?::\d{1,2}){0,2}(?:\.\d+)?"
_TIMESTAMP_FULL_RE = re.compile(rf"^{_TIMESTAMP_PATTERN}s?$", re.IGNORECASE)
# Restrict speaker tags strictly to MOSS speaker labels (S01, SPEAKER_01, SPK1, unk)
# so acoustic tags such as [1.80][laughter], [111.98][音楽], or [1.54][笑い] are never misread as speakers.
_SPEAKER_ID_PATTERN = r"(?:S\d{1,3}|SPEAKER_?\d{1,3}|SPK_?\d{1,3}|unk)"
_SPEAKER_ID_FULL_RE = re.compile(rf"^{_SPEAKER_ID_PATTERN}$", re.IGNORECASE)
_BRACKET_TOKEN_RE = re.compile(r"\[+([^\[\]\r\n]*?)\]+")
_TRUNCATED_TRAILING_TS_RE = re.compile(
    r"\[\s*\d+(?::\d{1,2}){0,2}(?:\.\d*)?\s*$"
)
_ACOUSTIC_EVENT_WORDS = (
    r"laughter|laugh|music|bgm|applause|cough|sigh|noise|breath|cry|gasp|silence|inaudible|chuckle|giggle|sob|scream|groan|moan|kiss"
    r"|音楽|笑い|笑|拍手|咳|ため息|泣き声|泣く|悲鳴|呼吸|息|雑音|無音|歓声|効果音|くしゃみ|いびき|うめき声"
    r"|音乐|笑声|掌声|咳嗽|叹气|哭声|噪声|静音|呼吸声|尖叫|欢呼"
)
_ACOUSTIC_EVENT_INNER_RE = re.compile(rf"^(?:{_ACOUSTIC_EVENT_WORDS})$", re.IGNORECASE)
_ACOUSTIC_EVENT_TAG_RE = re.compile(
    rf"\[+\s*(?:{_ACOUSTIC_EVENT_WORDS})\s*\]+",
    re.IGNORECASE,
)
_WS_RUN_RE = re.compile(r"[ \t\r\n]+")


@dataclass(frozen=True)
class _MossToken:
    kind: str  # "text" | "ts" | "speaker" | "tag"
    raw: str
    inner: str = ""
    ts_value: float | None = None


def normalize_japanese_text(text: str) -> str:
    """Normalize ASR Japanese output without decomposing `…` or CJK brackets."""
    raw = str(text or "")
    if not raw:
        return ""
    raw = _ACOUSTIC_EVENT_TAG_RE.sub("", raw)
    out: list[str] = []
    for ch in raw:
        if ch in ("…", "（", "）", "「", "」", "『", "』", "〜", "～", "ー"):
            out.append(ch)
        else:
            out.append(unicodedata.normalize("NFKC", ch))
    cleaned = "".join(out)
    cleaned = cleaned.replace("...", "…").replace("..", "…")
    cleaned = _WS_RUN_RE.sub(" ", cleaned).strip()
    return cleaned


def build_moss_prompt(prompt_override: str = "", hotwords: str = "") -> str:
    base = prompt_override.strip() or os.getenv("ASR_MOSS_PROMPT", "").strip() or DEFAULT_MOSS_PROMPT
    hw = hotwords.strip() or os.getenv("ASR_MOSS_HOTWORDS", "").strip()
    if hw:
        return f"{base}热词提示：{hw}"
    return base


def compute_moss_max_new_tokens(
    duration_s: float,
    *,
    explicit_cap: int | None = None,
    tokens_per_second: float = DEFAULT_MOSS_DECODE_TOKENS_PER_SECOND,
) -> int:
    if explicit_cap is not None and explicit_cap > 0:
        return max(64, min(65536, int(explicit_cap)))
    env_cap = os.getenv("ASR_MAX_NEW_TOKENS", "").strip()
    if env_cap.isdigit():
        return max(64, min(65536, int(env_cap)))
    effective_dur = max(1.0, float(duration_s or 0.0))
    derived = int(math.ceil(effective_dur * max(2.0, float(tokens_per_second))))
    return max(DEFAULT_MOSS_MIN_TOKENS, min(DEFAULT_MOSS_MAX_TOKENS_CAP, derived))


def _parse_timestamp_seconds(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 1:
            value = float(parts[0])
        elif len(parts) == 2:
            value = int(parts[0]) * 60.0 + float(parts[1])
        elif len(parts) == 3:
            value = int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
        else:
            return None
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return value


def _scan_moss_tokens(raw_text: str) -> list[_MossToken]:
    """Scan MOSS transcript sequentially into plain text and classified `[...]` tokens."""
    text = _TRUNCATED_TRAILING_TS_RE.sub("", str(raw_text or ""))
    if not text:
        return []

    tokens: list[_MossToken] = []
    cursor = 0
    for match in _BRACKET_TOKEN_RE.finditer(text):
        if match.start() > cursor:
            tokens.append(_MossToken("text", text[cursor : match.start()]))
        raw_tok = match.group(0)
        inner = match.group(1).strip()
        if inner and _TIMESTAMP_FULL_RE.fullmatch(inner):
            ts_val = _parse_timestamp_seconds(inner.rstrip("sS"))
            if ts_val is not None:
                tokens.append(_MossToken("ts", raw_tok, inner=inner, ts_value=ts_val))
            else:
                tokens.append(_MossToken("tag", raw_tok, inner=inner))
        elif inner and _SPEAKER_ID_FULL_RE.fullmatch(inner):
            tokens.append(_MossToken("speaker", raw_tok, inner=inner.upper()))
        else:
            tokens.append(_MossToken("tag", raw_tok, inner=inner))
        cursor = match.end()

    if cursor < len(text):
        tokens.append(_MossToken("text", text[cursor:]))
    return tokens


def _paired_header_target(tokens: list[_MossToken], ts_idx: int) -> int | None:
    """Return the index of the `[speaker]` or `[event]` token paired with `tokens[ts_idx]`, if any."""
    j = ts_idx + 1
    while j < len(tokens) and tokens[j].kind == "text" and not tokens[j].raw.strip():
        j += 1
    if j >= len(tokens):
        return None
    nxt = tokens[j]
    if nxt.kind == "speaker":
        return j
    if nxt.kind == "tag" and 1 <= len(nxt.inner) <= 48:
        return j
    return None


def _collect_structural_headers(
    tokens: list[_MossToken],
) -> list[tuple[float, str, str]]:
    """Return `(start_s, kind, label)` for every `[ts][speaker]` or `[ts][event]` header."""
    headers: list[tuple[float, str, str]] = []
    i = 0
    n = len(tokens)
    while i < n:
        if tokens[i].kind == "ts" and tokens[i].ts_value is not None:
            tgt = _paired_header_target(tokens, i)
            if tgt is not None:
                headers.append((tokens[i].ts_value, tokens[tgt].kind, tokens[tgt].inner))
                i = tgt + 1
                continue
        i += 1
    return headers


def has_moss_structural_markers(raw_text: str) -> bool:
    """Return True if output contains MOSS timestamps or any `[ts][tag]` structural headers."""
    return any(tok.kind == "ts" for tok in _scan_moss_tokens(raw_text))


def detect_token_cycle(
    token_ids: list[int],
    *,
    min_period: int = 1,
    max_period: int = 48,
    min_repeats: int = 8,
    min_span: int = 96,
) -> bool:
    """Detect a degenerate pure repeating token-ID cycle at the tail of `token_ids`."""
    n = len(token_ids)
    if n < min_span:
        return False
    hi_p = min(max_period, n // max(2, min_repeats))
    for period in range(max(1, min_period), hi_p + 1):
        need_reps = max(min_repeats, (min_span + period - 1) // period)
        span = period * need_reps
        if span > n:
            continue
        start = n - span
        pattern = token_ids[n - period :]
        matched = True
        for k in range(need_reps - 1):
            off = start + k * period
            if token_ids[off : off + period] != pattern:
                matched = False
                break
        if matched:
            return True
    return False


def detect_moss_repetition_loop(
    raw_text: str,
    *,
    max_same_event_run: int = 6,
    max_any_event_run: int = 8,
    max_tight_speaker_run: int = 10,
) -> bool:
    """Detect MOSS decoding loops (repeated non-speech event tags or back-to-back identical lines)."""
    text = str(raw_text or "")
    if not text:
        return False

    headers = _collect_structural_headers(_scan_moss_tokens(text))
    if not headers:
        return False

    any_event_run = 0
    same_event_run = 0
    last_event_tag = ""
    for _ts, kind, label in headers:
        if kind == "speaker":
            any_event_run = 0
            same_event_run = 0
            last_event_tag = ""
            continue
        any_event_run += 1
        norm_tag = label.lower()
        if norm_tag == last_event_tag:
            same_event_run += 1
        else:
            last_event_tag = norm_tag
            same_event_run = 1
        if same_event_run >= max_same_event_run or any_event_run >= max_any_event_run:
            return True

    if len(headers) >= max_tight_speaker_run:
        segs = parse_moss_transcript(text)
        if len(segs) >= max_tight_speaker_run:
            tight_run = 1
            for idx in range(1, len(segs)):
                prev = segs[idx - 1]
                curr = segs[idx]
                if (
                    curr["text"] == prev["text"]
                    and abs(float(curr["start"]) - float(prev["end"])) <= 0.15
                ):
                    tight_run += 1
                    if tight_run >= max_tight_speaker_run:
                        return True
                else:
                    tight_run = 1
    return False


def parse_moss_transcript(
    raw_text: str,
    *,
    duration_s: float | None = None,
) -> list[dict[str, Any]]:
    """Parse MOSS `[start][S01]text[end]` output via a single-pass structural scanner."""
    tokens = _scan_moss_tokens(raw_text)
    if not tokens:
        return []

    headers = _collect_structural_headers(tokens)
    if not any(kind == "speaker" for _ts, kind, _label in headers):
        return []

    # Supplement static acoustic vocabulary with any timestamped event labels seen in this chunk.
    chunk_event_tags: set[str] = {
        label.lower() for _ts, kind, label in headers if kind == "tag" and label
    }

    max_duration = (
        float(duration_s)
        if duration_s is not None and math.isfinite(float(duration_s)) and float(duration_s) > 0.0
        else None
    )
    segments: list[dict[str, Any]] = []

    in_speaker = False
    curr_start = 0.0
    curr_speaker = ""
    curr_parts: list[str] = []
    pending_end_ts: float | None = None

    def _flush(next_header_ts: float | None) -> None:
        nonlocal in_speaker, curr_parts, pending_end_ts
        if not in_speaker:
            return
        cleaned = normalize_japanese_text("".join(curr_parts))
        if cleaned:
            start_s = curr_start
            if pending_end_ts is not None:
                end_s = pending_end_ts
            elif next_header_ts is not None and next_header_ts >= start_s:
                end_s = next_header_ts
            elif max_duration is not None:
                end_s = max(start_s, max_duration)
            else:
                end_s = start_s + 1.0

            if max_duration is not None:
                start_s = min(max(0.0, start_s), max_duration)
                end_s = min(max(start_s, end_s), max_duration)
            else:
                start_s = max(0.0, start_s)
                end_s = max(start_s, end_s)

            segments.append(
                {
                    "start": round(float(start_s), 4),
                    "end": round(float(end_s), 4),
                    "speaker": curr_speaker,
                    "text": cleaned,
                }
            )
        in_speaker = False
        curr_parts = []
        pending_end_ts = None

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "ts" and tok.ts_value is not None:
            tgt = _paired_header_target(tokens, i)
            if tgt is not None:
                target_tok = tokens[tgt]
                if in_speaker:
                    _flush(next_header_ts=tok.ts_value)
                if target_tok.kind == "speaker":
                    in_speaker = True
                    curr_start = tok.ts_value
                    curr_speaker = target_tok.inner
                    curr_parts = []
                    pending_end_ts = None
                else:
                    in_speaker = False
                i = tgt + 1
                continue
            if in_speaker and pending_end_ts is None:
                pending_end_ts = tok.ts_value
            i += 1
            continue

        if not in_speaker:
            i += 1
            continue

        if tok.kind == "text":
            if tok.raw.strip():
                pending_end_ts = None
                curr_parts.append(tok.raw)
            elif pending_end_ts is None:
                curr_parts.append(tok.raw)
            i += 1
            continue

        # Standalone `[tag]` / `[speaker]` without a preceding `[ts]` inside a speaker turn.
        norm_inner = tok.inner.lower()
        if tok.inner and (
            _ACOUSTIC_EVENT_INNER_RE.fullmatch(tok.inner) or norm_inner in chunk_event_tags
        ):
            i += 1
            continue

        pending_end_ts = None
        curr_parts.append(tok.raw)
        i += 1

    if in_speaker:
        _flush(next_header_ts=None)

    segments.sort(key=lambda item: (item["start"], item["end"]))
    return segments
