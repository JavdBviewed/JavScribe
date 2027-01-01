# 翻译阶段：本地 Hy-MT3（llama-server）或 OpenAI 兼容 API。
# 提示词结构、分隔符批协议与译文校验做法参考 jav-sub（Apache-2.0），
# 为 JavScribe 独立实现；模型权重由服务端管理员自行放置。
"""Translate Japanese cues into a target language with validation and local retry.

两种后端：
  * llamacpp：启动/复用一个本地 llama-server，按 Hy-MT3 的分隔符小批协议翻译；
  * openai  ：任何 OpenAI 兼容 /chat/completions，结构化 JSON 批量翻译。

统一入口 :func:`translate_cues`，返回与输入等长、逐条对应的译文列表。
译文会做空值、原文回显、假名残留、术语漏用检查；不合格的条目单独
带上下文重翻，最多两次，仍失败则保留原文并写日志，保证条数不变。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .. import providers as provider_lib

LOCAL_BATCH_DELIMITER = "###"
LOCAL_SCENE_GAP_S = 15.0
DEFAULT_TARGET_LANG = "简体中文"

# 中文默认部位译词（可选）对应的常见假名写法。显式术语表优先。
AUTO_TERM_ROOTS_MALE: tuple[str, ...] = ("ちんぽ", "チンポ", "ちんちん", "チンチン")
AUTO_TERM_ROOTS_FEMALE: tuple[str, ...] = ("まんこ", "マンコ")

_KANA_CLASS = r"\u3041-\u3096\u309D-\u309F\u30A1-\u30FA\u30FD-\u30FF\uFF66-\uFF9F"
_KANA_RE = re.compile(f"[{_KANA_CLASS}]")
_COMPARE_STRIP_RE = re.compile(r"[\s\W_—―…・。、！？!?,.\-「」『』（）()“”‘’]+")
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_LOCAL_HEADER_RE = re.compile(
    r"^\s*(?:【(?:待翻译台词|待翻译文本|翻译结果|译文)】|翻译结果\s*[：:]|译文\s*[：:])\s*\n?",
    re.I,
)
_LEADING_ROLE_RE = re.compile(
    r"^\s*(?:男|女|男性|女性|男优|女优|スタッフ|撮影者|カメラマン|"
    r"S\d{1,3}|SPEAKER_?\d{1,3}|[A-Za-z][A-Za-z ._-]{0,16})\s*[：:]\s*",
    re.I,
)
_WRAP_QUOTES: tuple[tuple[str, str], ...] = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
)

_TONE_RULE_DEFAULT = (
    "语域和情绪强度跟随原句：露骨、粗俗或亲昵的原文如实表达；"
    "不因为题材自行加强语气，也不把普通对白改配色情化。"
)

_SYSTEM_PROMPT = (
    "你是专业日语字幕译者，目标语言是{target_lang}。\n"
    "优先级：原文含义完整准确 > 用户词汇表 > 原句语气与口吻 > 简洁和显示格式。\n"
    "保留否定、条件、程度、时间、数量以及谁对谁做什么；不为了缩短字幕省略关键信息。"
    "上下文只用于消歧与衔接，不补写原文没有的人物、动作、关系或确定性，不替语音识别改原文。\n"
    "{tone_rule}\n"
    "逐条翻译：每个 requested id 返回一条，只表达本单元的原文，不把别条内容搬进来，不改时间轴。\n"
    "带 cont_prev / cont_next 的条目是长句按原文分句后的相邻单元：按上下文译成能衔接的半句，"
    "各自都不要补成完整句。\n"
    '只输出合法 JSON：{{"translations":[{{"id":0,"text":"..."}}]}}；不要 Markdown、不要解释。'
)


class TranslateError(RuntimeError):
    """翻译阶段失败（调用方按任务失败处理）。"""


@dataclass(frozen=True)
class GlossaryEntry:
    source: str
    target: str
    is_auto: bool = False


@dataclass
class TranslateSettings:
    backend: str = "llamacpp"
    target_lang: str = DEFAULT_TARGET_LANG
    style: str = ""
    glossary: str = ""
    term_male: str = ""
    term_female: str = ""
    timeout_s: int = 300
    cache_enabled: bool = True
    # openai
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    api_batch_size: int = 40
    api_json_schema: bool = True
    # llamacpp
    server_path: str = ""
    model_path: str = ""
    ctx_size: int = 4096
    parallel: int = 1
    startup_timeout_s: int = 300
    llama_extra_args: list[str] = field(default_factory=list)
    local_batch_size: int = 12

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "TranslateSettings":
        t = cfg.get("translate") or {}

        def s(key: str, default: str = "") -> str:
            v = t.get(key)
            return str(v).strip() if v is not None else default

        def i(key: str, default: int) -> int:
            try:
                return int(t.get(key, default))
            except (TypeError, ValueError):
                return default

        backend = (s("backend", "llamacpp") or "llamacpp").lower()
        base_url = s("openai.base_url")
        api_key = s("openai.api_key") or os.environ.get("JAVSCRIBE_LLM_API_KEY", "").strip()
        model = s("openai.model")
        role = provider_lib.resolve_role(cfg, provider_lib.ROLE_TRANSLATION)
        if role is not None:
            backend = "openai"
            base_url = role.api_root
            api_key = role.api_key
            model = role.model
        return cls(
            backend=backend,
            target_lang=s("target_lang", DEFAULT_TARGET_LANG) or DEFAULT_TARGET_LANG,
            style=s("style"),
            glossary=str(t.get("glossary") or ""),
            term_male=s("term_male"),
            term_female=s("term_female"),
            timeout_s=max(5, i("timeout_s", 300)),
            cache_enabled=bool(t.get("cache_enabled", True)),
            base_url=base_url,
            api_key=api_key,
            model=model,
            api_batch_size=max(1, min(200, i("openai.batch_size", 40))),
            api_json_schema=bool(t.get("openai.json_schema", True)),
            server_path=s("llamacpp.server_path") or os.environ.get("JAVSCRIBE_LLAMA_SERVER", "").strip(),
            model_path=s("llamacpp.model_path") or os.environ.get("JAVSCRIBE_LLAMA_MODEL", "").strip(),
            ctx_size=max(512, min(131072, i("llamacpp.ctx_size", 4096))),
            parallel=max(1, min(16, i("llamacpp.parallel", 1))),
            startup_timeout_s=max(10, min(1800, i("llamacpp.startup_timeout_s", 300))),
            llama_extra_args=[str(x) for x in (t.get("llamacpp.extra_args") or []) if str(x).strip()],
            local_batch_size=max(1, min(60, i("llamacpp.batch_size", 12))),
        )

    @property
    def cache_identity(self) -> str:
        """翻译缓存的模型/提示词身份（与逐条原文一起做键）。"""
        if self.backend == "llamacpp":
            model = self.model_path
            return f"local|{model}|{self.target_lang}|{self.style}|{self.glossary}|{self.term_male}|{self.term_female}"
        return f"api|{self.base_url}|{self.model}|{self.target_lang}|{self.style}|{self.glossary}|{self.term_male}|{self.term_female}"


# ---------------------------------------------------------------------------
# 术语表 / 文本处理
# ---------------------------------------------------------------------------
def normalize_style_text(raw: str) -> str:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    return " ".join(ln.strip() for ln in text.split("\n") if ln.strip())


def normalize_term_text(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def parse_glossary(raw: str) -> list[GlossaryEntry]:
    text = str(raw or "").strip()
    if not text:
        return []
    chunks = text.splitlines() if "\n" in text else re.split(r"[,，;；]+", text)
    entries: list[GlossaryEntry] = []
    seen: set[str] = set()
    for chunk in chunks:
        item = chunk.strip()
        if not item or item.startswith("#"):
            continue
        sep = re.search(r"\s*(?:->|=>|=|＝|→|:|：|-)\s*", item)
        if sep is None:
            continue
        src_group = item[: sep.start()].strip()
        dst = item[sep.end():].strip()
        if not dst:
            continue
        for src in re.split(r"\s*[/／]\s*", src_group):
            src_clean = src.strip()
            if src_clean and src_clean not in seen:
                seen.add(src_clean)
                entries.append(GlossaryEntry(source=src_clean, target=dst, is_auto=False))
    return entries


def resolve_glossary(settings: TranslateSettings) -> list[GlossaryEntry]:
    entries = parse_glossary(settings.glossary)
    if not is_chinese_target(settings.target_lang):
        return entries
    seen = {e.source for e in entries}
    male = normalize_term_text(settings.term_male)
    female = normalize_term_text(settings.term_female)
    if male:
        for root in AUTO_TERM_ROOTS_MALE:
            if root not in seen:
                seen.add(root)
                entries.append(GlossaryEntry(source=root, target=male, is_auto=True))
    if female:
        for root in AUTO_TERM_ROOTS_FEMALE:
            if root not in seen:
                seen.add(root)
                entries.append(GlossaryEntry(source=root, target=female, is_auto=True))
    return entries


def format_glossary(entries: list[GlossaryEntry]) -> str:
    return "\n".join(f"{e.source} 翻译成 {e.target}" for e in entries)


def _match_glossary(text: str, entries: list[GlossaryEntry]) -> list[GlossaryEntry]:
    if not text or not entries:
        return []
    custom = [e for e in entries if not e.is_auto]
    auto = [e for e in entries if e.is_auto]
    matched: list[GlossaryEntry] = []
    masked = text
    for e in sorted(custom, key=lambda x: len(x.source), reverse=True):
        if e.source in masked:
            matched.append(e)
            masked = masked.replace(e.source, " ")
    for e in auto:
        if e.source in masked:
            matched.append(e)
    return matched


def is_chinese_target(target_lang: str) -> bool:
    norm = (target_lang or "").strip().lower()
    return any(tok in norm for tok in ("中文", "chinese", "简体", "繁體", "繁体", "zh"))


def map_hymt_target_lang(target_lang: str) -> tuple[str, bool]:
    """目标语言标签 → Hy-MT3 模板里的语言名与是否使用中文提示词。"""
    raw = (target_lang or "").strip() or DEFAULT_TARGET_LANG
    low = raw.lower()
    if any(t in raw for t in ("繁體", "繁体")) or any(t in low for t in ("traditional", "zh-tw", "zh-hk", "zh-tr")):
        return ("繁体中文", True)
    if any(t in raw for t in ("中文", "简体")) or low in ("zh", "zh-cn", "zh-hans", "chinese"):
        return ("中文", True)
    if low in ("english", "en", "en-us", "en-gb") or raw == "英语":
        return ("English", False)
    return (raw, False)


def _strip_think(raw: str) -> str:
    cleaned = _THINK_RE.sub("", raw or "")
    close = cleaned.lower().rfind("</think>")
    if close != -1:
        cleaned = cleaned[close + len("</think>"):]
    return cleaned.strip()


def _strip_outer_quotes(text: str) -> str:
    cleaned = text
    while len(cleaned) >= 2:
        matched = False
        for left, right in _WRAP_QUOTES:
            if cleaned.startswith(left) and cleaned.endswith(right):
                inner = cleaned[len(left): len(cleaned) - len(right)].strip()
                if left not in inner and right not in inner:
                    cleaned = inner
                    matched = True
                    break
        if not matched:
            break
    return cleaned


def normalize_translated_line(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"^(?:Translation|Original)>\s*", "", cleaned, flags=re.I)
    cleaned = _strip_outer_quotes(cleaned)
    lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]
    if not lines:
        return None
    # 双人同时说话的两行 `— ` 结构原样保留；其余多行并成一行
    if len(lines) == 2 and all(ln.startswith(("—", "―", "-")) for ln in lines):
        return "\n".join(lines)
    joined = re.sub(r"[ \t]+", " ", " ".join(lines)).strip()
    joined = _LEADING_ROLE_RE.sub("", joined, count=1).strip()
    return joined or None


def is_source_echo(ja: str, tr: str) -> bool:
    src = _COMPARE_STRIP_RE.sub("", str(ja or ""))
    dst = _COMPARE_STRIP_RE.sub("", str(tr or ""))
    if not src or not dst:
        return False
    if src == dst and len(src) >= 2:
        return bool(_KANA_RE.search(src)) or len(src) >= 5
    return False


def has_residual_kana(tr: str, target_lang: str) -> bool:
    if not tr:
        return False
    if "日本" in target_lang or target_lang.lower().startswith("ja"):
        return False
    return bool(_KANA_RE.search(tr))


def check_cue_issues(ja: str, tr: Optional[str], target_lang: str,
                     glossary: list[GlossaryEntry]) -> list[str]:
    if tr is None or not tr.strip():
        return ["empty"]
    issues: list[str] = []
    if is_source_echo(ja, tr):
        issues.append("echo")
    if has_residual_kana(tr, target_lang):
        issues.append("kana")
    custom = [e for e in glossary if not e.is_auto]
    auto = [e for e in glossary if e.is_auto]
    missing = False
    for e in custom:
        if e.source in ja and e.target not in tr:
            missing = True
            break
    if not missing and auto:
        masked = ja
        for e in sorted(custom, key=lambda x: len(x.source), reverse=True):
            if e.source in masked:
                masked = masked.replace(e.source, " ")
        for e in auto:
            if e.source in masked and e.target not in tr:
                missing = True
                break
    if missing:
        issues.append("glossary")
    return issues


def _repair_hint(issues: list[str], glossary: list[GlossaryEntry], ja: str) -> str:
    parts: list[str] = []
    if "empty" in issues:
        parts.append("上一条译文为空，请重新翻译并给出完整句子")
    if "echo" in issues:
        parts.append("上一条几乎照抄日文原文，请译为目标语言")
    if "kana" in issues:
        parts.append("上一条仍含日文假名，请完整译为目标语言")
    if "glossary" in issues:
        need = [e.target for e in _match_glossary(ja, glossary) if e.source in ja]
        if need:
            parts.append("必须使用指定译名：" + "、".join(dict.fromkeys(need)))
    return "；".join(parts)


# ---------------------------------------------------------------------------
# 批量规划
# ---------------------------------------------------------------------------
def plan_translation_batches(
    cues: list[dict[str, Any]],
    pending: list[int],
    *,
    max_items: int,
    max_chars: int,
    max_gap_s: Optional[float] = None,
) -> list[list[int]]:
    if not pending:
        return []
    batches: list[list[int]] = []
    cur: list[int] = []
    cur_chars = 0
    for idx in pending:
        ja_len = len(str(cues[idx].get("text", "")))
        keep_connected = (
            bool(cur) and cur[-1] == idx - 1
            and bool(cues[idx].get("continues_from_previous"))
            and len(cur) < max_items + 4
        )
        scene_break = False
        if cur and not keep_connected and max_gap_s and max_gap_s > 0:
            prev_cue, cue = cues[cur[-1]], cues[idx]
            try:
                if float(cue.get("start", 0.0)) - float(prev_cue.get("end", 0.0)) > max_gap_s:
                    scene_break = True
            except (TypeError, ValueError):
                pass
        if cur and not keep_connected and (scene_break or len(cur) >= max_items or cur_chars + ja_len > max_chars):
            batches.append(cur)
            cur, cur_chars = [], 0
        cur.append(idx)
        cur_chars += ja_len
    if cur:
        batches.append(cur)
    return batches


# ---------------------------------------------------------------------------
# 本地 Hy-MT3 提示词（分隔符批 / 单句上下文）
# ---------------------------------------------------------------------------
def build_local_delimiter_messages(
    cues: list[dict[str, Any]],
    ids: list[int],
    *,
    target_lang: str,
    glossary: list[GlossaryEntry],
    style: str,
) -> list[dict[str, str]]:
    official_lang, use_zh = map_hymt_target_lang(target_lang)
    norm_style = normalize_style_text(style)
    lines = [str(cues[i].get("text", "")).strip() for i in ids]
    joined = f"\n{LOCAL_BATCH_DELIMITER}\n".join(lines)
    matched = _match_glossary("\n".join(lines), glossary)
    has_dual = any("\n" in ln and ln.startswith(("—", "―", "-")) for ln in lines)
    parts: list[str] = []
    if use_zh:
        if matched:
            parts.append("参考下面的翻译：\n" + format_glossary(matched))
        instr = [
            f"请将以下连续影视对白字幕准确翻译为自然{official_lang}口语。",
            f"你必须在译文中保留等量的分隔符 `{LOCAL_BATCH_DELIMITER}`，不可遗漏、合并或改变该符号，"
            "只输出翻译结果，不要额外解释。",
        ]
        if norm_style:
            instr.append(f"注意翻译的风格要严格符合【{norm_style}】。")
        if has_dual:
            instr.append("含两行 `— ` 的双人同时对白请保持两行 `— ` 格式。")
        parts.append("\n".join(instr) + "\n\n" + joined)
    else:
        if matched:
            parts.append("Reference the following translations:\n" + format_glossary(matched))
        instr = [
            f"Please accurately translate the following consecutive dialogue subtitles into natural {official_lang}.",
            f"You must retain the exact same number of delimiters `{LOCAL_BATCH_DELIMITER}` in the translation. "
            "Do not omit, merge or alter this symbol. Only output the translated result.",
        ]
        if norm_style:
            instr.append(f"The translation style must strictly conform to [{norm_style}].")
        if has_dual:
            instr.append("Keep two-line `— ` simultaneous dialogue lines as two `— ` lines.")
        parts.append("\n".join(instr) + "\n\n" + joined)
    return [{"role": "user", "content": "\n\n".join(parts)}]


def parse_local_delimiter_reply(raw: str, ids: list[int]) -> dict[int, str]:
    cleaned = _strip_think(raw)
    if not cleaned:
        raise TranslateError("本地翻译返回了空内容")
    parts = cleaned.split(LOCAL_BATCH_DELIMITER)
    if len(parts) != len(ids):
        raise TranslateError(f"本地分隔符条数不匹配（期望 {len(ids)}，实际 {len(parts)}）")
    out: dict[int, str] = {}
    for idx, part in zip(ids, parts):
        norm = normalize_translated_line(part)
        if norm is None:
            raise TranslateError(f"本地分隔符译文第 {idx} 条为空")
        out[int(idx)] = norm
    return out


def build_local_single_messages(
    cues: list[dict[str, Any]],
    cue_idx: int,
    *,
    target_lang: str,
    glossary: list[GlossaryEntry],
    style: str,
    repair_hint: str = "",
    radius: int = 3,
    max_gap_s: float = LOCAL_SCENE_GAP_S,
) -> list[dict[str, str]]:
    """单句（带前后文）提示词：Hy-MT3 官方 Context + 口语字幕模板。"""
    official_lang, use_zh = map_hymt_target_lang(target_lang)
    norm_style = normalize_style_text(style)
    cue = cues[cue_idx]
    src = str(cue.get("text", "")).strip()
    prev_lines: list[str] = []
    next_lines: list[str] = []
    has_times = "start" in cue and "end" in cue
    cur_start = float(cue.get("start", 0.0))
    prev_chars = 0
    for k in range(cue_idx - 1, max(-1, cue_idx - radius - 1), -1):
        other = cues[k]
        if has_times and "end" in other and cur_start - float(other.get("end", 0.0)) > max_gap_s:
            break
        txt = str(other.get("text", "")).strip()
        if prev_chars + len(txt) > 240:
            break
        prev_lines.append(txt)
        prev_chars += len(txt)
        if has_times and "start" in other:
            cur_start = float(other.get("start", 0.0))
    prev_lines.reverse()
    cur_end = float(cue.get("end", 0.0))
    next_chars = 0
    for k in range(cue_idx + 1, min(len(cues), cue_idx + radius + 1)):
        other = cues[k]
        if has_times and "start" in other and float(other.get("start", 0.0)) - cur_end > max_gap_s:
            break
        txt = str(other.get("text", "")).strip()
        if next_chars + len(txt) > 240:
            break
        next_lines.append(txt)
        next_chars += len(txt)
        if has_times and "end" in other:
            cur_end = float(other.get("end", 0.0))

    matched = _match_glossary(src, glossary)
    has_dual = "\n" in src and src.startswith(("—", "―", "-"))
    is_cont = bool(cue.get("continues_from_previous") or cue.get("continues_into_next"))
    has_bg = bool(prev_lines or next_lines)
    parts: list[str] = []
    if use_zh:
        if has_bg:
            bg = ["【上下文对白】"]
            if prev_lines:
                bg.append("前文：\n" + "\n".join(prev_lines))
            if next_lines:
                bg.append("后文：\n" + "\n".join(next_lines))
            parts.append("\n".join(bg))
        if matched:
            parts.append("参考下面的翻译：\n" + format_glossary(matched))
        if has_bg:
            instr = [
                f"请结合上下文对话场景，将下方【待翻译台词】翻译为自然的{official_lang}影视字幕口语。"
                "按说话人的语气和真实含义意译，只输出这一句的翻译结果，不要翻译上下文，不要额外解释。"
            ]
        else:
            instr = [f"请将以下台词翻译为自然的{official_lang}影视字幕口语，只输出翻译后的结果，不要额外解释。"]
        if norm_style:
            instr.append(f"注意翻译的风格要严格符合【{norm_style}】。")
        if has_dual:
            instr.append("保留原有的两行 `— ` 双人对白格式。")
        if is_cont:
            instr.append("本条是长句切分后的片段，请按上下文只译出本片段对应的半句，不要补入相邻片段的内容。")
        if repair_hint:
            instr.append(repair_hint)
        parts.append("\n".join(instr))
        parts.append(f"【待翻译台词】\n{src}" if has_bg else src)
    else:
        if has_bg:
            bg = ["[Context Dialogue]"]
            if prev_lines:
                bg.append("Previous:\n" + "\n".join(prev_lines))
            if next_lines:
                bg.append("Next:\n" + "\n".join(next_lines))
            parts.append("\n".join(bg))
        if matched:
            parts.append("Reference the following translations:\n" + format_glossary(matched))
        instr = [
            f"Translate the following dialogue line into natural spoken {official_lang} subtitles. "
            "Output ONLY the translated result without any additional explanation."
        ]
        if has_bg:
            instr = [
                f"Taking the dialogue context into consideration, translate [Target Line] into natural spoken "
                f"{official_lang} subtitles. Output ONLY the translation of [Target Line]."
            ]
        if norm_style:
            instr.append(f"The translation style must strictly conform to [{norm_style}].")
        if has_dual:
            instr.append("Keep the two-line `— ` simultaneous dialogue format.")
        if is_cont:
            instr.append("This line is a split clause fragment; translate only this clause.")
        if repair_hint:
            instr.append(repair_hint)
        parts.append("\n".join(instr))
        parts.append(f"[Target Line]\n{src}" if has_bg else src)
    return [{"role": "user", "content": "\n\n".join(parts)}]


def parse_local_single_reply(raw: str) -> str:
    cleaned = _LOCAL_HEADER_RE.sub("", _strip_think(raw))
    norm = normalize_translated_line(cleaned)
    if norm is None:
        raise TranslateError("本地单句翻译返回了空内容")
    return norm


# ---------------------------------------------------------------------------
# OpenAI 兼容 API 提示词
# ---------------------------------------------------------------------------
def build_api_messages(
    cues: list[dict[str, Any]],
    ids: list[int],
    *,
    target_lang: str,
    glossary: list[GlossaryEntry],
    style: str,
    repair_hint: str = "",
) -> list[dict[str, str]]:
    norm_style = normalize_style_text(style)
    tone_rule = _TONE_RULE_DEFAULT
    if norm_style:
        tone_rule += f" 本次风格要求：{norm_style}"
    system = _SYSTEM_PROMPT.format(target_lang=target_lang, tone_rule=tone_rule)
    matched = _match_glossary("\n".join(str(cues[i].get("text", "")) for i in ids), glossary)
    if matched:
        system += "\n\n以下词汇表必须严格遵守，不得自行创造译名：\n" + format_glossary(matched)
    items = []
    for i in ids:
        c = cues[i]
        items.append({
            "id": int(i),
            "ja": str(c.get("text", "")).strip(),
            "cont_prev": bool(c.get("continues_from_previous")),
            "cont_next": bool(c.get("continues_into_next")),
        })
    task = f"requested_ids = {json.dumps(ids, ensure_ascii=False)}\n请只翻译这些 id 对应的条目，恰好 {len(ids)} 条。"
    if repair_hint:
        task += f"\n【复译要求】{repair_hint}"
    user = "【字幕条目】\n" + json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":")) + "\n\n" + task
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_api_reply(raw: str, ids: list[int]) -> dict[int, str]:
    cleaned = _strip_think(raw)
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
    if not cleaned:
        raise TranslateError("翻译模型返回了空内容")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise TranslateError(f"翻译模型返回的不是合法 JSON：{exc.msg}") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("translations"), list):
        raise TranslateError('翻译模型 JSON 缺少 {"translations": [...]} 结构')
    expected = {int(i) for i in ids}
    out: dict[int, str] = {}
    for item in parsed["translations"]:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if isinstance(raw_id, bool):
            idx = None
        elif isinstance(raw_id, int):
            idx = raw_id
        elif isinstance(raw_id, str) and raw_id.isdigit():
            idx = int(raw_id)
        else:
            idx = None
        if idx is None or idx not in expected:
            raise TranslateError(f"翻译模型返回了越界或未知的字幕 ID：{raw_id!r}")
        if idx in out:
            raise TranslateError(f"翻译模型返回了重复的字幕 ID：{idx}")
        norm = normalize_translated_line(item.get("text"))
        if norm is not None:
            out[idx] = norm
    # 漏掉的条目留给调用方按条重翻（不影响同批其它有效译文）
    return out


# ---------------------------------------------------------------------------
# 传输
# ---------------------------------------------------------------------------
def _post_json(url: str, payload: dict[str, Any], *, api_key: str = "", timeout_s: int = 300,
               local: bool = False, cancel_check: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    deadline = time.time() + max(5, int(timeout_s))
    while True:
        if cancel_check is not None and cancel_check():
            raise TranslateError("翻译已取消")
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TranslateError("翻译请求超时")
        try:
            with opener.open(req, timeout=min(remaining, 30.0)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise TranslateError(f"翻译服务返回 HTTP {exc.code}: {detail}") from exc
        except (socket.timeout, TimeoutError, urllib.error.URLError, OSError):
            if time.time() >= deadline:
                raise TranslateError("翻译请求超时") from None
            time.sleep(0.5)
    choices = data.get("choices") or []
    if not choices:
        raise TranslateError("翻译服务返回了空 choices")
    first = choices[0] or {}
    if str(first.get("finish_reason") or "").lower() == "length":
        raise TranslateError("翻译输出达到长度上限被截断")
    msg = first.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return {"content": str(content or ""), "finish_reason": first.get("finish_reason") or ""}


def _api_endpoint(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise TranslateError("未配置 translate.openai.base_url（API 翻译服务地址）")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or re.search(r"/v\d+(?:beta)?$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _openai_chat(messages: list[dict[str, str]], *, ids: list[int], settings: TranslateSettings,
                 cancel_check: Optional[Callable[[], bool]] = None) -> str:
    if not settings.model:
        raise TranslateError("未配置 translate.openai.model（API 翻译模型名）")
    payload: dict[str, Any] = {
        "model": settings.model,
        "messages": messages,
        "temperature": 0.3,
    }
    if settings.api_json_schema:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "subtitle_translations",
                "strict": True,
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "translations": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "id": {"type": "integer", "enum": [int(i) for i in ids]},
                                    "text": {"type": "string"},
                                },
                                "required": ["id", "text"],
                            },
                        },
                    },
                    "required": ["translations"],
                },
            },
        }
    else:
        payload["response_format"] = {"type": "json_object"}
    result = _post_json(_api_endpoint(settings.base_url), payload, api_key=settings.api_key,
                        timeout_s=settings.timeout_s, cancel_check=cancel_check)
    return result["content"]


def _llama_chat(messages: list[dict[str, str]], *, url: str, grammar: str = "",
                max_tokens: int = 1024, timeout_s: int = 300,
                cancel_check: Optional[Callable[[], bool]] = None) -> str:
    payload: dict[str, Any] = {
        "model": "hy-mt3-7b",
        "messages": messages,
        "temperature": 0.7,
        "top_p": 0.6,
        "top_k": 20,
        "repeat_penalty": 1.05,
        "max_tokens": max(64, int(max_tokens)),
    }
    if grammar:
        payload["grammar"] = grammar
    result = _post_json(url, payload, timeout_s=timeout_s, local=True, cancel_check=cancel_check)
    return result["content"]


# ---------------------------------------------------------------------------
# 本地 llama-server 生命周期
# ---------------------------------------------------------------------------
class LocalLlamaServer:
    """按任务启动本地 llama-server，翻译完成后退出。"""

    def __init__(self, settings: TranslateSettings, log: Optional[Callable[[str], None]] = None) -> None:
        self.s = settings
        self.log = log or (lambda _s: None)
        self.proc: Optional[subprocess.Popen] = None
        self.base_url = ""

    def _resolve_server(self) -> str:
        cand = self.s.server_path or shutil.which("llama-server") or ""
        if cand and Path(cand).is_file():
            return cand
        raise TranslateError(
            "未找到 llama-server：请配置 translate.llamacpp.server_path 或把它加入 PATH"
        )

    def __enter__(self) -> "LocalLlamaServer":
        server = self._resolve_server()
        model = Path(self.s.model_path).expanduser()
        if not self.s.model_path or not model.is_file():
            raise TranslateError(f"本地翻译模型不存在：{self.s.model_path or '未配置 translate.llamacpp.model_path'}")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cmd = [
            server, "--host", "127.0.0.1", "--port", str(port),
            "-m", str(model), "-c", str(self.s.ctx_size), "-np", str(self.s.parallel),
            "-ngl", "999", "--no-webui", *self.s.llama_extra_args,
        ]
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        self.log(f"[translate] 启动本地 llama-server 端口 {port}")
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            )
        except OSError as exc:
            raise TranslateError(f"启动 llama-server 失败：{exc}") from exc
        self.base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + self.s.startup_timeout_s
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise TranslateError(f"llama-server 启动失败（退出码 {self.proc.returncode}）")
            try:
                with opener.open(self.base_url + "/health", timeout=2.0) as resp:
                    if resp.status == 200:
                        return self
            except Exception:
                time.sleep(0.3)
        self.stop()
        raise TranslateError(f"llama-server 加载超时（>{self.s.startup_timeout_s}s）")

    def stop(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def __exit__(self, *exc: object) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------
def translate_cues(
    cues: list[dict[str, Any]],
    settings: TranslateSettings,
    *,
    cache: Any = None,
    log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> list[str]:
    logf = log or (lambda _s: None)
    if not cues:
        return []
    backend = settings.backend
    if backend not in ("llamacpp", "openai"):
        raise TranslateError(f"不支持的翻译后端：{backend}")
    if backend == "openai" and not settings.base_url:
        raise TranslateError("未配置 translate.openai.base_url（API 翻译服务地址）")
    if backend == "openai" and not settings.model:
        raise TranslateError("未配置 translate.openai.model（API 翻译模型名）")

    glossary = resolve_glossary(settings)
    results: list[str] = [""] * len(cues)
    pending: list[int] = []
    for idx, cue in enumerate(cues):
        text = str(cue.get("text", "")).strip()
        if not text:
            results[idx] = ""
            continue
        if settings.cache_enabled and cache is not None:
            key = _cache_key(settings, text)
            hit = cache.trans_get(key)
            if hit is not None:
                results[idx] = hit
                continue
        pending.append(idx)
    if not pending:
        return results

    if backend == "llamacpp":
        max_items = settings.local_batch_size
        max_chars = 1200
        max_gap: Optional[float] = LOCAL_SCENE_GAP_S
    else:
        max_items = settings.api_batch_size
        max_chars = 6000
        max_gap = None
    batches = plan_translation_batches(cues, pending, max_items=max_items, max_chars=max_chars, max_gap_s=max_gap)
    done = len(cues) - len(pending)

    def emit(message: str) -> None:
        if on_progress is not None:
            on_progress(min(1.0, done / max(1, len(cues))), message)

    server_cm: Optional[LocalLlamaServer] = LocalLlamaServer(settings, logf) if backend == "llamacpp" else None
    try:
        if server_cm is not None:
            server_cm.__enter__()
        local_url = (server_cm.base_url + "/v1/chat/completions") if server_cm is not None else ""

        for b_idx, ids in enumerate(batches, 1):
            if cancel_check is not None and cancel_check():
                raise TranslateError("翻译已取消")
            emit(f"翻译中 {done}/{len(cues)}（第 {b_idx}/{len(batches)} 批）")
            got: dict[int, str] = {}
            last_error = ""
            for attempt in range(2):
                try:
                    if backend == "llamacpp":
                        msgs = build_local_delimiter_messages(
                            cues, ids, target_lang=settings.target_lang, glossary=glossary, style=settings.style,
                        )
                        src_chars = sum(len(str(cues[i].get("text", ""))) for i in ids)
                        budget = max(256, min(4096, int(src_chars * 2.4) + 16 * len(ids) + 64))
                        raw = _llama_chat(msgs, url=local_url, max_tokens=budget,
                                          timeout_s=settings.timeout_s, cancel_check=cancel_check)
                        got = parse_local_delimiter_reply(raw, ids)
                    else:
                        msgs = build_api_messages(
                            cues, ids, target_lang=settings.target_lang, glossary=glossary, style=settings.style,
                            repair_hint=(f"上一次输出不符合要求：{last_error}" if attempt else ""),
                        )
                        raw = _openai_chat(msgs, ids=ids, settings=settings, cancel_check=cancel_check)
                        got = parse_api_reply(raw, ids)
                    last_error = ""
                    break
                except TranslateError as exc:
                    last_error = str(exc)
                    logf(f"[translate] 批次 {b_idx} 第 {attempt + 1} 次失败：{last_error}")
            if not got:
                # 整批失败 → 逐条带上下文重试
                got = {}

            # 逐条校验；不合格的单独重翻（最多 2 次）
            for idx in ids:
                src = str(cues[idx].get("text", "")).strip()
                tr = got.get(idx)
                issues = check_cue_issues(src, tr, settings.target_lang, glossary)
                if issues:
                    tr = _repair_single(
                        cues, idx, tr, issues, settings, glossary, backend, local_url, logf, cancel_check,
                    )
                if not tr:
                    tr = src
                    logf(f"[translate] 第 {idx} 条重翻后仍为空，保留原文")
                results[idx] = tr
                if settings.cache_enabled and cache is not None and tr and tr != src:
                    cache.trans_put(_cache_key(settings, src), tr)
                done += 1
            emit(f"已翻译 {done}/{len(cues)}")
    finally:
        if server_cm is not None:
            server_cm.stop()
    return results


def _cache_key(settings: TranslateSettings, text: str) -> str:
    payload = settings.cache_identity + "\n" + text
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _repair_single(
    cues: list[dict[str, Any]],
    idx: int,
    prev: Optional[str],
    issues: list[str],
    settings: TranslateSettings,
    glossary: list[GlossaryEntry],
    backend: str,
    local_url: str,
    logf: Callable[[str], None],
    cancel_check: Optional[Callable[[], bool]],
) -> Optional[str]:
    src = str(cues[idx].get("text", "")).strip()
    hint = _repair_hint(issues, glossary, src)
    current = prev
    for attempt in range(2):
        try:
            if backend == "llamacpp":
                msgs = build_local_single_messages(
                    cues, idx, target_lang=settings.target_lang, glossary=glossary, style=settings.style,
                    repair_hint=hint if attempt else "",
                )
                raw = _llama_chat(msgs, url=local_url, max_tokens=max(64, int(len(src) * 3.0) + 48),
                                  timeout_s=settings.timeout_s, cancel_check=cancel_check)
                current = parse_local_single_reply(raw)
            else:
                msgs = build_api_messages(
                    cues, [idx], target_lang=settings.target_lang, glossary=glossary, style=settings.style,
                    repair_hint=hint if attempt else "",
                )
                raw = _openai_chat(msgs, ids=[idx], settings=settings, cancel_check=cancel_check)
                parsed = parse_api_reply(raw, [idx])
                if idx not in parsed:
                    raise TranslateError("复译未返回该条译文")
                current = parsed[idx]
            left = check_cue_issues(src, current, settings.target_lang, glossary)
            if not left:
                return current
            hint = _repair_hint(left, glossary, src)
        except TranslateError as exc:
            logf(f"[translate] 第 {idx} 条复译失败：{exc}")
    return current
