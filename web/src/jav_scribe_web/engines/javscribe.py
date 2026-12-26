"""Adapter for a JavScribe `serve` endpoint.

Protocol (JavScribe repo, progress_api.py):
  GET  /health                     -> {ok, app, version, profile, device, jobs}
  GET  /jobs                       -> [Job summary]
  GET  /jobs/<id>                  -> Job detail (includes files[])
  PUT  /upload?source=NAME         -> 201 {ok, job_id, file}   (body = audio bytes)
  GET  /cache/check?sha1=&size=&ext= -> {ok, cached, size?}     (新版服务；旧版 404)
  POST /upload/submit?sha1=&ext=   -> 201 {ok, job_id, file, cached}（命中免传字节；未命中 409）
  POST /jobs/<id>/retry          -> 201 {ok, job_id}  (re-queue SKIPPED files, force regenerate)
  POST /jobs/batch/<id>/pause    -> {ok, batch_id}            (主任务暂停；旧版服务 404)
  POST /jobs/batch/<id>/resume   -> {ok, batch_id}
  POST /jobs/batch/<id>/cancel   -> {ok, batch_id, canceled_jobs, canceled_files}
  上传端点（PUT /upload、POST /upload/submit）另收可选 query batch_id/batch_label。
  GET  /jobs/<id>/result           -> SRT bytes
  GET  /ready                      -> {ok, ready, version, items[]}（0.2.6+；旧版 404）
  GET  /config                     -> {ok, profile, items[]}      (X-Api-Key)
  PUT  /config {"values": {...}}  -> {ok, updated[]}             (X-Api-Key)
  注意：按架构约定，工作台不代理 serve 的 /scan、/scan/submit——
  「扫描目录」扫描的是工作台部署所在机器（见 jav_scribe_web.localscan），
  服务端只负责模型对接与处理客户端上传的音轨。
  PUT  /config {"values": {...}}   -> {ok, updated[]}             (X-Api-Key)
"""
from __future__ import annotations

import hashlib
from urllib.parse import quote, unquote

import httpx

from .base import EngineAdapter

_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class EngineUploadError(RuntimeError):
    """Workshop rejected the uploaded audio."""


