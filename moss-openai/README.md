# moss-openai — MOSS 转写模型 OpenAI 兼容网关

把 `MOSS-Transcribe-Diarize-JA-NSFW-BF16`（日语识别 + 说话人分离）封装成一个
OpenAI 兼容的本地 HTTP 服务，方便接入 NewAPI 或 JavScribe 的「转写供应商」。

- 推理内核：`moss/` 下 vendored 自 jav-sub（Apache-2.0），使用 llama.cpp `b12977` 共享库（仅 CUDA）。
- 单模型常驻进程，请求串行处理（同一时刻只做一次转写）；长音频自动按停顿分块再拼回时间轴。
- 模型权重不烤进镜像，通过 `/models` 只读挂载。

## 1. 下载模型（约 1.8GB）

在 127（或任意构建/部署机）执行：

```bash
cd moss-openai
./download-models.sh          # 下载并校验 sha256 到 ./models/
# 或指定目录：./download-models.sh /opt/moss-models
```

需要两个文件：

- `MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf`（1,198,182,720 字节，sha256 `541d07fd47a3cbeab4ffd6c031d6ac0b09bff8031bd868983b7f4e3bd6378bdc`）
- `mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf`（628,667,392 字节，sha256 `671e91c24e2504016d5261661aa05aab90d2645682e78e3756af134c5affbdfc`）

> 当前机器（134）上已提前下载校验到 `moss-openai/models/`，后续可连同镜像一起传到 127。

## 2. 构建镜像

```bash
cd moss-openai
docker build -t moss-openai:0.1.0 .
```

镜像内已包含：
- Python 3 / FastAPI / uvicorn / numpy / python-multipart
- ffmpeg（解码上传的音频）
- `/opt/llama.cpp`（llama.cpp b12977 Ubuntu CUDA 12.8 x64 共享库与 backend）
- `app.py` 和 `moss/` 推理内核

构建时默认从 GitHub Release 下载 llama.cpp；网络受限时可覆盖构建参数
`LLAMA_CPP_BASE_URL`、`LLAMA_CPP_TAG`、`LLAMA_CPP_SHA256`、`PIP_INDEX`。

## 3. 运行

目标机（127）需要：NVIDIA 驱动 + `nvidia-container-toolkit`，且**空闲显存至少 4GB**
（MOSS 仅识别；翻译走 157 的 Qwen4，不需要本地 Hy-MT3 4.8GB）。

```bash
cd moss-openai
cp .env.example .env
# 编辑 .env：设置一个强随机的 MOSS_API_KEY（不要留 change-me）
docker compose up -d
docker compose logs -f moss-openai
curl http://127.0.0.1:8100/health
```

> 注意：先不要在当前 127（sd-gateway 占 17.2GB、仅剩 4.3GB）上启动，等生图模型处理完/停掉后再启。
> 默认映射 `8100:8080`，如需改端口改 `.env` 的 `MOSS_PORT`。

## 4. 接口

鉴权：`Authorization: Bearer <MOSS_API_KEY>`（也接受 `api-key` 头）；未设置 `MOSS_API_KEY` 时不校验（不建议）。

### GET /health

```json
{"ok": true, "service": "moss-openai", "model": "MOSS-Transcribe", "engine_loaded": false, "fake": false}
```

### GET /v1/models

```json
{"object":"list","data":[{"id":"MOSS-Transcribe","object":"model","created":0,"owned_by":"moss-openai"}]}
```

### POST /v1/audio/transcriptions

multipart/form-data：

| 字段 | 说明 |
|---|---|
| `file` | 音频/视频文件（ffmpeg 可解码的格式均可；默认上限 200MB） |
| `model` | 任意值；`/v1/models` 里注册的是 `MOSS-Transcribe` |
| `response_format` | `json`（默认，只返回 `text`）、`verbose_json` / `diarized_json`（带 `segments` 和 `speaker`）、`text`、`srt`、`vtt` |
| `language` | 可选，回显在 `verbose_json`；模型固定日语 |
| `prompt` | 可选，追加为热词提示 |

`verbose_json` 返回示例：

