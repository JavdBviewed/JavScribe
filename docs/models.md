# 模型要求与部署教程

JavScribe 本体不含任何模型。它调用的是 **TransWithAI ChickenRice（海南鸡）** 这个
基于 faster-whisper (CTranslate2) 的日→中工具，你需要自备以下模型权重。

## 1. 需要的模型

| 模型 | 用途 | 来源 | 体积(约) |
|---|---|---|---|
| **海南鸡 v2** `whisper-large-v2-translate-zh-v0.2-st-ct2` | **主模型**：日语→中文一步完成（ASR+翻译），5000h 日语数据微调 | Hugging Face: `chickenrice0721/whisper-large-v2-translate-zh-v0.2-st-ct2`；或直接用 ChickenRice 仓库的「翻译版」发布包（含模型） | ~3 GB (CT2) |
| `Whisper-Vad-EncDec-ASMR-onnx` | 为安静/非语音素材调过的 VAD（这类素材非语音段多，建议保留） | Hugging Face: `TransWithAI/Whisper-Vad-EncDec-ASMR-onnx`；ChickenRice 发布包已内置 | <100 MB |
| `whisper-base`（仅配置文件） | VAD 的 feature extractor（离线用），只需 4 个 json，**无需权重** | Hugging Face: `openai/whisper-base` | <1 MB |
| `whisper-ja-1.5B-ct2`（可选） | 日语**原文**字幕转录（不翻译），1.5B 日语微调 | Hugging Face: `TransWithAI/whisper-ja-1.5B-ct2` | ~3 GB |
| 任意 LLM（可选，**默认不用**） | 字幕**润色第二遍**校对（错译/不通顺）。任何 OpenAI 兼容端点均可（自建 Ollama/vLLM 或商业 API） | 你已有的端点 | 你已有 |

> 说明：ja→zh 主链路是"海南鸡"一个模型完成，**不需要 LLM 参与**。
> LLM 只在你想要更精的校对时作为可选第二遍使用（config `polish.enabled=true`）。

## 2. 三种部署形态

### A. 最省事：ChickenRice 发布包（推荐 Windows 本地）

