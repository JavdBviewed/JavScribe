# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""Rule-based Japanese standalone vocalisation/moan spam filter (`runs_dense`).

Design summary (derived from 44 unseen full/sampled videos, 36.6h / 35,894 cues):
- Operates on pre-translation Japanese cues *before* `min_duration_s` padding and
  `linger_s` overlap clamping, so filtering behaves identically across `zh`,
  `bilingual`, and `ja_only` modes, saves downstream translation cost/context, and
  avoids truncating neighboring real dialogue lines.
- Uses strict positive token matching (not a broad kana character set). A naive
  character-set filter drops genuine dialogue (`はい`, `いい`, `あーいい`, `おい`,
  `うーん`, `へー`, `イエーイ`, and `？` questions).
- All tunable thresholds and regex patterns live at the top of this module with
  explicit rationale comments so every rule stays transparent and auditable.
"""

from __future__ import annotations

import re
from typing import Any, Literal

VocalisationClass = Literal["question", "moan_core", "moan_o", "un", "e", "other"]

# ---------------------------------------------------------------------------
# Tunable rule parameters (top-level constants + empirical rationale)
# ---------------------------------------------------------------------------

# Maximum token length (after punctuation stripping) checked by regex.
# Keeps matching strictly bounded/linear-time and prevents regex backtracking on
# anomalous unpunctuated ASR runs while easily covering all real moan spellings.
MAX_VOCALISATION_TOKEN_LEN: int = 24

# Maximum silence gap (seconds) between two adjacent vocalisation cues to link
# them into the same contiguous run.
# Why 8.0s: across 2,948 adjacent explicit-moan pairs, gap percentiles are
# P50=0.80s, P75=1.49s, P90=2.51s, P95=3.56s, P99=8.60s. Drop rate plateaus
# right at 8.0s (4s: 11.6%, 6s: 12.0%, 8s: 12.1%, 10s: 12.1%, 12s: 12.2%,
# 20s: 12.2%), bridging occasional 5-7s pauses inside long rhythmic moan chains
# without merging unrelated scenes.
MAX_RUN_GAP_S: float = 8.0

# Minimum cue count to drop a contiguous run containing >=1 explicit moan
# (`moan_core` or `moan_o`).
# Why 3: 1-2 isolated utterances can be natural conversational reactions, while
# >=3 adjacent vocalisation cues with an explicit moan are overwhelmingly spam.
# Mixed runs intentionally ignore speaker-ID flips because diarization often
# alternates labels (e.g. S01/S02) during overlapping vocalisations.
MIN_MIXED_RUN_CUES: int = 3

# Minimum separated vocalisation tokens inside a single cue (e.g. "あー、あー、あー")
# or across a 2-cue pair (e.g. "あー、あー" + "あー、あー") to drop as a repeated
# burst even when ASR did not emit 3 separate timestamps.
# Keeps short 2-token expressions such as "あ、うん" when isolated.
MIN_SINGLE_CUE_REPEAT_TOKENS: int = 3
MIN_PAIR_CUE_REPEAT_TOKENS: int = 4

# Minimum consecutive *same-speaker* cue count to drop a pure backchannel run
# made exclusively of `うん`/`おん` or exclusively of `え`.
# Why 4 + same-speaker (and NO duration threshold):
# - 1-3 lines of `うん`/`え` can appear naturally in dialogue, whereas >=4
#   consecutive same-speaker lines capture sustained humming/sobbing loops.
# - Raw pre-padding durations of isolated `うん` (P50=0.24s, P90=0.42s) and
#   in-run `うん` (P50=0.26s, P90=0.46s) completely overlap, so cue duration
#   has zero discriminative power and is intentionally NOT used.
MIN_PURE_BACKCHANNEL_RUN_CUES: int = 4

# Maximum gap (seconds) after a cue containing `？`/`?` within which a leading
# standalone `うん`/`おん` is protected as a direct affirmative answer instead of
# being absorbed into a following moan run (e.g. "いいですか?" -> "うん" -> "あぁ"...).
QUESTION_ANSWER_GUARD_GAP_S: float = 3.5

# Local high-density scene window (`runs_dense`): clears stray isolated
# `moan_core` cues sandwiched between short lines during active moan scenes
# while leaving sparse conversational interjections untouched.
# Why ±30.0s with (>=3 dropped cues) OR (>=4 explicit moans AND ratio >=0.25):
# - On 44 unseen videos, raises cleanup from 12.1% (`runs` only) to 14.5%
#   (capturing ~88% of all standalone explicit moans).
# - On dialogue-heavy video, adds 0 extra drops compared to `runs` (0.2% vs 0.2%)
#   and preserves normal single-line "あ" / "あー" responses in conversation.
# - Only `moan_core` is eligible for isolated density removal; `moan_o`
#   (`お/おー/おお`), `un` (`うん/おん`), and `e` (`え`) stay protected unless
#   they belong to a qualifying multi-cue run.
DENSE_WINDOW_HALF_S: float = 30.0
DENSE_WINDOW_MIN_DROPPED_CUES: int = 3
DENSE_WINDOW_MIN_EXPLICIT_MOANS: int = 4
DENSE_WINDOW_MIN_EXPLICIT_RATIO: float = 0.25

# ---------------------------------------------------------------------------
# Token classification patterns (positive allow-list + explicit exclusions)
# ---------------------------------------------------------------------------

# Any cue containing a question mark (`？` / `?`) is always preserved so short
# questions like "え？", "うん？", "ん？", "は？" are never removed.
QUESTION_MARK_RE: re.Pattern[str] = re.compile(r"[？?]")

# Punctuation/symbol characters stripped before matching an individual token.
# Wave dashes (`〜` U+301C, `～` U+FF5E) are intentionally NOT stripped because
# the token regexes treat them as prolonged-sound markers (like `ー`): removing
# them first would turn hesitation "う〜ん" into "うん" and "は〜" into bare "は".
PUNCT_STRIP_RE: re.Pattern[str] = re.compile(
    r"[\s。、！？?!.,…・♡♥♪♫♬♩☆「」『』（）()\[\]【】\-—―~]+"
)

# Delimiters used to split a single cue into sub-tokens (covers commas,
# ellipses, exclamation marks, spaces, and dual-speaker newline dashes).
TOKEN_SPLIT_RE: re.Pattern[str] = re.compile(
    r"[\s、。，,・…!！♡♥♪♫♬♩☆\-—―]+"
)

# Explicit laughter guard: preserves light laughter ("はは", "ふふ", "あはは",
# "えへへ", "うふふ") even if adjacent to moans.
LAUGH_TOKEN_RE: re.Pattern[str] = re.compile(
    r"^(?:[ふフ]{2,}[っッ]*|[はハ]{2,}[っッ]*|[あア][はハ]{2,}[っッ]*"
    r"|[えエ][へヘ]{2,}[っッ]*|[うウ][ふフ]{2,}[っッ]*)$"
)

# Core explicit single-syllable moan/breath/sigh patterns.
# Notable intentional EXCLUSIONS:
# - No `イッ` / `いっ` (climax verb stem truncated from `イク` / `イッちゃう`).
# - No `はい` / `いい` / `おい` / `おう` / `へー` / `いえいえ` (real words).
# - No bare `は` / `ふ` / `ひ` (requires breath vowel/elongation or glottal `っ`).
# - `お/おー/おお/おっ` is classified separately as `MOAN_O_TOKEN_RE` because
#   isolated occurrences in dialogue are usually genuine exclamation reactions.
# - Includes `おほ`/`おほっ` (observed exclamatory moan variant).
MOAN_CORE_TOKEN_RE: re.Pattern[str] = re.compile(
    r"^(?:"
    r"[あぁアァ]+[ー〜～]*[っッ]*"
    r"|[うぅウゥ]+[ー〜～]*[っッ]*"
    r"|[んン]+[あぁうぅおぉアァウゥオォー〜～]*[っッ]*"
    r"|[はハ][あぁアァー〜～]+[っッ]*"
    r"|[はハ][っッ]+"
    r"|[ふフ][あぁうぅえぇアァウゥエェー〜～]+[っッ]*"
    r"|[ふフ][っッ]+"
    r"|[ひヒ][いぃゃぁイィャァー〜～]+[っッ]*"
    r"|[ひヒ][っッ]+"
    r"|[あぁアァ]+[んン]+[ー〜～]*[っッ]*"
    r"|[おぉオォ]+[ほホ][おぉオォー〜～]*[っッ]*"
    r")$"
)

# Same-vowel glottal-stop repetitions and breath reduplications written without
# separating punctuation (e.g. "あっあー", "あぁっあぁ", "うっうー", "はぁはぁ",
# "ふぅふぅ"). Cross-vowel pairs like "あう" ("会う") intentionally do NOT match.
MOAN_CORE_REDUPLICATED_RE: re.Pattern[str] = re.compile(
    r"^(?:"
    r"(?:[あぁアァ]+[ー〜～]*[っッ])+[あぁアァ]+[ー〜～]*[っッ]*"
    r"|(?:[うぅウゥ]+[ー〜～]*[っッ])+[うぅウゥ]+[ー〜～]*[っッ]*"
    r"|(?:[はハ][あぁアァー〜～]+){2,4}[っッ]*"
    r"|(?:[ふフ][あぁうぅアァウゥー〜～]+){2,4}[っッ]*"
    r")$"
)

# Soft exclamation `お / おー / おお / おっ`: allowed inside multi-cue moan runs
# (e.g. "あ | お | お | お | あ"), but NEVER dropped when isolated.
MOAN_O_TOKEN_RE: re.Pattern[str] = re.compile(r"^[おぉオォ]+[ー〜～]*[っッ]*$")

# Backchannel / muffled nasal humming (`うん`, `おん`).
# - Elongated thinking/hesitation forms ("うーん", "おーん") intentionally do NOT
#   match because `ー` lies between the vowel and `ん`.
# - `おん` is included because muffled nasal moans frequently appear inside long
#   `あぁ`/`うん` chains and would otherwise split a chain and leave stray cues.
BACKCHANNEL_UN_RE: re.Pattern[str] = re.compile(
    r"^(?:[うぅウゥ]+[んン]+|[おぉオォ]+[んン]+)[ー〜～]*[っッ]*$"
)

# Standalone `え / えー / えぇ`: only dropped inside mixed moan runs or when
# forming a same-speaker pure run of length >= MIN_PURE_BACKCHANNEL_RUN_CUES.
BACKCHANNEL_E_RE: re.Pattern[str] = re.compile(r"^[えぇエェ]+[ー〜～]*[っッ]*$")

_RUN_ELIGIBLE_CLASSES: frozenset[VocalisationClass] = frozenset(
    {"moan_core", "moan_o", "un", "e"}
)
_EXPLICIT_MOAN_CLASSES: frozenset[VocalisationClass] = frozenset(
    {"moan_core", "moan_o"}
)


def _classify_single_token(token: str) -> VocalisationClass:
    if not token or len(token) > MAX_VOCALISATION_TOKEN_LEN:
        return "other"
    if LAUGH_TOKEN_RE.match(token):
        return "other"
    if BACKCHANNEL_UN_RE.match(token):
        return "un"
    if BACKCHANNEL_E_RE.match(token):
        return "e"
    if MOAN_CORE_TOKEN_RE.match(token) or MOAN_CORE_REDUPLICATED_RE.match(token):
        return "moan_core"
    if MOAN_O_TOKEN_RE.match(token):
        return "moan_o"
    return "other"


def classify_vocalisation_text(text: str) -> tuple[VocalisationClass, int]:
    """Classify a single cue's text and return ``(class_label, token_count)``.

    Any cue containing a question mark, kanji, laughter, or any non-vocalisation
    token returns ``("question", 0)`` or ``("other", token_count)``.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return ("other", 0)
    if QUESTION_MARK_RE.search(cleaned):
        return ("question", 0)

    parts = [PUNCT_STRIP_RE.sub("", part) for part in TOKEN_SPLIT_RE.split(cleaned)]
    parts = [part for part in parts if part]
    if not parts:
        return ("other", 0)

    kinds: list[VocalisationClass] = []
    for part in parts:
        kind = _classify_single_token(part)
        if kind == "other":
            return ("other", len(parts))
        kinds.append(kind)

    if "moan_core" in kinds:
        return ("moan_core", len(parts))
    if "moan_o" in kinds:
        return ("moan_o", len(parts))
    if all(k == "un" for k in kinds):
        return ("un", len(parts))
    if all(k == "e" for k in kinds):
        return ("e", len(parts))
    return ("other", len(parts))


