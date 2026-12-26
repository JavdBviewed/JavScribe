# 来源：jav-sub（https://github.com/jaykwok/jav-sub，Apache-2.0）。保留原实现，仅调整导入与少量适配。
"""Chinese subtitle formatting (Netflix Timed Text Style Guide) and OpenCC variant conversion."""

from __future__ import annotations

import functools
import re

ASCII_ALNUM_WEIGHT = 0.55
ASCII_OTHER_WEIGHT = 0.35

_MARKUP_TAG_RE = re.compile(r"</?\s*(?:i|b|u|em|strong|font)(?:\s[^>]*)?>|\{\\[^}]*\}", re.IGNORECASE)
_FULLWIDTH_DIGIT_TABLE = {ord(full): ord("0") + idx for idx, full in enumerate("０１２３４５６７８９")}
_ELLIPSIS_SOURCE_RE = re.compile(r"(?:[…⋯‥]|\.{3,}|。{2,}|・{3,}|·{3,})+")
_TERMINAL_COMBO_RE = re.compile(r"[？！]{2,}")
_COMMA_PERIOD_RE = re.compile(r"[，。]|(?<!\d),|,(?!\d)")
_HALFWIDTH_QUOTE_RE = re.compile(r'"([^"\n]*)"')
_SPACE_RUN_RE = re.compile(r"[ \t　]+")
_TRAILING_ENUM_COMMA_RE = re.compile(r"、+$")

_BREAK_AFTER_FREE = frozenset("！？…”’）】》〉」』")
_BREAK_BEFORE_BAD = frozenset("！？…、”’）】》〉」』ー～—")
_BREAK_AFTER_BAD = frozenset("“‘「『（【《〈(")
_BREAK_AFTER_BANNED = frozenset("、")
_LINE_OVERFLOW_WEIGHT = 100.0


@functools.lru_cache(maxsize=4)
def _opencc_converter(config_name: str):
    from opencc import OpenCC

    return OpenCC(config_name)


def is_chinese_target(target_lang: str) -> bool:
    norm = (target_lang or "").strip().lower()
    return any(tok in norm for tok in ("中文", "chinese", "简体", "繁體", "繁体", "zh"))


def convert_chinese_variant(text: str, target_lang: str) -> str:
    if not text or not is_chinese_target(target_lang):
        return text
    norm = (target_lang or "").strip().lower()
    try:
        if any(tok in norm for tok in ("繁體", "繁体", "traditional", "zh-tw", "zh-hk", "zh-hant")):
            return _opencc_converter("s2twp").convert(text)
        return _opencc_converter("t2s").convert(text)
    except ImportError:
        # 没装 opencc 时不改字形，仍按目标语言交给模型/后续排版
        return text


def _normalize_zh_line(line: str) -> str:
    cleaned = _SPACE_RUN_RE.sub(" ", line).strip()
    return _TRAILING_ENUM_COMMA_RE.sub("", cleaned).strip()


def normalize_zh_subtitle_text(text: str) -> str:
    normalized = str(text or "")
    normalized = _MARKUP_TAG_RE.sub("", normalized)
    normalized = normalized.translate(_FULLWIDTH_DIGIT_TABLE)
    normalized = _ELLIPSIS_SOURCE_RE.sub("…", normalized)
    normalized = normalized.replace("?", "？").replace("!", "！")
    normalized = _TERMINAL_COMBO_RE.sub(lambda m: m.group(0)[0], normalized)
    normalized = _COMMA_PERIOD_RE.sub(" ", normalized)
    normalized = _HALFWIDTH_QUOTE_RE.sub("“\\1”", normalized)
    lines = [_normalize_zh_line(line) for line in normalized.replace("\\n", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def _zh_break_cost(text: str, position: int) -> float:
    prev_ch = text[position - 1]
    next_ch = text[position]
    if next_ch in _BREAK_BEFORE_BAD or prev_ch in _BREAK_AFTER_BAD:
        return 4.0
    if prev_ch.isascii() and prev_ch.isalnum() and next_ch.isascii() and next_ch.isalnum():
        return 6.0
    if prev_ch in _BREAK_AFTER_BANNED:
        return 4.0
    if prev_ch in _BREAK_AFTER_FREE or prev_ch.isspace():
        return 0.0
    return 1.0


def wrap_zh_subtitle_text(
    text: str,
    *,
    line_max_units: float = 16.0,
    ascii_alnum_weight: float = ASCII_ALNUM_WEIGHT,
) -> str:
    flat = _SPACE_RUN_RE.sub(" ", str(text or "").replace("\\n", "\n").replace("\n", " ")).strip()
    if not flat or line_max_units <= 0:
        return flat

    widths = [
        ascii_alnum_weight if (ch.isascii() and ch.isalnum()) else (ASCII_OTHER_WEIGHT if ch.isascii() else 1.0)
        for ch in flat
    ]
    total_units = sum(widths)
    if total_units <= line_max_units:
        return flat

    best_pos: int | None = None
    best_cost = float("inf")
    prefix_units = 0.0
    for pos in range(1, len(flat)):
        left_w = widths[pos - 1]
        prefix_units += left_w
        top_u = prefix_units - (left_w if flat[pos - 1].isspace() else 0.0)
        bot_u = (total_units - prefix_units) - (widths[pos] if flat[pos].isspace() else 0.0)
        cost = _zh_break_cost(flat, pos)
        if top_u > bot_u:
            cost += (top_u - bot_u) * 0.6
        else:
            cost += (bot_u - top_u) * 0.15
        if top_u <= 2.0 or bot_u <= 2.0:
            cost += 8.0
        cost += max(0.0, top_u - line_max_units) * _LINE_OVERFLOW_WEIGHT
        cost += max(0.0, bot_u - line_max_units) * _LINE_OVERFLOW_WEIGHT
        if cost < best_cost:
            best_cost = cost
            best_pos = pos

    if best_pos is None:
        return flat
    top = _TRAILING_ENUM_COMMA_RE.sub("", flat[:best_pos].strip()).strip()
    bottom = flat[best_pos:].strip()
    if not top or not bottom:
        return flat
    return f"{top}\n{bottom}"


def format_target_cue(text: str, *, target_lang: str = "简体中文", line_max_units: float = 16.0) -> str:
    raw = str(text or "").replace("\\n", "\n").strip()
    if not raw:
        return ""
    if not is_chinese_target(target_lang):
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.split("\n") if ln.strip()]
        return "\n".join(lines[:2]) if len(lines) <= 2 else " ".join(lines)
    converted = convert_chinese_variant(raw, target_lang)
    raw_lines = [ln.strip() for ln in converted.split("\n") if ln.strip()]
    if len(raw_lines) == 2 and all(ln.startswith(("—", "―", "-")) for ln in raw_lines):
        return "\n".join(normalize_zh_subtitle_text(ln) for ln in raw_lines)
    return wrap_zh_subtitle_text(normalize_zh_subtitle_text(converted), line_max_units=line_max_units)