class JavScribeEngine(EngineAdapter):
    def __init__(
        self,
        name: str,
        url: str,
        api_key: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self.url = url.rstrip("/")
        self.api_key = (api_key or "").strip()
        self._client = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def health(self) -> dict:
        r = await self._get_client().get(f"{self.url}/health")
        r.raise_for_status()
        d = r.json()
        return {
            "ok": bool(d.get("ok")),
            "device": str(d.get("device") or ""),
            "version": str(d.get("version") or ""),
            "stats": d.get("stats"),
            "paused": bool(d.get("paused", False)),
            "batch_paused": list(d.get("batch_paused") or []),  # batch 暂停集合透传（老 serve 无此键 -> 空，兼容）
        }

    async def jobs(self) -> list[dict]:
        r = await self._get_client().get(f"{self.url}/jobs")
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []

    async def job_detail(self, job_id: str) -> dict:
        r = await self._get_client().get(f"{self.url}/jobs/{job_id}")
        r.raise_for_status()
        return r.json()

    async def ready(self) -> dict:
        """组件就绪自检（serve 0.2.6+ GET /ready；旧 serve 404 → 由调用方降级）。"""
        r = await self._get_client().get(f"{self.url}/ready")
        r.raise_for_status()
        return r.json()

    async def metrics(self) -> dict:
        """监控快照（serve v0.2.4+ /metrics/json）：GPU/显存 + 调度 + 1h 历史。

        旧版服务无此路由 → 404（调用方映射为 unsupported，前端隐藏监控块）。
        """
        r = await self._get_client().get(f"{self.url}/metrics/json")
        r.raise_for_status()
        return r.json()

    async def upload_audio(
        self,
        audio: bytes,
        source_name: str,
        batch_id: str | None = None,
        batch_label: str | None = None,
    ) -> dict:
        """转发 opus：先问后传（服务端内容寻址缓存）。

        命中 → POST /upload/submit 免传字节建任务；
        未命中 / 旧版服务（/cache/check 404）/ submit 竞态失败 → 常规 PUT /upload。
        返回 {job_id, cached}。
        """
        sha1 = hashlib.sha1(audio).hexdigest()
        client = self._get_client()
        try:
            ck = await client.get(
                f"{self.url}/cache/check",
                params={"sha1": sha1, "size": len(audio), "ext": "opus"},
            )
            if ck.status_code == 200 and ck.json().get("cached") is True:
                sub = await client.post(
                    f"{self.url}/upload/submit",
                    # 命中路径同样带主任务归属（serve 恒收；旧版服务忽略未知 query，None 值 httpx 自动省略）
                    params={"sha1": sha1, "ext": "opus",
                            "batch_id": batch_id, "batch_label": batch_label},
                    headers={"X-Source-Name": quote(source_name, safe=""),}
                )
                if sub.status_code == 201:
                    d = sub.json()
                    return {"job_id": str(d.get("job_id") or ""), "cached": True}
                # 命中后 submit 失败（缓存文件恰被 retention 清理等）→ 落回常规上传
        except httpx.HTTPError:
            pass  # 预检网络异常不阻断，落回常规上传由 PUT 报真实错误
        r = await client.put(
            f"{self.url}/upload",
            params={"ext": "opus", "sha1": sha1, "batch_id": batch_id, "batch_label": batch_label},
            content=audio,
            headers={"X-Source-Name": quote(source_name, safe=""), "Content-Type": "application/octet-stream"},
        )
        if r.status_code != 201:
            raise EngineUploadError(f"service rejected upload: HTTP {r.status_code}")
        return {"job_id": str(r.json()["job_id"]), "cached": False}

    async def upload_srt(
        self,
        data: bytes,
        source_name: str,
        batch_id: str | None = None,
        batch_label: str | None = None,
    ) -> dict:
        """已有日文字幕上传（跳过识别直接翻译）：ext=srt 走同一套内容寻址上传。"""
        sha1 = hashlib.sha1(data).hexdigest()
        client = self._get_client()
        source_header = {"X-Source-Name": quote(source_name, safe="")}
        try:
            ck = await client.get(
                f"{self.url}/cache/check",
                params={"sha1": sha1, "size": len(data), "ext": "srt"},
            )
            if ck.status_code == 200 and ck.json().get("cached") is True:
                sub = await client.post(
                    f"{self.url}/upload/submit",
                    params={"sha1": sha1, "ext": "srt",
                            "batch_id": batch_id, "batch_label": batch_label},
                    headers=source_header,
                )
                if sub.status_code == 201:
                    d = sub.json()
                    return {"job_id": str(d.get("job_id") or ""), "cached": True}
        except httpx.HTTPError:
            pass
        r = await client.put(
            f"{self.url}/upload",
            params={"ext": "srt", "sha1": sha1, "batch_id": batch_id, "batch_label": batch_label},
            content=data,
            headers={**source_header, "Content-Type": "application/octet-stream"},
        )
        if r.status_code != 201:
            raise EngineUploadError(f"service rejected subtitle upload: HTTP {r.status_code}")
        return {"job_id": str(r.json()["job_id"]), "cached": False}

    async def result(self, job_id: str) -> tuple[bytes, str]:
        r = await self._get_client().get(f"{self.url}/jobs/{job_id}/result")
        r.raise_for_status()
        name = _attachment_name(r.headers.get("content-disposition")) or f"{job_id}.srt"
        return r.content, name

    async def retry(self, job_id: str) -> dict:
        """「仍要重新生成」：服务删除已存在字幕并重新入队跳过的文件。

        返回 {ok, job_id}；服务 404/409 时原样抛出 HTTPStatusError。
        """
        r = await self._get_client().post(f"{self.url}/jobs/{job_id}/retry")
        r.raise_for_status()
        return r.json()

    async def cancel(self, job_id: str) -> dict:
        """取消任务：排队立即收尾，运行中协作中止（已生成字幕保留）。

        返回 {ok, job_id, status}；服务 404/409 时原样抛出 HTTPStatusError。
        """
        r = await self._get_client().post(f"{self.url}/jobs/{job_id}/cancel")
        r.raise_for_status()
        return r.json()

    async def pause_queue(self) -> dict:
        """暂停服务队列（运行中跑完、不开新任务）。serve 0.2.3+；
        旧镜像无此端点 → 404，原样抛出 HTTPStatusError。"""
        r = await self._get_client().post(f"{self.url}/jobs/pause")
        r.raise_for_status()
        return r.json()

    async def resume_queue(self) -> dict:
        """继续服务队列。"""
        r = await self._get_client().post(f"{self.url}/jobs/resume")
        r.raise_for_status()
        return r.json()

    async def pause_job(self, job_id: str) -> dict:
        """挂起单个排队任务（仅排队任务可挂起；运行中 409）。"""
        r = await self._get_client().post(f"{self.url}/jobs/{job_id}/pause")
        r.raise_for_status()
        return r.json()

    async def resume_job(self, job_id: str) -> dict:
        """恢复单个挂起任务。"""
        r = await self._get_client().post(f"{self.url}/jobs/{job_id}/resume")
        r.raise_for_status()
        return r.json()

    async def batch_pause(self, batch_id: str) -> dict:
        """暂停主任务(batch)：排队冻结、运行中跑完（serve 侧记标记）。
        旧版服务无此端点 → 404，原样抛出 HTTPStatusError。"""
        r = await self._get_client().post(f"{self.url}/jobs/batch/{batch_id}/pause")
        r.raise_for_status()
        return r.json()

    async def batch_resume(self, batch_id: str) -> dict:
        """继续主任务(batch)。旧版服务 404 原样抛出。"""
        r = await self._get_client().post(f"{self.url}/jobs/batch/{batch_id}/resume")
        r.raise_for_status()
        return r.json()

    async def batch_cancel(self, batch_id: str) -> dict:
        """取消主任务(batch)：未开始文件 → CANCELED，运行中不动。
        旧版服务 404 原样抛出。"""
        r = await self._get_client().post(f"{self.url}/jobs/batch/{batch_id}/cancel")
        r.raise_for_status()
        return r.json()

    async def cleanup_finished(self) -> dict:
        """清理服务终态任务（客户端「清理已完成」fan-out）。serve 0.2.13+；
        旧版服务无此端点 → 404，原样抛出 HTTPStatusError。"""
        r = await self._get_client().post(f"{self.url}/jobs/cleanup")
        r.raise_for_status()
        return r.json()

    def _auth_headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key} if self.api_key else {}

    async def config(self) -> dict:
        """GET /config（服务侧白名单设置项，敏感项打码）。

        服务未设 key → 403；key 不符 → 401；旧镜像无此端点 → 404。
        """
        r = await self._get_client().get(f"{self.url}/config", headers=self._auth_headers())
        r.raise_for_status()
        return r.json()

    async def config_update(self, values: dict) -> dict:
        """PUT /config：白名单校验由服务侧执行；返回 {ok, updated[]}。"""
        r = await self._get_client().put(
            f"{self.url}/config",
            json={"values": values},
            headers=self._auth_headers(),
        )
        r.raise_for_status()
        return r.json()

def _attachment_name(content_disposition: str | None) -> str | None:
    """解析 Content-Disposition 文件名；优先 RFC 5987 filename*（UTF-8 原名）。"""
    if not content_disposition:
        return None
    parts = [p.strip() for p in content_disposition.split(";")]
    for part in parts:
        if part.lower().startswith("filename*="):
            val = part.split("=", 1)[1].strip()
            if val.count("'") >= 2:
                val = val.split("'", 2)[2]
            decoded = unquote(val, errors="replace")
            return decoded or None
    for part in parts:
        if part.lower().startswith("filename="):
            value = unquote(part.split("=", 1)[1].strip().strip('"'))
            return value or None
    return None
    return None
