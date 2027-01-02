"""模型供应商（OpenAI 兼容接口）：按用途解析配置、列模型、连通测试与音频转写。

单体化后应用不再内置模型推理：每个用途（transcription / translation / proofread）
指向配置里的一个供应商和模型，核心只用标准 OpenAI 兼容接口调用它。
MOSS 等模型的兼容封装由用户自行准备，本模块不关心接口背后的实现。
"""
from __future__ import annotations

import ipaddress
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Optional

ROLE_TRANSCRIPTION = "transcription"
ROLE_TRANSLATION = "translation"
ROLE_PROOFREAD = "proofread"
ROLES = (ROLE_TRANSCRIPTION, ROLE_TRANSLATION, ROLE_PROOFREAD)
ROLE_LABELS = {
    ROLE_TRANSCRIPTION: "转写",
    ROLE_TRANSLATION: "翻译",
    ROLE_PROOFREAD: "校对",
}


class ProviderError(RuntimeError):
    """供应商配置或调用失败（消息可直接展示给用户，不含 Key）。"""


@dataclass
class RoleBinding:
    role: str
    provider_id: str
    provider_name: str
    base_url: str
    api_key: str
    model: str

    @property
    def api_root(self) -> str:
        return api_root(self.base_url)


def api_root(base_url: str) -> str:
    """把用户填写的 Base URL 规整到以 /v1 结尾（已带则不重复追加）。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        return base
    return base + "/v1"


def providers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw = cfg.get("providers")
    if not isinstance(raw, list):
        return []
    return [p for p in raw if isinstance(p, dict)]


def find_provider(cfg: dict[str, Any], provider_id: str) -> Optional[dict[str, Any]]:
    for p in providers(cfg):
        if str(p.get("id") or "") == str(provider_id):
            return p
    return None


def resolve_role(cfg: dict[str, Any], role: str) -> Optional[RoleBinding]:
    """按用途取到可用的供应商绑定；未配置或供应商缺失返回 None。"""
    roles = cfg.get("roles") or {}
    if not isinstance(roles, dict):
        return None
    r = roles.get(role) or {}
    if not isinstance(r, dict):
        return None
    pid = str(r.get("provider") or "").strip()
    model = str(r.get("model") or "").strip()
    if not pid or not model:
        return None
    p = find_provider(cfg, pid)
    if p is None:
        return None
    base = str(p.get("base_url") or "").strip()
    if not base:
        return None
    return RoleBinding(
        role=role,
        provider_id=pid,
        provider_name=str(p.get("name") or ""),
        base_url=base,
        api_key=str(p.get("api_key") or ""),
        model=model,
    )


def _is_local_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h or h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _opener(url: str) -> urllib.request.OpenerDirector:
    host = urllib.parse.urlparse(url).hostname or ""
    # 内网/本机地址不走外网代理（与翻译接口一致）；公网接口沿用系统代理设置
    if _is_local_host(host):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _http_error_message(code: int, detail: str) -> str:
    text = " ".join((detail or "").split())[:200]
    if code == 401:
        return "接口返回 401：API Key 不正确或没有权限"
    if code == 403:
        return "接口返回 403：当前 Key 无权访问该接口"
    if code == 404:
        return "接口返回 404：请检查 Base URL 是否填写正确（通常以 /v1 结尾）"
    if code == 429:
        return "接口返回 429：请求过于频繁或额度不足"
    return f"接口返回 {code}：{text}" if text else f"接口返回 {code}"


def _request(
    url: str,
    *,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[dict[str, str]] = None,
    api_key: str = "",
    timeout: float = 30,
) -> tuple[int, bytes, float]:
    hdrs = dict(headers or {})
    if api_key:
        hdrs.setdefault("Authorization", f"Bearer {api_key}")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    started = time.time()
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), (time.time() - started) * 1000
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read()[:500].decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        raise ProviderError(_http_error_message(exc.code, detail)) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise ProviderError(f"请求超时（{timeout:.0f} 秒）：{urllib.parse.urlparse(url).netloc}") from exc
    except urllib.error.URLError as exc:
        raise ProviderError(f"无法连接接口：{exc.reason}") from exc
    except OSError as exc:
        raise ProviderError(f"无法连接接口：{exc}") from exc


def _parse_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError("接口返回不是合法 JSON，请确认这是 OpenAI 兼容接口") from exc


def list_models(provider: dict[str, Any], *, timeout: float = 15) -> tuple[list[str], float]:
    base = str(provider.get("base_url") or "").strip()
    if not base:
        raise ProviderError("供应商未填写接口地址")
    url = api_root(base) + "/models"
    _, data, latency = _request(
        url, api_key=str(provider.get("api_key") or ""), timeout=timeout,
    )
    payload = _parse_json(data)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) and isinstance(payload, dict):
        items = payload.get("models")
    models: list[str] = []
    if isinstance(items, list):
        for it in items:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("model") or it.get("name")
            else:
                mid = it
            if isinstance(mid, str) and mid.strip() and mid not in models:
                models.append(mid.strip())
    return models, latency


def test_provider(provider: dict[str, Any], *, timeout: float = 15) -> dict[str, Any]:
    """列模型即连通测试；返回 {"ok": True, "models": [...], "latency_ms": n}。"""
    models, latency = list_models(provider, timeout=timeout)
    return {"ok": True, "models": models, "latency_ms": round(latency)}


def _multipart(
    fields: dict[str, str],
    *,
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str,
) -> tuple[bytes, str]:
    boundary = "----javscribe" + uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _parse_segments(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ProviderError("转写接口返回格式不正确")
    raw = payload.get("segments")
    if raw is None and isinstance(payload.get("result"), dict):
        raw = payload["result"].get("segments")
    if not isinstance(raw, list) or not raw:
        raise ProviderError("转写接口没有返回时间段（segments），无法生成字幕；请确认接口支持 verbose_json / 带时间段的返回")
    out: list[dict[str, Any]] = []
    for seg in raw:
        if not isinstance(seg, dict):
            continue
        try:
            start = float(seg.get("start"))
            end = float(seg.get("end"))
        except (TypeError, ValueError):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        out.append({
            "start": start,
            "end": max(end, start),
            "text": text,
            "speaker": str(seg.get("speaker") or ""),
        })
    if not out:
        raise ProviderError("转写接口返回的时间段为空，无法生成字幕")
    return out


def transcribe_audio(
    binding: RoleBinding,
    audio_bytes: bytes,
    *,
    filename: str = "audio.wav",
    content_type: str = "audio/wav",
    language: str = "ja",
    prompt: str = "",
    timeout: float = 300,
) -> list[dict[str, Any]]:
    """把一段音频发给转写供应商，返回 [{start, end, text, speaker}]（相对本段起点）。"""
    fields = {"model": binding.model, "response_format": "verbose_json"}
    if language:
        fields["language"] = language
    if prompt:
        fields["prompt"] = prompt
    body, boundary = _multipart(
        fields, file_field="file", filename=filename, file_bytes=audio_bytes, content_type=content_type,
    )
    url = binding.api_root + "/audio/transcriptions"
    _, data, _ = _request(
        url,
        method="POST",
        body=body,
        headers={"Content-Type": boundary},
        api_key=binding.api_key,
        timeout=timeout,
    )
    return _parse_segments(_parse_json(data))


def chat_text(
    binding: RoleBinding,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
    timeout: float = 300,
) -> str:
    """最小 chat/completions 封装（校对等文本用途）。"""
    body = json.dumps(
        {"model": binding.model, "temperature": temperature, "messages": messages},
        ensure_ascii=False,
    ).encode("utf-8")
    url = binding.api_root + "/chat/completions"
    _, data, _ = _request(
        url,
        method="POST",
        body=body,
        headers={"Content-Type": "application/json"},
        api_key=binding.api_key,
        timeout=timeout,
    )
    payload = _parse_json(data)
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("chat 接口返回格式不正确（缺少 choices[0].message.content）") from exc
    return str(content or "")