def _mark_same_speaker_subruns(
    cues: list[dict[str, Any]],
    run: list[int],
    min_len: int,
    dropped: set[int],
) -> None:
    sub: list[int] = [run[0]]
    for idx in run[1:]:
        prev_spk = str(cues[sub[-1]].get("speaker") or "").strip()
        curr_spk = str(cues[idx].get("speaker") or "").strip()
        # Unknown labels ("" / "UNK") cannot prove same-speaker continuity.
        known_same = bool(curr_spk) and curr_spk.lower() != "unk" and curr_spk == prev_spk
        if known_same:
            sub.append(idx)
        else:
            if len(sub) >= min_len:
                dropped.update(sub)
            sub = [idx]
    if len(sub) >= min_len:
        dropped.update(sub)


def filter_vocalisation_cues(cues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop repetitive moan/breath runs and high-density isolated moans (`runs_dense`).

    Expects `cues` sorted by `(start, end)` before display padding/clamping.
    Clause fragments belonging to a split longer sentence (`continues_from_previous`
    or `continues_into_next`) are always preserved verbatim.
    """
    n = len(cues)
    if n == 0:
        return []

    labels: list[VocalisationClass] = []
    token_counts: list[int] = []
    starts: list[float] = []
    ends: list[float] = []

    for cue in cues:
        starts.append(float(cue.get("start", 0.0)))
        ends.append(float(cue.get("end", 0.0)))
        if cue.get("continues_from_previous") or cue.get("continues_into_next"):
            labels.append("other")
            token_counts.append(0)
        else:
            lb, cnt = classify_vocalisation_text(str(cue.get("text") or ""))
            labels.append(lb)
            token_counts.append(cnt)

    # Traverse in chronological `(start, end)` order across both passes so
    # overlapping split turns cannot create artificial negative gaps, while
    # preserving original list order when returning surviving cues.
    order = sorted(range(n), key=lambda idx: (starts[idx], ends[idx]))

    # Pass 1: partition into contiguous gap-bounded vocalisation runs.
    runs: list[list[int]] = []
    current: list[int] = []
    last_q_end: float | None = None
    for i in order:
        lb = labels[i]
        if lb not in _RUN_ELIGIBLE_CLASSES:
            if current:
                runs.append(current)
                current = []
            last_q_end = (
                ends[i]
                if QUESTION_MARK_RE.search(str(cues[i].get("text") or ""))
                else None
            )
            continue

        # Protect the first standalone `うん`/`おん` answering a recent question
        # within QUESTION_ANSWER_GUARD_GAP_S, even if a brief sound sits between
        # them (e.g. "いいですか?" -> "あ" -> "うん" -> "あ").
        if (
            lb == "un"
            and last_q_end is not None
            and (starts[i] - last_q_end) <= QUESTION_ANSWER_GUARD_GAP_S
        ):
            if current:
                runs.append(current)
                current = []
            last_q_end = None
            continue

        if not current:
            current = [i]
        elif (starts[i] - ends[current[-1]]) <= MAX_RUN_GAP_S:
            current.append(i)
        else:
            runs.append(current)
            current = [i]
    if current:
        runs.append(current)

    dropped_by_run: set[int] = set()
    for run in runs:
        run_labels = [labels[idx] for idx in run]
        has_explicit_moan = any(lb in _EXPLICIT_MOAN_CLASSES for lb in run_labels)
        total_tokens = sum(token_counts[idx] for idx in run)

        if has_explicit_moan and (
            len(run) >= MIN_MIXED_RUN_CUES
            or (len(run) == 1 and total_tokens >= MIN_SINGLE_CUE_REPEAT_TOKENS)
            or (len(run) == 2 and total_tokens >= MIN_PAIR_CUE_REPEAT_TOKENS)
        ):
            dropped_by_run.update(run)
        elif all(lb == "un" for lb in run_labels) and len(run) >= MIN_PURE_BACKCHANNEL_RUN_CUES:
            _mark_same_speaker_subruns(cues, run, MIN_PURE_BACKCHANNEL_RUN_CUES, dropped_by_run)
        elif all(lb == "e" for lb in run_labels) and len(run) >= MIN_PURE_BACKCHANNEL_RUN_CUES:
            _mark_same_speaker_subruns(cues, run, MIN_PURE_BACKCHANNEL_RUN_CUES, dropped_by_run)

    # Pass 2 (O(n) two-pointer window over `order`): drop remaining isolated
    # `moan_core` cues inside a local ±DENSE_WINDOW_HALF_S high-density moan region.
    dropped = set(dropped_by_run)
    lo = 0
    hi = 0
    win_explicit = 0
    win_run_dropped = 0

    for i in order:
        t_i = starts[i]
        while hi < n and starts[order[hi]] <= t_i + DENSE_WINDOW_HALF_S:
            idx_hi = order[hi]
            if labels[idx_hi] in _EXPLICIT_MOAN_CLASSES:
                win_explicit += 1
            if idx_hi in dropped_by_run:
                win_run_dropped += 1
            hi += 1
        while lo < hi and starts[order[lo]] < t_i - DENSE_WINDOW_HALF_S:
            idx_lo = order[lo]
            if labels[idx_lo] in _EXPLICIT_MOAN_CLASSES:
                win_explicit -= 1
            if idx_lo in dropped_by_run:
                win_run_dropped -= 1
            lo += 1

        if i in dropped or labels[i] != "moan_core":
            continue
        win_total = hi - lo
        if win_run_dropped >= DENSE_WINDOW_MIN_DROPPED_CUES or (
            win_explicit >= DENSE_WINDOW_MIN_EXPLICIT_MOANS
            and (win_explicit / float(max(win_total, 1))) >= DENSE_WINDOW_MIN_EXPLICIT_RATIO
        ):
            dropped.add(i)

    if not dropped:
        return list(cues)
    return [cue for idx, cue in enumerate(cues) if idx not in dropped]
