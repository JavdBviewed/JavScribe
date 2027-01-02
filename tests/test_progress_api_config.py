"""Config API tests for the /config endpoints（供应商化后的配置项）。

Run:  python3 tests/test_progress_api_config.py
Covers: 本地核心不要求 API Key、GET 列表（仅保留项）、PUT 白名单 + 类型校验、
文件持久化（active profile 段 + 顶层回落）、内存热更、旧字段被拒。
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.progress_api import CONFIG_ITEMS, ProgressHTTP  # noqa: E402
from fake_provider import provider_cfg  # noqa: E402

BASE_CFG = {
    "profile": "server",
    "profiles": {
        "server": {
            "providers": [
                {"id": "p1", "name": "测试供应商", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"},
            ],
            "roles": {
                "transcription": {"provider": "p1", "model": "asr"},
                "translation": {"provider": "p1", "model": "mt"},
                "proofread": {"provider": "", "model": ""},
            },
            "transcribe": {"chunk_target_s": 180, "audio_format": "wav", "language": "ja", "prompt": "", "concurrency": 1, "timeout_s": 300},
            "subtitle": {
                "formats": ["srt"], "lang_tag": "zh", "naming": "rename",
                "output_dir": None, "skip_if_exists": True, "overwrite": False,
                "tag_formats": ["srt", "vtt"],
                "skip_embedded": "target", "embedded_langs": ["zh"], "marker": True,
                "output_mode": "zh", "conflict": "auto", "filter_vocalisations": False,
                "show_speaker": False,
            },
            "translate": {
                "target_lang": "简体中文", "style": "", "glossary": "", "term_male": "",
                "term_female": "", "timeout_s": 300, "cache_enabled": True,
                "openai.json_schema": True, "openai.batch_size": 40,
            },
            "polish": {"batch_lines": 60, "timeout_s": 600},
            "watch": {"dirs": ["/media/jav"], "interval_s": 10, "process_existing": False},
            "storage": {"retention_days": 7},
        }
    },
    "progress": {"host": "127.0.0.1", "port": 8300},
}


class FakeEngine:
    """Duck-typed Engine: only cfg/log are exercised by the /config paths."""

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

    def retry_job(self, _id: str):
        return None

    def result_srt_bytes(self, _job):
        return None

    def submit_remote_files(self, _files, source_name=None,
                            batch_id=None, batch_label=None):
        self.last_source_name = source_name
        self.last_batch = (batch_id, batch_label)
        return _FakeJob()


class _FakeJob:
    id = "job-fake-1"


def _http(method: str, url: str, body: dict | None = None, key: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if key is not None:
        req.add_header("X-Api-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        raw = ex.read().decode()
        try:
            return ex.code, json.loads(raw)
        except json.JSONDecodeError:
            return ex.code, {"raw": raw}


def _merged() -> dict:
    """Engine's in-memory cfg: the server profile values (loader-equivalent)."""
    return copy.deepcopy(BASE_CFG["profiles"]["server"])


