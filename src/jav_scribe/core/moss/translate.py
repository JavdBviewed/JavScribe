"""Translate Japanese cues into a target language with validation and local retry.

翻译通过「设置 → 模型」里配置的翻译供应商调用（任何 OpenAI 兼容
/chat/completions），结构化 JSON 批量翻译。提示词结构、分隔符批协议与译文
校验做法参考 jav-sub（Apache-2.0），为 JavScribe 独立实现。

统一入口 :func:`translate_cues`，返回与输入等长、逐条对应的译文列表。
译文会做空值、原文回显、假名残留、术语漏用检查；不合格的条目单独
带上下文重翻，最多两次，仍失败则保留原文并写日志，保证条数不变。
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .. import providers as provider_lib

DEFAULT_TARGET_LANG = "简体中文"

# 中文默认部位译词（可选）对应的常见假名写法。显式术语表优先。
AUTO_TERM_ROOTS_MALE: tuple[str, ...] = ("ちんぽ", "チンポ", "ちんちん", "チンチン")
AUTO_TERM_ROOTS_FEMALE: tuple[str, ...] = ("まんこ", "マンコ")

_KANA_CLASS = r"\u3041-\u3096\u309D-\u309F\u30A1-\u30FA\u30FD-\u30FF\uFF66-\uFF9F"
_KANA_RE = re.compile(f"[{_KANA_CLASS}]")
_COMPARE_STRIP_RE = re.compile(r"[\s\W_—―…・。、！？!?,.\-「」『』（）()“”‘’]+")
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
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
    target_lang: str = DEFAULT_TARGET_LANG
    style: str = ""
    glossary: str = ""
    term_male: str = ""
    term_female: str = ""
    timeout_s: int = 300
    cache_enabled: bool = True
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    api_batch_size: int = 40
    api_json_schema: bool = True

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "TranslateSettings":
        t = cfg.get("translate") or {}
        role = provider_lib.resolve_role(cfg, provider_lib.ROLE_TRANSLATION)
        if role is None:
            raise TranslateError(
                "未在「设置 → 模型」里配置翻译供应商（翻译用途的供应商与模型）"
            )

        def s(key: str, default: str = "") -> str:
            v = t.get(key)
            return str(v).strip() if v is not None else default

        def i(key: str, default: int) -> int:
            try:
                return int(t.get(key, default))
            except (TypeError, ValueError):
                return default

        return cls(
            target_lang=s("target_lang", DEFAULT_TARGET_LANG) or DEFAULT_TARGET_LANG,
            style=s("style"),
            glossary=str(t.get("glossary") or ""),
            term_male=s("term_male"),
            term_female=s("term_female"),
            timeout_s=max(5, i("timeout_s", 300)),
            cache_enabled=bool(t.get("cache_enabled", True)),
            base_url=role.api_root,
            api_key=role.api_key,
            model=role.model,
            api_batch_size=max(1, min(200, i("openai.batch_size", 40))),
            api_json_schema=bool(t.get("openai.json_schema", True)),
        )

    @property
    def cache_identity(self) -> str:
        """翻译缓存的模型/提示词身份（与逐条原文一起做键）。"""
        return (
            f"api|{self.base_url}|{self.model}|{self.target_lang}|{self.style}|"
            f"{self.glossary}|{self.term_male}|{self.term_female}"
        )


def configured_target_lang(cfg: dict[str, Any]) -> str:
    """目标语言（不要求翻译供应商已配置；ja_only 模式渲染时也要用）。"""
    raw = str((cfg.get("translate") or {}).get("target_lang") or "").strip()
    return raw or DEFAULT_TARGET_LANG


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
               cancel_check: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    opener = urllib.request.build_opener()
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
        raise TranslateError("未配置翻译供应商地址（请到「设置 → 模型」配置翻译用途）")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or re.search(r"/v\d+(?:beta)?$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _openai_chat(messages: list[dict[str, str]], *, ids: list[int], settings: TranslateSettings,
                 cancel_check: Optional[Callable[[], bool]] = None) -> str:
    if not settings.model:
        raise TranslateError("未配置翻译供应商的翻译模型（请到「设置 → 模型」配置翻译用途）")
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
    if not settings.base_url:
        raise TranslateError("未配置翻译供应商地址（请到「设置 → 模型」配置翻译用途）")
    if not settings.model:
        raise TranslateError("未配置翻译供应商的翻译模型（请到「设置 → 模型」配置翻译用途）")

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

    batches = plan_translation_batches(
        cues, pending, max_items=settings.api_batch_size, max_chars=6000, max_gap_s=None,
    )
    done = len(cues) - len(pending)

    def emit(message: str) -> None:
        if on_progress is not None:
            on_progress(min(1.0, done / max(1, len(cues))), message)

    for b_idx, ids in enumerate(batches, 1):
        if cancel_check is not None and cancel_check():
            raise TranslateError("翻译已取消")
        emit(f"翻译中文 {done}/{len(cues)}（第 {b_idx}/{len(batches)} 批）")
        got: dict[int, str] = {}
        last_error = ""
        for attempt in range(2):
            try:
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
                    cues, idx, tr, issues, settings, glossary, logf, cancel_check,
                )
            if not tr:
                tr = src
                logf(f"[translate] 第 {idx} 条重翻后仍为空，保留原文")
            results[idx] = tr
            if settings.cache_enabled and cache is not None and tr and tr != src:
                cache.trans_put(_cache_key(settings, src), tr)
            done += 1
        emit(f"已翻译中文 {done}/{len(cues)}")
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
    logf: Callable[[str], None],
    cancel_check: Optional[Callable[[], bool]],
) -> Optional[str]:
    src = str(cues[idx].get("text", "")).strip()
    hint = _repair_hint(issues, glossary, src)
    current = prev
    for attempt in range(2):
        try:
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