1. 从 ChickenRice 仓库 Releases 下载**翻译版**包（含 `infer.exe` + VAD + 海南鸡 v2 模型）
2. 解压到固定目录，例如 `C:\Tools\ChickenRice\`
3. 配置里指向它：

```json
"infer": {
  "command": "C:\\Tools\\ChickenRice\\infer.exe",
  "model": "models",          // 包内 models/ 根目录即海南鸡 v2
  "device": "cpu"
}
```

> `infer.exe` 是 PyInstaller 单文件，JavScribe 通过 ConPTY 驱动它，
> 相对路径 `models/` 按 exe 所在目录解析（runner 的 cwd 已自动设为 exe 目录）。

### B. Python 源码形态（推荐 Linux GPU 服务器）

```bash
git clone --depth 1 --branch v1.9 https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice /opt/chickenrice
cd /opt/chickenrice
python3 -m pip install --break-system-packages faster-whisper ctranslate2 transformers librosa onnxruntime pyjson5 requests  # Ubuntu 24.04 需要该参数(PEP 668)
# 下载模型（HF 不可达时脚本自动回退 hf-mirror）：
python3 download_models.py      # VAD + whisper-base 配置
python3 download_models.py --hf-model chickenrice0721/whisper-large-v2-translate-zh-v0.2-st-ct2
```

JavScribe 配置：

```json
"infer": {
  "command": "python3 /opt/chickenrice/infer.py",
  "cwd": "/opt/chickenrice",
  "model": "models/whisper-large-v2-translate-zh-v0.2-st-ct2",
  "device": "cuda",
  "batch": true,
  "max_batch_size": 8
}
```

> CLI 参数（按 ChickenRice v1.9 核对）：`--model_name_or_path --device --sub_formats
> --audio_suffixes --log_level --enable_batching --max_batch_size --overwrite`
> + 文件列表（JavScribe 自动拼装）。**`log_level=DEBUG` 必须**：进度时间轴事件
> 只在该级别打印。入口脚本会自动切到仓库根目录，相对 `models/` 按仓库根解析。

### C. 自下载模型

不想用整包：分别下载上表权重，放到 `models/` 下子目录，
`model` 指向具体目录（含 `config.json` + `model.bin` 的 CT2 格式）。

## 3. 显存与设备选择

| 硬件 | 建议 device | 说明 |
|---|---|---|
| NVIDIA ≥8G 显存 | `cuda` + `batch:true` | 甜点。fp16/bf16；24G 级卡 2.5h 影片约 5–15 分钟；与其他服务共卡时注意 VRAM 余量 |
| NVIDIA 4–6G 显存 | `cuda` + int8 | 降精度、关闭 batching |
| CPU（无 NVIDIA 卡） | `cpu` | 建议 int8；2.5h 影片数小时，多核 CPU 可过夜批处理。注意 CTranslate2 的 Windows 侧只有 CUDA/CPU 两种后端 |
| Linux + AMD 卡 | `amd`（ROCm/HIP） | ChickenRice 支持；需 ROCm 环境 |

计算精度：`compute_type` 可选 `auto/bfloat16/float16/int8_float16/int8/...`，
12G 以下的卡或 CPU 建议 int8 系。

## 4. 模型授权（务必看一眼）

- JavScribe 代码：MIT。
- 模型权重**不属于本仓库**，由各自作者发布。使用前请阅读 Hugging Face 模型卡
  的 license（"海南鸡 v2" 由 AI汉化组 社区训练发布；whisper-large-v2 原模型为 MIT）。
- 本仓库只分发代码与配置；权重在你自己的机器上使用，无需对外分发。

---

## 5. MOSS 识别 + 独立翻译链路（可选引擎）

`infer.engine = "moss"` 会启用第二条链路：先做日语识别（带时间戳与说话人），再把原文交给翻译阶段。
它与现有的 ChickenRice（海南鸡）链路并存；不切引擎时行为完全不变。

### 5.1 需要自备的文件

| 用途 | 文件/程序 | 说明 |
| --- | --- | --- |
| 识别主模型 | MOSS GGUF（如 `MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf`） | 约 1.2 GB，社区权重，来源见模型卡 |
| 音频投影 | 配套 `mmproj-*.gguf` | 约 0.63 GB，需与主模型配对 |
| 识别运行库 | llama.cpp 共享库目录 | 需与 MOSS 内核锁定的 `v1.1.1` / `b12977` ABI 一致；含 `libllama*` / `libggml*`（Windows 为 `llama.dll` / `ggml*.dll`），引擎启动时会校验 ABI |
| 本地翻译（可选） | `llama-server` + `Hy-MT3-7B-Q4_K_M.gguf` | 约 4.8 GB；也可改用 OpenAI 兼容 API |

程序不下载模型，也不打包权重；容量、下载与许可由服务端管理员负责。

### 5.2 配置示例

```json
"infer": { "engine": "moss" },
"moss": {
  "runtime_dir": "/opt/llama.cpp/lib",
  "model_path": "/models/MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf",
  "mmproj_path": "/models/mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf",
  "prompt": "",
  "hotwords": "",
  "chunk_target_s": 180,
  "n_ctx": 8192,
  "gpu_device": 0,
  "max_new_tokens": 0,
  "filter_vocalisations": false
},
"translate": {
  "backend": "llamacpp",
  "target_lang": "简体中文",
  "style": "",
  "glossary": "",
  "timeout_s": 300,
  "cache_enabled": true,
  "llamacpp.server_path": "/usr/local/bin/llama-server",
  "llamacpp.model_path": "/models/Hy-MT3-7B-Q4_K_M.gguf",
  "llamacpp.ctx_size": 4096,
  "llamacpp.parallel": 1,
  "llamacpp.batch_size": 12
}
```

接入 OpenAI 兼容 API（DeepSeek、OpenRouter、自建 vLLM 等）：

```json
"translate": {
  "backend": "openai",
  "target_lang": "简体中文",
  "openai.base_url": "https://api.deepseek.com",
  "openai.model": "deepseek-flash",
  "openai.api_key": "...",
  "openai.json_schema": true,
  "openai.batch_size": 40
}
```

### 5.3 行为说明

- **仅 CUDA**：MOSS 内核不支持 CPU 回退；需要 GPU 的服务才建议切到此引擎。ChickenRice 链路仍可用于 CPU 服务。
- **输出模式**：`subtitle.output_mode` = `zh`（默认，仅译文）/ `ja_only`（`<片名>.ja.srt`）/ `bilingual`（同一时间轴先日文后译文）。ChickenRice 固定输出译文，不读该设置。
- **已有日文 SRT**：可以直接把 `.srt` 文件拖入/选中上传（客户端选择文件都接受 `.srt`），服务端会跳过识别，只跑整理与翻译。
- **冲突处理**：`subtitle.conflict` = `auto`（默认，沿用旧的 `skip_if_exists`/`overwrite`）/ `skip` / `overwrite` / `rename`（另存 `名字 (2).srt`）。新项显式设置时优先；导入的 `.srt` 源文件本身永远不会被覆盖，目标与源同名时会自动另存。
- **风格与词表**：`translate.style`（语气/口吻，最多 600 字）、`translate.glossary`（每行 `原文-译文`，支持 `词1/词2-译文`）、`translate.term_male` / `term_female`（中文默认译词，留空由模型自译）。译文会检查空值、原文回显、假名残留与术语漏用，不合格条目单独带上下文重翻。
- **缓存与归档**：识别分块和翻译结果缓存在 `<data_dir>/cache/asr-chunks.db`（可按原文/配置复用）；每个任务在 `<data_dir>/outputs/<job_id>/<序号>/` 保留原文、译文、三种模式的 SRT 与结构记录。
- **GPU 使用**：单任务内识别与本地翻译先后使用 GPU，翻译进程在任务结束即退出；服务端并发、显存预检沿用 `infer.concurrency` 等现有设置。多任务并行时识别与本地翻译可能同时占用显存，显存不宽裕时建议把 `infer.concurrency` 设为 1。
- **就绪检查**：`GET /ready` 在 moss 引擎下会检查 MOSS 模型/投影/运行库/ffmpeg/GPU 与翻译后端（只做本地文件检查，不访问网络）。

> jav-sub 代码来自 https://github.com/jaykwok/jav-sub（Apache-2.0），许可与改动说明见根目录 `THIRD_PARTY_NOTICES.md`。
