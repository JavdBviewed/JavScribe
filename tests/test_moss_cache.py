"""MOSS 缓存：识别分块、翻译缓存、损坏库容错（不用模型）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jav_scribe.core.moss.cache import MossCache  # noqa: E402


def test_asr_cache_roundtrip_and_validation(tmp_path):
    cache = MossCache(tmp_path / "chunks.db")
    segs = [{"start": 0.0, "end": 1.5, "speaker": "S01", "text": "こんにちは"}]
    assert cache.asr_get("sig", "pcm") is None
    cache.asr_put("sig", "pcm", segs)
    assert cache.asr_get("sig", "pcm") == segs
    assert cache.asr_get("other", "pcm") is None
    # 非法结构不写也不返回
    cache.asr_put("sig", "bad", [{"start": "x"}])
    assert cache.asr_get("sig", "bad") is None
    cache.close()


def test_translation_cache_roundtrip(tmp_path):
    cache = MossCache(tmp_path / "chunks.db")
    assert cache.trans_get("k") is None
    cache.trans_put("k", "你好")
    assert cache.trans_get("k") == "你好"
    cache.trans_put("k", "您好")
    assert cache.trans_get("k") == "您好"
    cache.close()


def test_corrupt_db_is_replaced(tmp_path):
    db = tmp_path / "chunks.db"
    db.write_bytes(b"this is not a sqlite database at all")
    cache = MossCache(db)
    assert cache.asr_get("sig", "pcm") is None
    cache.asr_put("sig", "pcm", [{"start": 0.0, "end": 1.0, "speaker": "", "text": "a"}])
    assert cache.asr_get("sig", "pcm") is not None
    cache.close()
    assert any(p.name.startswith("chunks.db.broken.") for p in tmp_path.iterdir())