```json
{
  "task": "transcribe",
  "language": "ja",
  "duration": 12.5,
  "text": "こんにちは…",
  "segments": [
    {"id": 0, "seek": 0, "start": 0.0, "end": 2.5, "text": "こんにちは", "speaker": "S01", "tokens": [], "temperature": 0.0, "avg_logprob": 0.0, "compression_ratio": 1.0, "no_speech_prob": 0.0}
  ]
}
```

> JavScribe 的转写供应商会固定发送 `response_format=verbose_json` 并读取 `segments[start,end,text,speaker]`。
> NewAPI 透传 `/v1/audio/transcriptions` 时请确认它保留 multipart 字段与 `response_format`；如不支持该路由，需要给 NewAPI 走原生 OpenAI 音频转写渠道或另加转发。

## 5. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MOSS_API_KEY` | 空 | 网关 Bearer Key；生产必须设置 |
| `MOSS_MODEL_NAME` | `MOSS-Transcribe` | `/v1/models` 返回的模型 id |
| `MOSS_MODEL_ALIASES` | 空 | 逗号分隔的额外模型别名 |
| `MOSS_MODEL_PATH` | `/models/MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf` | 主模型路径（容器内） |
| `MOSS_MMPROJ_PATH` | `/models/mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf` | 音频投影路径（容器内） |
| `MOSS_RUNTIME_DIR` | `/opt/llama.cpp` | llama.cpp 共享库目录 |
| `MOSS_CHUNK_TARGET_S` | `180` | 长音频按停顿分块的目标上限（秒） |
| `MOSS_N_CTX` | `8192` | 上下文长度 |
| `MOSS_GPU_DEVICE` | `0` | 使用的 GPU 序号 |
| `MOSS_MAX_NEW_TOKENS` | `0` | 0=按音频时长自动 |
| `MOSS_HOTWORDS` | 空 | 全局热词提示 |
| `MOSS_MAX_AUDIO_MB` | `200` | 单次上传大小上限 |
| `MOSS_PRELOAD` | `0` | 1=启动时加载模型（默认首次请求时加载） |
| `MOSS_FAKE` | `0` | 仅用于容器 HTTP 自测：1=不加载模型返回固定稿 |
| `MOSS_PORT`（compose） | `8100` | 宿主机映射端口 |

## 6. 接入 NewAPI 与 JavScribe

NewAPI（`newapi.joygov.com`）侧：

- 新建渠道：类型 **OpenAI**（或支持音频转写的 OpenAI 兼容渠道），Base URL：`http://192.168.0.127:8100/v1`，
  API Key：与 `.env` 的 `MOSS_API_KEY` 一致，模型：`MOSS-Transcribe`。
- 若 NewAPI 的 OpenAI 渠道只转发 `/v1/chat/completions` 而不转发 `/v1/audio/transcriptions`，
  需要在 NewAPI 侧确认音频转写路由或按 NewAPI 文档配置音频模型；本网关提供标准 OpenAI 音频转写路径和返回体。
- 可在浏览器/curl 用 NewAPI 令牌调 `POST https://newapi.joygov.com/v1/audio/transcriptions` 验证。

JavScribe 0.4.0 客户端侧：

- 设置 → 模型 → 添加供应商：名称 `MOSS`，接口地址 `http://192.168.0.127:8100/v1`（或 NewAPI 地址+`/v1`），Key 填对应令牌。
- 编辑用途 → 转写：选该供应商、模型 `MOSS-Transcribe`。
- 翻译：选 157 的 Qwen4 供应商，模型 `Qwen4-35B-A3B-Uncensored`；校对可选同一 Qwen4。

## 7. 已知限制

- **只支持 CUDA**（MOSS 内核明确拒绝 CPU 回退）；容器必须加 GPU 运行时与驱动。
- 单引擎串行处理：一请求完成才处理下一个；需要并发请横向多实例（各自占用显存）。
- 模型权重不包含在镜像/仓库；`moss-openai/models/` 已加入 `.gitignore`。
- 长音频会在容器内再分块（默认 180s），返回的时间轴已加回全局偏移。
- `MOSS_FAKE=1` 仅用于验证镜像/HTTP 契约，不用于真实任务。