def _start(td: Path, cfg: dict, file_cfg: dict | None, profile: str = "server"):
    cfg_path = td / "config.json"
    if file_cfg is not None:
        cfg_path.write_text(json.dumps(file_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    engine = FakeEngine(cfg)
    http = ProgressHTTP(
        engine,
        host="127.0.0.1",
        port=0,
        profile=profile,
        inbox_dir=td / "inbox",
        config_path=cfg_path if file_cfg is not None else None,
    )
    http.start()
    return http, engine, cfg_path


def test_auth_and_view() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            # 单体版本地核心不再要求 API Key：没配 key 也能读写配置
            code, body = _http("GET", base + "/config")
            assert code == 200 and body["ok"] and body["profile"] == "server", (code, body)
            code, body = _http("PUT", base + "/config", {"values": {"subtitle.lang_tag": "ja"}})
            assert code == 200 and body["ok"], (code, body)
            # 其余端点维持无鉴权
            code, body = _http("GET", base + "/health")
            assert code == 200 and body["ok"], (code, body)
            assert body["device"] == "provider"
            assert body["stats"] == {"done": 0, "skipped": 0, "failed": 0}, body.get("stats")
            code, body = _http("GET", base + "/config", key="wrong")
            assert code == 200 and body["ok"], (code, body)
            items = {i["path"]: i for i in body["items"]}
            assert len(items) == len(CONFIG_ITEMS) == 35, len(items)
            assert items["subtitle.lang_tag"]["value"] == "ja"
            assert items["subtitle.skip_embedded"]["options"] == ["off", "target", "any"]
            assert items["subtitle.skip_embedded"]["value"] in ("off", "target", "any")
            assert items["subtitle.marker"]["value"] in (True, False)
            assert isinstance(items["subtitle.embedded_langs"]["value"], list)
            assert items["subtitle.formats"]["value"] == ["srt"]
            assert items["subtitle.tag_formats"]["value"] == ["srt", "vtt"]
            assert items["translate.target_lang"]["value"] == "简体中文"
            assert items["polish.timeout_s"]["type"] == "int"
            assert items["transcribe.prompt"]["type"] == "string"
            assert items["transcribe.audio_format"]["type"] == "enum"
            assert items["transcribe.audio_format"]["options"] == ["wav", "flac", "mp3", "opus"]
            assert items["transcribe.audio_format"]["value"] == "wav"
            # 每项带帮助文案（客户端 ? 图标悬浮展示）
            for path in ("subtitle.lang_tag", "transcribe.prompt", "transcribe.audio_format", "polish.timeout_s",
                         "subtitle.formats", "translate.glossary", "storage.retention_days"):
                assert isinstance(items[path].get("hint"), str) and items[path]["hint"], path
            # 旧的本地推理/旧功能项不再出现
            raw = json.dumps(body)
            for gone in ("infer.device", "moss.model_path", "translate.openai.api_key",
                         "polish.api_key", "emby.enabled", "jasna.enabled", "vad.threshold"):
                assert gone not in items, gone
                assert gone not in raw, gone
        finally:
            http.stop()


def test_put_valid_persists_and_hot_applies() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            code, body = _http(
                "PUT", base + "/config",
                {"values": {
                    "subtitle.lang_tag": "ja",
                    "subtitle.skip_if_exists": False,
                    "transcribe.chunk_target_s": 240,
                    "translate.style": "轻松口语",
                    "polish.timeout_s": 300,
                    "scan.recurse": False,
                }},
            )
            assert code == 200 and body["ok"], (code, body)
            assert sorted(body["updated"]) == sorted([
                "subtitle.lang_tag", "subtitle.skip_if_exists", "transcribe.chunk_target_s",
                "translate.style", "polish.timeout_s", "scan.recurse",
            ])
            # 内存热更
            assert cfg["subtitle"]["lang_tag"] == "ja"
            assert cfg["transcribe"]["chunk_target_s"] == 240
            assert cfg["translate"]["style"] == "轻松口语"
            assert cfg["polish"]["timeout_s"] == 300
            assert cfg["scan"]["recurse"] is False
            # 落盘到活动 profile 段
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            prof = saved["profiles"]["server"]
            assert prof["subtitle"]["lang_tag"] == "ja"
            assert prof["transcribe"]["chunk_target_s"] == 240
            assert saved["profile"] == "server"
            # GET 回读
            code, body = _http("GET", base + "/config")
            items = {i["path"]: i for i in body["items"]}
            assert items["subtitle.lang_tag"]["value"] == "ja"
            assert items["transcribe.chunk_target_s"]["value"] == 240
        finally:
            http.stop()


def test_put_old_paths_rejected() -> None:
    """旧配置路径不再可写，避免客户端/脚本按旧契约误改。"""
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            for path in ("infer.device", "infer.concurrency", "moss.model_path",
                         "translate.backend", "translate.openai.base_url",
                         "translate.openai.api_key", "translate.llamacpp.model_path",
                         "polish.enabled", "polish.api_key", "emby.enabled",
                         "jasna.output", "vad.threshold"):
                code, body = _http("PUT", base + "/config", {"values": {path: "x"}})
                assert code == 400 and not body["ok"], (path, code, body)
        finally:
            http.stop()


def test_put_invalid_rejected() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            bad = [
                {"nope.path": "x"},                    # 未知项
                {"subtitle.lang_tag": 123},            # 类型不符
                {"subtitle.lang_tag": "1!"},           # lang_tag 格式
                {"transcribe.chunk_target_s": 0},      # 下限
                {"transcribe.chunk_target_s": 601},    # 上限
                {"transcribe.chunk_target_s": True},   # bool 冒充 int
                {"transcribe.concurrency": 0},         # 下限
                {"transcribe.concurrency": 5},         # 上限
                {"transcribe.timeout_s": 4},           # 下限
                {"transcribe.timeout_s": 3601},        # 上限
                {"subtitle.show_speaker": "yes"},      # bool 类型
                {"polish.batch_lines": 10000},         # 上限
                {"polish.timeout_s": 4},               # 下限
                {"storage.retention_days": 0},          # 下限
                {"storage.retention_days": 3651},       # 上限
                {"storage.retention_days": "7"},        # 类型
                {"subtitle.skip_if_exists": "yes"},    # bool 类型
                {"watch.dirs": ["/tmp"]},              # 未暴露项
            ]
            for values in bad:
                code, body = _http("PUT", base + "/config", {"values": values})
                assert code == 400 and not body["ok"], (values, code, body)
            # 非法请求不应落盘
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert saved["profiles"]["server"]["subtitle"]["lang_tag"] == "zh"
            # body 不是对象
            req = urllib.request.Request(base + "/config", data=b"[]", method="PUT")
            req.add_header("Content-Type", "application/json")
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("expected 400")
            except urllib.error.HTTPError as ex:
                assert ex.code == 400, ex.code
            # 缺 values 字段
            code, _ = _http("PUT", base + "/config", {})
            assert code == 400, code
        finally:
            http.stop()


def test_put_retention_days() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            code, body = _http("PUT", base + "/config", {"values": {"storage.retention_days": 30}})
            assert code == 200 and body["ok"], (code, body)
            assert cfg["storage"]["retention_days"] == 30, "热生效"
            items = {i["path"]: i for i in _http("GET", base + "/config")[1]["items"]}
            assert items["storage.retention_days"]["value"] == 30
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert saved["profiles"]["server"]["storage"]["retention_days"] == 30, "落盘"
        finally:
            http.stop()


def test_persist_top_level_when_no_profile_section() -> None:
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = {"profile": "default", "subtitle": {"lang_tag": "zh"}, "progress": {"port": 8300}}
        http, engine, cfg_path = _start(td, cfg, file_cfg, profile="default")
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            code, body = _http("PUT", base + "/config", {"values": {"subtitle.lang_tag": "ja"}})
            assert code == 200, (code, body)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert "profiles" not in saved
            assert saved["subtitle"]["lang_tag"] == "ja"
        finally:
            http.stop()


def test_subtitle_and_text_items_validation() -> None:
    """subtitle.formats / tag_formats / output_dir、translate.glossary、polish.timeout_s。"""
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"

            def put(path, value):
                return _http("PUT", base + "/config", {"values": {path: value}})

            # subtitle.formats：逗号串/数组均可；必须含 srt
            code, body = put("subtitle.formats", "srt, vtt")
            assert code == 200 and body["updated"] == ["subtitle.formats"], (code, body)
            assert cfg["subtitle"]["formats"] == ["srt", "vtt"]
            code, _ = put("subtitle.formats", ["srt", "lrc"])
            assert code == 200
            for bad in ("vtt", "srt,ass", "", None, "mp4"):
                code, body = put("subtitle.formats", bad)
                assert code == 400 and not body["ok"], (bad, code, body)
            # 落盘到 active profile
            code, _ = put("subtitle.formats", "srt")
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert saved["profiles"]["server"]["subtitle"]["formats"] == ["srt"]

            # subtitle.tag_formats：不强制 srt
            code, body = put("subtitle.tag_formats", "vtt")
            assert code == 200 and cfg["subtitle"]["tag_formats"] == ["vtt"]
            code, body = put("subtitle.tag_formats", "srt,ass")
            assert code == 400

            # subtitle.output_dir：普通字符串路径
            code, body = put("subtitle.output_dir", "/data/subs")
            assert code == 200 and cfg["subtitle"]["output_dir"] == "/data/subs"
            code, body = put("subtitle.output_dir", "  ")
            assert code == 200 and cfg["subtitle"]["output_dir"] == ""

            # translate.glossary：多行保留，长文本
            code, body = put("translate.glossary", "元気-活力\nテスト-测试")
            assert code == 200 and cfg["translate"]["glossary"].startswith("元気")
            code, body = put("translate.glossary", "x" * 4001)
            assert code == 400 and not body["ok"]

            # polish.timeout_s：5~3600
            code, body = put("polish.timeout_s", 900)
            assert code == 200 and cfg["polish"]["timeout_s"] == 900
            for bad in (0, 4, 3601, "abc", True):
                code, body = put("polish.timeout_s", bad)
                assert code == 400 and not body["ok"], (bad, code, body)
        finally:
            http.stop()


def test_upload_source_name_percent_encoded() -> None:
    """契约回归：客户端对 X-Source-Name 头做 percent-encode(UTF-8)，服务端 unquote。"""
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            ja_name = "離婚しない男―サレ夫と悪嫁の騙し愛― 第1話.mkv"
            encoded = urllib.parse.quote(ja_name, safe="")
            assert "%" in encoded and encoded.isascii()
            audio = b"opus-bytes-ja"
            sha1 = hashlib.sha1(audio).hexdigest()
            req = urllib.request.Request(
                f"{base}/upload?ext=opus&sha1={sha1}", data=audio, method="PUT")
            req.add_header("Content-Type", "application/octet-stream")
            req.add_header("X-Source-Name", encoded)
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode())
            assert resp.status == 201 and body["ok"], (resp.status, body)
            assert engine.last_source_name == ja_name, engine.last_source_name
            sub = urllib.request.Request(
                f"{base}/upload/submit?sha1={sha1}&ext=opus", method="POST")
            sub.add_header("X-Source-Name", encoded)
            with urllib.request.urlopen(sub, timeout=5) as resp2:
                body2 = json.loads(resp2.read().decode())
            assert resp2.status == 201 and body2["ok"], (resp2.status, body2)
            assert engine.last_source_name == ja_name, engine.last_source_name
            ascii_name = "AKDL-342 mkv2"
            req3 = urllib.request.Request(
                f"{base}/upload?ext=opus", data=b"other-audio", method="PUT")
            req3.add_header("X-Source-Name", urllib.parse.quote(ascii_name, safe=""))
            with urllib.request.urlopen(req3, timeout=5) as resp3:
                assert resp3.status == 201
            assert engine.last_source_name == ascii_name, engine.last_source_name
            req4 = urllib.request.Request(
                f"{base}/upload?ext=opus&source=fallback-name", data=b"more", method="PUT")
            with urllib.request.urlopen(req4, timeout=5) as resp4:
                assert resp4.status == 201
            assert engine.last_source_name == "fallback-name", engine.last_source_name
        finally:
            http.stop()


def test_put_chunked_body() -> None:
    """桌面客户端 httpJson 的 chunked PUT /config 必须受理。"""
    from test_scan_api import _chunked_request
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        cfg = _merged()
        file_cfg = copy.deepcopy(BASE_CFG)
        http, engine, _cfg_path = _start(td, cfg, file_cfg)
        try:
            base = f"http://127.0.0.1:{http.server.server_address[1]}"
            payload = json.dumps({"values": {"subtitle.lang_tag": "ja"}}).encode()
            code, body = _chunked_request(base, "PUT", "/config", payload)
            assert code == 200 and body["ok"], (code, body)
            assert body["updated"] == ["subtitle.lang_tag"]
            assert cfg["subtitle"]["lang_tag"] == "ja"  # 内存热更生效
            # chunked 超限（默认 1MB）→ 400 bad body size
            big = json.dumps({"values": {"translate.glossary": "x" * (1100 * 1024)}}).encode()
            assert len(big) > 1024 * 1024
            code2, body2 = _chunked_request(base, "PUT", "/config", big, chunk_size=1 << 20)
            assert code2 == 400 and str(body2.get("error", "")).startswith("bad body size"), (code2, body2)
        finally:
            http.stop()


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"  {name} PASSED")
    print("ALL CONFIG API TESTS PASSED")
