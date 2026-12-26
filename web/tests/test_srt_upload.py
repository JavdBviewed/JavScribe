"""Web 工作台：已有 SRT 上传适配（MockTransport，无真实网络）。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402

from jav_scribe_web.engines.javscribe import JavScribeEngine  # noqa: E402


def test_upload_srt_bypasses_audio():
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content or b""
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/cache/check":
            assert request.url.params.get("ext") == "srt"
            return httpx.Response(200, json={"ok": True, "cached": False})
        if request.method == "PUT" and request.url.path == "/upload":
            assert request.url.params.get("ext") == "srt"
            return httpx.Response(201, json={"ok": True, "job_id": "j1"})
        return httpx.Response(404)

    async def run() -> dict:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            eng = JavScribeEngine("A", "http://svc", "k", client=client)
            return await eng.upload_srt(b"1\n00:00:00,000 --> 00:00:01,000\n\xe3\x81\x82\n", "x.ja.srt")
        finally:
            await client.aclose()

    res = asyncio.run(run())
    assert res == {"job_id": "j1", "cached": False}
    assert any(m == "PUT" and p == "/upload" for m, p, _ in calls)
    assert all("/upload-audio" not in p for _, p, _ in calls)


def test_upload_srt_cache_hit():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/cache/check":
            return httpx.Response(200, json={"ok": True, "cached": True})
        if request.url.path == "/upload/submit":
            return httpx.Response(201, json={"ok": True, "job_id": "j2"})
        return httpx.Response(404)

    async def run() -> dict:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            eng = JavScribeEngine("A", "http://svc", "", client=client)
            return await eng.upload_srt(b"abc", "x.srt")
        finally:
            await client.aclose()

    assert asyncio.run(run()) == {"job_id": "j2", "cached": True}
    assert "PUT /upload" not in calls and "POST /upload/submit" in calls
