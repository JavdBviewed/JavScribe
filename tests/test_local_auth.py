"""本地核心接口鉴权与 Host/Origin 防护测试（不需要 GPU/模型）。"""
from __future__ import annotations

import http.client
import json
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.constants import APP_NAME, APP_VERSION  # noqa: E402
from jav_scribe.core.progress_api import ProgressHTTP  # noqa: E402


class _FakeEngine:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.jobs: list = []
        self.paused = False
        self.batch_paused_ids: list = []

    def log(self, _msg: str) -> None:
        pass

    def job_by_id(self, _id: str):
        return None

    def stats(self):
        return {"done": 0, "skipped": 0, "failed": 0}


def _start(td: Path, token: str | None) -> tuple[ProgressHTTP, int]:
    engine = _FakeEngine({"providers": [], "roles": {}, "api": {"key": ""}})
    http = ProgressHTTP(
        engine, host="127.0.0.1", port=0, profile="default",
        inbox_dir=td / "inbox", auth_token=token,
    )
    http.start()
    return http, int(http.server.server_address[1])


def _req(port: int, method: str, path: str, headers: dict[str, str] | None = None,
         body: bytes | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {"raw": raw.decode("utf-8", "replace")}
        return resp.status, data
    finally:
        conn.close()


TOKEN = "test-local-token-0123456789"
AUTH = {"X-JavScribe-Token": TOKEN}


def test_token_required_on_data_and_state_endpoints() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        http, port = _start(Path(td_s), TOKEN)
        try:
            for method, path, body in [
                ("GET", "/health", None),
                ("GET", "/jobs", None),
                ("GET", "/jobs?detail=1", None),
                ("GET", "/providers", None),
                ("GET", "/config", None),
                ("GET", "/metrics", None),
                ("GET", "/ready", None),
                ("GET", "/storage/usage", None),
                ("POST", "/providers/test", b"{}"),
                ("POST", "/providers/test-transcription", b"{}"),
                ("POST", "/providers/test-translation", b"{}"),
                ("POST", "/providers/delete", b"{}"),
                ("POST", "/scan/submit", b"{}"),
                ("POST", "/storage/cleanup", b"{}"),
                ("PUT", "/roles", b"{}"),
                ("PUT", "/config", b'{"values": {}}'),
                ("PUT", "/upload?ext=opus", b"x"),
            ]:
                code, data = _req(port, method, path, body=body)
                assert code == 401, (method, path, code, data)
                assert data.get("ok") is False

            # 错令牌同样拒绝
            code, _ = _req(port, "GET", "/health", headers={"X-JavScribe-Token": "wrong"})
            assert code == 401

            # 正确令牌放行（只读端点抽查）
            code, data = _req(port, "GET", "/health", headers=AUTH)
            assert code == 200 and data["ok"], (code, data)
            assert data["app"] == APP_NAME and data["version"] == APP_VERSION
            assert data["local_core"] is True
            code, data = _req(port, "GET", "/jobs", headers=AUTH)
            assert code == 200 and isinstance(data, list)
            code, data = _req(port, "GET", "/config", headers=AUTH)
            assert code == 200 and data["ok"]
        finally:
            http.stop()


def test_identity_endpoint_is_open_for_handshake_without_leaking_data() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        http, port = _start(Path(td_s), TOKEN)
        try:
            code, data = _req(port, "GET", "/local/identity")
            assert code == 200 and data == {
                "ok": True,
                "app": APP_NAME,
                "version": APP_VERSION,
                "local_core": True,
                "api": 1,
            }
        finally:
            http.stop()


def test_host_and_origin_guards() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        http, port = _start(Path(td_s), TOKEN)
        try:
            # DNS rebinding/外部 Host 拒绝
            code, _ = _req(port, "GET", "/health", headers={**AUTH, "Host": f"evil.example:{port}"})
            assert code == 403
            # 网页跨站 Origin 拒绝（即便带正确令牌）
            code, _ = _req(port, "GET", "/health", headers={**AUTH, "Origin": "http://evil.example"})
            assert code == 403
            # 外部 Origin 访问握手端点也拒绝
            code, _ = _req(port, "GET", "/local/identity", headers={"Origin": "https://evil.example"})
            assert code == 403
            # 本机 Origin / file://（Origin: null）/ 无 Origin 放行
            for origin in (f"http://127.0.0.1:{port}", "null"):
                code, data = _req(port, "GET", "/health", headers={**AUTH, "Origin": origin})
                assert code == 200 and data["ok"], (origin, code, data)
            code, data = _req(port, "GET", "/health", headers={**AUTH, "Host": f"localhost:{port}"})
            assert code == 200 and data["ok"]
        finally:
            http.stop()


def test_non_loopback_bind_is_rejected() -> None:
    engine = _FakeEngine({"providers": [], "roles": {}})
    with pytest.raises(ValueError):
        ProgressHTTP(engine, host="0.0.0.0", port=0, auth_token=TOKEN)


def test_embedded_mode_still_checks_host() -> None:
    """未启用令牌（直接嵌入的测试/脚本）时 Host 防护也必须生效。"""
    with tempfile.TemporaryDirectory() as td_s:
        http, port = _start(Path(td_s), None)
        try:
            code, data = _req(port, "GET", "/health")
            assert code == 200 and data["ok"]
            code, _ = _req(port, "GET", "/health", headers={"Host": f"evil.example:{port}"})
            assert code == 403
        finally:
            http.stop()
