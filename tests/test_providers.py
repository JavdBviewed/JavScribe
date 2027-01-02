"""模型供应商（OpenAI 兼容接口）与 /providers、/roles API 测试（不需要 GPU/模型）。

Run:  python3 tests/test_providers.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core import providers  # noqa: E402
from jav_scribe.core.moss import asr  # noqa: E402
from jav_scribe.core.moss.translate import TranslateSettings  # noqa: E402
from jav_scribe.core.progress_api import ProgressHTTP  # noqa: E402


class _ProviderHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    mode = "ok"

    def log_message(self, _fmt, *_args):  # quiet
        pass

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self._json(404, {"error": "not found"})
            return
        if not (self.headers.get("Authorization") or "").startswith("Bearer "):
            self._json(401, {"error": "unauthorized"})
            return
        self.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": b""})
        self._json(200, {"object": "list", "data": [{"id": "MOSS-Transcribe"}, {"id": "Qwen4-35B-A3B-Uncensored"}]})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": raw})
        if self.path == "/v1/chat/completions":
            self._json(200, {"choices": [{"message": {"content": "你好，中国万岁！"}}]})
            return
        if self.path != "/v1/audio/transcriptions":
            self._json(404, {"error": "not found"})
            return
        if self.mode == "nosegments":
            self._json(200, {"text": "no timestamps"})
            return
        self._json(200, {
            "text": "こんにちは 世界",
            "segments": [
                {"start": 0.0, "end": 2.5, "text": "こんにちは"},
                {"start": 2.5, "end": 5.0, "text": "世界", "speaker": "S1"},
            ],
        })


def _start_provider():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def test_api_root_and_resolve_role() -> None:
    assert providers.api_root("http://h:8000/v1") == "http://h:8000/v1"
    assert providers.api_root("http://h:8000/v1/") == "http://h:8000/v1"
    assert providers.api_root("http://h:8000") == "http://h:8000/v1"
    cfg = {
        "providers": [{"id": "p1", "name": "家里", "base_url": "http://h:8000/v1", "api_key": "k"}],
        "roles": {
            "transcription": {"provider": "p1", "model": "MOSS"},
            "translation": {"provider": "p1", "model": ""},
            "proofread": {"provider": "missing", "model": "x"},
        },
    }
    b = providers.resolve_role(cfg, "transcription")
    assert b is not None and b.model == "MOSS" and b.provider_name == "家里" and b.api_key == "k"
    assert providers.resolve_role(cfg, "translation") is None
    assert providers.resolve_role(cfg, "proofread") is None
    print("  test_api_root_and_resolve_role OK")


def test_list_models_and_transcribe() -> None:
    srv, base = _start_provider()
    try:
        p = {"id": "p1", "name": "家里", "base_url": base, "api_key": "secret"}
        models, latency = providers.list_models(p)
        assert models == ["MOSS-Transcribe", "Qwen4-35B-A3B-Uncensored"], models
        assert latency >= 0

        res = providers.test_provider(p)
        assert res["ok"] is True and "MOSS-Transcribe" in res["models"]

        binding = providers.RoleBinding("transcription", "p1", "家里", base, "secret", "MOSS-Transcribe")
        segs = providers.transcribe_audio(binding, b"RIFFfakewav", filename="chunk-001.wav", language="ja")
        assert len(segs) == 2 and segs[0]["text"] == "こんにちは" and segs[1]["speaker"] == "S1"
        body = _ProviderHandler.calls[-1]["body"]
        assert b'name="model"' in body and b"MOSS-Transcribe" in body
        assert b'name="response_format"' in body and b"verbose_json" in body
        assert b'name="file"; filename="chunk-001.wav"' in body
        assert b"Content-Type: audio/wav" in body
        assert _ProviderHandler.calls[-1]["auth"] == "Bearer secret"

        # 非 wav：文件名扩展名与 multipart Content-Type 按调用方传入
        providers.transcribe_audio(
            binding, b"fLaCfake", filename="chunk-002.flac", content_type="audio/flac", language="ja",
        )
        body_flac = _ProviderHandler.calls[-1]["body"]
        assert b'name="file"; filename="chunk-002.flac"' in body_flac
        assert b"Content-Type: audio/flac" in body_flac

        _ProviderHandler.mode = "nosegments"
        try:
            providers.transcribe_audio(binding, b"RIFFfakewav")
            raise AssertionError("expected ProviderError for missing segments")
        except providers.ProviderError as ex:
            assert "segments" in str(ex)
        finally:
            _ProviderHandler.mode = "ok"
    finally:
        srv.shutdown()
        srv.server_close()
    print("  test_list_models_and_transcribe OK")


def test_translate_settings_use_role() -> None:
    cfg = {
        "providers": [{"id": "p1", "name": "中转", "base_url": "http://relay", "api_key": "k"}],
        "roles": {"translation": {"provider": "p1", "model": "Qwen4"}},
        # 旧字段不再生效（也不要求存在）
        "translate": {"target_lang": "简体中文", "openai.model": "old"},
    }
    s = TranslateSettings.from_cfg(cfg)
    assert s.base_url == "http://relay/v1" and s.model == "Qwen4"
    assert s.api_key == "k" and s.target_lang == "简体中文"
    # 未配置翻译用途 → 明确报错（不回退旧 translate.openai.* 字段）
    old_only = {"providers": [], "roles": {},
                "translate": {"openai.base_url": "http://old/v1", "openai.model": "old"}}
    try:
        TranslateSettings.from_cfg(old_only)
        raise AssertionError("expected TranslateError")
    except Exception as ex:
        assert "设置 → 模型" in str(ex), str(ex)
    print("  test_translate_settings_use_role OK")


def test_asr_provider_path(monkeypatch) -> None:
    srv, base = _start_provider()
    try:
        cfg = {
            "providers": [{"id": "p1", "name": "家里", "base_url": base, "api_key": "k"}],
            "roles": {"transcription": {"provider": "p1", "model": "MOSS-Transcribe"}},
            "transcribe": {"chunk_target_s": 30, "language": "ja", "prompt": ""},
        }
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "video.mp4"
            src.write_bytes(b"")
            wav = td_p / "audio.wav"
            with wave.open(str(wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 16000)  # 1 秒静音
            monkeypatch.setattr(asr, "decode_to_wav", lambda _src, out, **_kw: shutil.copy(wav, out))
            res = asr.transcribe_file(src, cfg)
            assert res["duration_s"] == 1.0
            segs = res["segments"]
            assert len(segs) == 2 and segs[0]["text"] == "こんにちは", segs
            assert segs[1]["speaker"] == "S1"
    finally:
        srv.shutdown()
        srv.server_close()
    print("  test_asr_provider_path OK")


# ---------------------------------------------------------------------------
# /providers 与 /roles API
# ---------------------------------------------------------------------------

class FakeEngine:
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


def _http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def test_providers_api_crud() -> None:
    srv, base = _start_provider()
    try:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            cfg_path = td / "config.json"
            cfg_path.write_text(json.dumps({"profile": "default", "profiles": {"default": {}}}), encoding="utf-8")
            cfg = {"providers": [], "roles": {}, "api": {"key": ""}}
            engine = FakeEngine(cfg)
            http = ProgressHTTP(engine, host="127.0.0.1", port=0, profile="default",
                                inbox_dir=td / "inbox", config_path=cfg_path)
            http.start()
            try:
                url = f"http://127.0.0.1:{http.server.server_address[1]}"

                status, body = _http("POST", url + "/providers", {
                    "name": "家庭中转", "base_url": base, "api_key": "secret-key",
                })
                assert status == 200 and body["ok"] and body["provider"]["has_key"]
                pid = body["provider"]["id"]
                assert body["provider"]["api_key"] == "***"
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                assert saved["profiles"]["default"]["providers"][0]["api_key"] == "secret-key"

                # 编辑时留空 Key 保留原值
                status, body = _http("POST", url + "/providers", {
                    "id": pid, "name": "家庭中转 2", "base_url": base, "api_key": "",
                })
                assert status == 200 and body["provider"]["name"] == "家庭中转 2"
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                assert saved["profiles"]["default"]["providers"][0]["api_key"] == "secret-key"

                status, body = _http("POST", url + "/providers/test", {"id": pid})
                assert status == 200 and body["ok"] and "MOSS-Transcribe" in body["models"], body

                import base64
                status, body = _http("POST", url + "/providers/test-transcription", {
                    "id": pid, "model": "MOSS-Transcribe",
                    "audio_b64": base64.b64encode(b"RIFFfakewav").decode(),
                    "filename": "ja-hello.wav",
                })
                assert status == 200 and body["ok"], body
                assert body["text"] == "こんにちは世界", body
                assert body["segments"][1]["speaker"] == "S1", body
                assert body["latency_ms"] >= 0
                status, body = _http("POST", url + "/providers/test-transcription", {
                    "id": pid, "model": "", "audio_b64": "UklGRg==",
                })
                assert status == 400 and not body["ok"], body
                status, body = _http("POST", url + "/providers/test-transcription", {
                    "id": pid, "model": "MOSS-Transcribe", "audio_b64": "!!!not-base64",
                })
                assert status == 400 and not body["ok"], body

                status, body = _http("POST", url + "/providers/test-translation", {
                    "id": pid, "model": "Qwen4-35B-A3B-Uncensored",
                })
                assert status == 200 and body["ok"], body
                assert body["source"] == "こんにちは、中国万歳!", body
                assert body["text"] == "你好，中国万岁！", body
                assert body["latency_ms"] >= 0
                status, body = _http("POST", url + "/providers/test-translation", {
                    "id": pid, "model": "",
                })
                assert status == 400 and not body["ok"], body
                status, body = _http("POST", url + "/providers/test-translation", {
                    "id": "missing", "model": "x",
                })
                assert status == 404 and not body["ok"], body

                status, body = _http("PUT", url + "/roles", {"roles": {
                    "transcription": {"provider": pid, "model": "MOSS-Transcribe"},
                    "translation": {"provider": pid, "model": "Qwen4-35B-A3B-Uncensored"},
                }})
                assert status == 200 and body["roles"]["transcription"]["model"] == "MOSS-Transcribe"
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                assert saved["profiles"]["default"]["roles"]["translation"]["provider"] == pid

                status, body = _http("GET", url + "/providers")
                assert body["roles"]["transcription"]["provider"] == pid
                assert body["providers"][0]["api_key"] == "***"

                status, body = _http("POST", url + "/providers/delete", {"id": pid})
                assert status == 200 and body["providers"] == []
                assert body["roles"]["transcription"]["provider"] == ""
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                assert saved["profiles"]["default"]["providers"] == []
            finally:
                http.stop()
    finally:
        srv.shutdown()
        srv.server_close()
    print("  test_providers_api_crud OK")


def test_provider_test_does_not_reuse_key_on_base_url_change() -> None:
    """改接口地址测试/保存时不得沿用已存 API Key；同址或仅按 id 才可复用。"""
    srv1, base1 = _start_provider()
    srv2, base2 = _start_provider()
    try:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            cfg_path = td / "config.json"
            cfg_path.write_text(json.dumps({"profile": "default", "profiles": {"default": {}}}), encoding="utf-8")
            cfg = {"providers": [], "roles": {}, "api": {"key": ""}}
            engine = FakeEngine(cfg)
            http = ProgressHTTP(engine, host="127.0.0.1", port=0, profile="default",
                                inbox_dir=td / "inbox", config_path=cfg_path)
            http.start()
            try:
                url = f"http://127.0.0.1:{http.server.server_address[1]}"
                status, body = _http("POST", url + "/providers", {
                    "name": "家庭中转", "base_url": base1, "api_key": "secret-key",
                })
                assert status == 200 and body["ok"], body
                pid = body["provider"]["id"]

                # 改地址 + 不带新 Key → 拒绝，且不会向新地址发任何请求
                _ProviderHandler.calls.clear()
                status, body = _http("POST", url + "/providers/test", {
                    "id": pid, "base_url": base2,
                })
                assert status == 400 and not body["ok"], (status, body)
                assert _ProviderHandler.calls == [], _ProviderHandler.calls

                # 改地址 + 显式新 Key → 使用新 Key
                _ProviderHandler.calls.clear()
                status, body = _http("POST", url + "/providers/test", {
                    "id": pid, "base_url": base2, "api_key": "new-key",
                })
                assert status == 200 and body["ok"], body
                assert _ProviderHandler.calls[-1]["auth"] == "Bearer new-key"

                # 同址（含尾斜杠差异）留空 Key → 复用已存 Key
                _ProviderHandler.calls.clear()
                status, body = _http("POST", url + "/providers/test", {
                    "id": pid, "base_url": base1 + "/", "api_key": "",
                })
                assert status == 200 and body["ok"], body
                assert _ProviderHandler.calls[-1]["auth"] == "Bearer secret-key"

                # 仅按 id 测试 → 复用已存 Key
                _ProviderHandler.calls.clear()
                status, body = _http("POST", url + "/providers/test", {"id": pid})
                assert status == 200 and body["ok"], body
                assert _ProviderHandler.calls[-1]["auth"] == "Bearer secret-key"

                # 保存改地址 + 留空 Key → 拒绝，配置里旧 Key 不被带到新地址
                status, body = _http("POST", url + "/providers", {
                    "id": pid, "name": "家庭中转", "base_url": base2, "api_key": "",
                })
                assert status == 400 and not body["ok"], (status, body)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                prov = saved["profiles"]["default"]["providers"][0]
                assert prov["base_url"] == base1 and prov["api_key"] == "secret-key"

                # 保存改地址 + 显式新 Key → 通过并写入新 Key
                status, body = _http("POST", url + "/providers", {
                    "id": pid, "name": "家庭中转", "base_url": base2, "api_key": "new-key",
                })
                assert status == 200 and body["ok"], (status, body)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                prov = saved["profiles"]["default"]["providers"][0]
                assert prov["base_url"] == base2 and prov["api_key"] == "new-key"
            finally:
                http.stop()
    finally:
        for srv in (srv1, srv2):
            srv.shutdown()
            srv.server_close()
    print("  test_provider_test_does_not_reuse_key_on_base_url_change OK")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            if name == "test_asr_provider_path":
                continue  # 需要 pytest 的 monkeypatch
            fn()
    print("providers tests OK")
